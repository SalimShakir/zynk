"""Real phone push for PC notifications (Web Push + VAPID, no new deps).

When a phone browser has granted notification permission and subscribed
through the service worker, a new PC notification is delivered by the
browser vendor's push service straight to the phone - including when the
Zynk page is closed. This module is the sending half:

  * Subscriptions are stored per paired device (keyed by the same device
    fingerprint as the capability grants, never the token) in a small
    JSON file under the per-user data folder.
  * Each delivery is encrypted with RFC 8291 `aes128gcm` (ECDH + HKDF +
    AES-128-GCM from `cryptography`, already a project dependency for
    TLS) and signed with a per-install VAPID key (RFC 8292, ES256).
  * Sending runs on its own daemon thread fed by a bounded queue, so a
    slow push service can never stall the feature plane. A subscription
    whose endpoint answers 404/410 is pruned.
  * Nothing about a notification is logged here - no titles, bodies,
    endpoints or keys ever reach a log line.

If `cryptography` is unavailable the service degrades to a no-op that
reports `available=False`; the in-app notification list keeps working.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import queue
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from .capabilities import CAP_NOTIFY

MAX_PAYLOAD_BYTES = 3000
DEFAULT_TTL = 3600


def _b64u_encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text):
    if isinstance(text, bytes):
        text = text.decode("ascii")
    text = str(text or "").strip()
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _hkdf_extract(salt, ikm):
    return hmac.new(salt, ikm, hashlib.sha256).digest()


def _hkdf_expand(prk, info, length):
    out = b""
    block = b""
    counter = 1
    while len(out) < length:
        block = hmac.new(
            prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def _public_raw(public_key):
    """Uncompressed P-256 public key bytes (0x04 || X || Y), 65 bytes."""
    from cryptography.hazmat.primitives.asymmetric import ec

    numbers = public_key.public_numbers()
    size = (public_key.curve.key_size + 7) // 8
    return (b"\x04" + numbers.x.to_bytes(size, "big")
            + numbers.y.to_bytes(size, "big"))


def encrypt_push_payload(payload, receiver_public_raw, auth_secret,
                         sender_private=None):
    """RFC 8291 aes128gcm encryption -> body bytes ready to POST.

    `payload` is the plaintext (already size-checked by the caller).
    The result is salt(16) || record-size(4BE) || sender-public(65) ||
    AES-128-GCM(payload || 0x02).
    """
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(receiver_public_raw) != 65 or receiver_public_raw[0] != 4:
        raise ValueError("bad receiver public key")
    if sender_private is None:
        sender_private = ec.generate_private_key(ec.SECP256R1())
    sender_public = _public_raw(sender_private.public_key())
    receiver_public = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), bytes(receiver_public_raw))
    shared = sender_private.exchange(ec.ECDH(), receiver_public)
    salt = os.urandom(16)
    prk_key = _hkdf_extract(bytes(auth_secret), shared)
    key_info = b"WebPush: info\x00" + bytes(receiver_public_raw) + sender_public
    ikm = _hkdf_expand(prk_key, key_info, 32)
    prk = _hkdf_extract(salt, ikm)
    cek = _hkdf_expand(prk, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf_expand(prk, b"Content-Encoding: nonce\x00", 12)
    ciphertext = AESGCM(cek).encrypt(
        nonce, bytes(payload) + b"\x02", None)
    return salt + struct.pack(">I", 4096) + sender_public + ciphertext


def vapid_authorization(endpoint, private_key, subject, now=None):
    """(Authorization header value, Crypto-Key value) for one push POST."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import (
        decode_dss_signature,
    )

    parts = urllib.parse.urlsplit(endpoint)
    audience = f"{parts.scheme}://{parts.netloc}"
    now = int(time.time() if now is None else now)
    header = {"typ": "JWT", "alg": "ES256"}
    claims = {"aud": audience, "exp": now + 12 * 3600, "sub": subject}
    signing_input = (
        _b64u_encode(json.dumps(
            header, separators=(",", ":")).encode("utf-8"))
        + "." + _b64u_encode(json.dumps(
            claims, separators=(",", ":")).encode("utf-8"))
    )
    der = private_key.sign(
        signing_input.encode("ascii"),
        ec.ECDSA(hashes.SHA256()),
    )
    r, s = decode_dss_signature(der)
    size = (private_key.curve.key_size + 7) // 8
    signature = r.to_bytes(size, "big") + s.to_bytes(size, "big")
    jwt = signing_input + "." + _b64u_encode(signature)
    crypto_key = "p256ecdsa=" + _b64u_encode(
        _public_raw(private_key.public_key()))
    return f"Bearer {jwt}", crypto_key


class PushService:
    """Subscription store + bounded sending thread for Web Push."""

    def __init__(self, has_capability, key_path=None, subs_path=None,
                 subject="mailto:zynk@localhost", timeout=10):
        self._has_capability = has_capability
        self._key_path = key_path
        self._subs_path = subs_path
        self._subject = subject or "mailto:zynk@localhost"
        self._timeout = timeout
        self._lock = threading.Lock()
        self._subs = self._load_subs()
        self._private_key = None
        self._queue = queue.Queue(maxsize=200)
        self._stop = threading.Event()
        self._thread = None
        self._stats = {"sent": 0, "failed": 0, "pruned": 0, "dropped": 0}

    # -- keys ---------------------------------------------------------------
    def _load_key(self):
        if self._private_key is not None:
            return self._private_key
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        key = None
        if self._key_path and os.path.isfile(self._key_path):
            try:
                with open(self._key_path, "rb") as fh:
                    key = serialization.load_pem_private_key(
                        fh.read(), password=None)
            except Exception:
                key = None
        if key is None:
            key = ec.generate_private_key(ec.SECP256R1())
            if self._key_path:
                try:
                    parent = os.path.dirname(os.path.abspath(self._key_path))
                    os.makedirs(parent, exist_ok=True)
                    pem = key.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    )
                    tmp = self._key_path + ".tmp"
                    with open(tmp, "wb") as fh:
                        fh.write(pem)
                    os.replace(tmp, self._key_path)
                except OSError:
                    pass
        self._private_key = key
        return key

    def available(self):
        try:
            self._load_key()
            return True
        except Exception:
            return False

    def public_key_b64(self):
        """The VAPID application server key, base64url, for the browser."""
        return _b64u_encode(_public_raw(self._load_key().public_key()))

    # -- subscriptions --------------------------------------------------------
    def _load_subs(self):
        if not self._subs_path:
            return {}
        try:
            with open(self._subs_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return {str(k): dict(v) for k, v in data.items()
                        if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    def _save_subs_locked(self):
        if not self._subs_path:
            return
        try:
            parent = os.path.dirname(os.path.abspath(self._subs_path))
            os.makedirs(parent, exist_ok=True)
            tmp = self._subs_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._subs, fh)
            os.replace(tmp, self._subs_path)
        except OSError:
            pass

    def subscribe(self, device, endpoint, p256dh, auth):
        """Store one validated subscription for a device. Raises ValueError."""
        device = str(device or "")
        endpoint = str(endpoint or "").strip()
        if not device:
            raise ValueError("bad device")
        if not endpoint.startswith("https://") or len(endpoint) > 2048:
            raise ValueError("bad endpoint")
        try:
            pub = _b64u_decode(p256dh)
            secret = _b64u_decode(auth)
        except Exception:
            raise ValueError("bad keys")
        if len(pub) != 65 or pub[0] != 4 or len(secret) != 16:
            raise ValueError("bad keys")
        record = {
            "endpoint": endpoint,
            "p256dh": _b64u_encode(pub),
            "auth": _b64u_encode(secret),
        }
        with self._lock:
            self._subs[device] = record
            self._save_subs_locked()
        return True

    def unsubscribe(self, device, endpoint=None):
        device = str(device or "")
        with self._lock:
            current = self._subs.get(device)
            if current is None:
                return False
            if endpoint and current.get("endpoint") != endpoint:
                return False
            del self._subs[device]
            self._save_subs_locked()
        return True

    def subscription_count(self, device=None):
        with self._lock:
            if device is not None:
                return 1 if str(device) in self._subs else 0
            return len(self._subs)

    def stats(self):
        with self._lock:
            data = dict(self._stats)
            data["subscriptions"] = len(self._subs)
            data["running"] = bool(
                self._thread is not None and self._thread.is_alive())
            data["queued"] = self._queue.qsize()
        return data

    # -- lifecycle -------------------------------------------------------------
    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            thread = threading.Thread(
                target=self._run, name="zynk-push", daemon=True)
            self._thread = thread
            thread.start()
        return True

    def stop(self, timeout=2.0):
        self._stop.set()
        with self._lock:
            thread = self._thread
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=float(timeout))
        with self._lock:
            if self._thread is thread:
                self._thread = None
        return True

    # -- sending -----------------------------------------------------------------
    def enqueue(self, item):
        """Queue one notification dict for every subscribed granted device."""
        if not isinstance(item, dict):
            return False
        title = str(item.get("title") or item.get("app") or "Notification")
        body = str(item.get("body") or "")
        payload = {
            "title": title[:120],
            "body": body[:300],
            "tag": str(item.get("id") or "")[:80],
            "url": "/",
        }
        try:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except Exception:
            return False
        if len(raw) > MAX_PAYLOAD_BYTES:
            return False
        try:
            self._queue.put_nowait(raw)
        except queue.Full:
            with self._lock:
                self._stats["dropped"] += 1
            return False
        return True

    def _run(self):
        while not self._stop.is_set():
            try:
                raw = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._deliver_all(raw)
            except Exception:
                pass
            finally:
                self._queue.task_done()
        with self._lock:
            self._thread = None

    def _deliver_all(self, raw):
        with self._lock:
            targets = [(dev, dict(rec)) for dev, rec in self._subs.items()]
        if not targets:
            return
        try:
            private_key = self._load_key()
        except Exception:
            with self._lock:
                self._stats["failed"] += len(targets)
            return
        for device, record in targets:
            try:
                if not self._has_capability(device, CAP_NOTIFY):
                    continue
            except Exception:
                continue
            self._deliver_one(device, record, raw, private_key)

    def _deliver_one(self, device, record, raw, private_key):
        endpoint = record.get("endpoint") or ""
        try:
            body = encrypt_push_payload(
                raw, _b64u_decode(record.get("p256dh") or ""),
                _b64u_decode(record.get("auth") or ""))
            authorization, crypto_key = vapid_authorization(
                endpoint, private_key, self._subject)
        except Exception:
            with self._lock:
                self._stats["failed"] += 1
            return False
        request = urllib.request.Request(
            endpoint, data=body, method="POST", headers={
                "Authorization": authorization,
                "Crypto-Key": crypto_key,
                "Content-Encoding": "aes128gcm",
                "Content-Type": "application/octet-stream",
                "TTL": str(DEFAULT_TTL),
                "Urgency": "normal",
            })
        try:
            with urllib.request.urlopen(
                    request, timeout=self._timeout) as response:
                response.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                if self.unsubscribe(device, endpoint):
                    with self._lock:
                        self._stats["pruned"] += 1
                return False
            with self._lock:
                self._stats["failed"] += 1
            return False
        except Exception:
            with self._lock:
                self._stats["failed"] += 1
            return False
        with self._lock:
            self._stats["sent"] += 1
        return True


# Short alias for callers/tests.
WebPushService = PushService
