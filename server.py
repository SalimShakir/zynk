import asyncio
import base64
import collections
import ctypes
import importlib
import ipaddress
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import qrcode
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote, urlsplit
from aiohttp import web

# The feature plane (M2/M2.5). A central registry, a dispatcher, a bus, a
# private executor, the owner's capability grants, short-lived approval
# nonces and an audit trail. It never touches the real-time input path,
# and the only server-side hooks are the dispatch tail and the
# per-connection feature pump.
from features import (
    CAP_NOTIFY,
    CAP_TRANSFER,
    CAPABILITIES,
    CAPABILITY_LABELS,
    FeatureService,
    is_device_id,
)
from features.clipboard_sync import ClipboardSyncService
from features.controls import register_all
from features.notifications import NotificationService
from features.push import PushService
from features.sources.opencode import OpenCodeSource
from features.transfer import (
    UPLOAD_CHUNK,
    TransferError,
    TransferStore,
    safe_filename,
)

try:
    import vgamepad as vg
except Exception:  # macOS has no vgamepad build; Linux may miss uinput
    vg = None

# Optional: per-user Let's Encrypt issuance (pure Python, no certbot, no admin
# rights). Without these packages the dev wildcard cert still works and the
# server simply falls back to plain HTTP.
try:
    import josepy as jose
    from acme import challenges as acme_challenges
    from acme import client as acme_client
    from acme import crypto_util as acme_crypto_util
    from acme import errors as acme_errors
    from acme import messages as acme_messages
    from cryptography import x509 as crypto_x509
    from cryptography.hazmat.primitives import serialization as crypto_serialization
    from cryptography.hazmat.primitives.asymmetric import ec as crypto_ec
    from cryptography.hazmat.primitives.asymmetric import rsa as crypto_rsa
    HAS_ACME = True
except Exception:
    HAS_ACME = False

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
HAS_VGAMEPAD = vg is not None

if IS_WINDOWS:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def user_data_dir():
    """Writable per-user folder for the generated QR images."""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    elif IS_MACOS:
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "Zynk")


def downloads_dir():
    """The user's Downloads folder.

    Phone->PC files land here by default so they show up in the normal
    Downloads view instead of a hidden app-data folder.
    """
    if IS_WINDOWS:
        base = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    else:
        base = os.path.expanduser("~")
    return os.path.join(base, "Downloads")


# When frozen into a single .exe, bundled files live in a read-only temp folder.
# Keep generated files (QR images) in a writable per-user folder.
if getattr(sys, "frozen", False):
    RESOURCE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    DATA_DIR = user_data_dir()
else:
    RESOURCE_DIR = BASE_DIR
    DATA_DIR = BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)


def get_local_hostname():
    """Return the lowercased mDNS .local hostname for this PC."""
    host = (socket.gethostname() or "pc").strip().lower()
    if not host:
        host = "pc"
    return host if host.endswith(".local") else f"{host}.local"


# --------------------------------------------------------------- Device ID
# This PC's permanent subdomain label: pad-<8 lowercase alnum chars>, e.g.
# pad-a8f3k9m2. Generated once on the very first run and stored in
# %LOCALAPPDATA%/Zynk/device.json, so the hostname, certificate and the
# phone's saved home-screen URL never change — across reboots, Wi-Fi/IP
# changes and app updates. Each PC gets its own subdomain, so users never
# interfere with each other.
_DEVICE_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789"
_DEVICE_ID_LEN = 8
_DEVICE_ID_LOCK = threading.Lock()
_DEVICE_ID = None


def device_id_path():
    """%LOCALAPPDATA%/Zynk/device.json — this PC's permanent identity."""
    return os.path.join(user_data_dir(), "device.json")


def _valid_device_id(value):
    """Return a normalised pad-<8 lowercase alnum> ID, or None."""
    value = str(value or "").strip().lower()
    tail = value[4:] if value.startswith("pad-") else ""
    if len(tail) != _DEVICE_ID_LEN:
        return None
    if any(ch not in _DEVICE_ALPHABET for ch in tail):
        return None
    return "pad-" + tail


def get_device_id():
    """This PC's permanent device ID, generating and saving it on first run."""
    global _DEVICE_ID
    with _DEVICE_ID_LOCK:
        if _DEVICE_ID is not None:
            return _DEVICE_ID
        dev = None
        try:
            with open(device_id_path(), "r", encoding="utf-8") as fh:
                dev = _valid_device_id(json.load(fh).get("sub"))
        except FileNotFoundError:
            pass
        except Exception as exc:
            print(f"[!] Could not read {device_id_path()}: {exc!r} - making a new device ID")
        if dev is None:
            dev = "pad-" + "".join(
                secrets.choice(_DEVICE_ALPHABET) for _ in range(_DEVICE_ID_LEN)
            )
            try:
                payload = {"sub": dev, "created": datetime.now(timezone.utc).isoformat()}
                _atomic_write(device_id_path(), json.dumps(payload, indent=2).encode("utf-8"))
                print(f"[+] Device ID {dev} saved to {device_id_path()}")
            except Exception as exc:
                print(f"[!] Could not save {device_id_path()}: {exc!r}")
        _DEVICE_ID = dev
        return dev


def device_host():
    """This PC's permanent hostname: <device_id>.0009847.xyz."""
    return f"{get_device_id()}.{CERT_DOMAIN}"


# ------------------------------------------------------------------- TLS
# Zynk serves real local HTTPS/WSS on the LAN. Every PC first gets a
# permanent identity: a random device ID (pad-<8 chars>, generated once and
# kept in %LOCALAPPDATA%/Zynk/device.json). The Zynk DNS worker at
# https://api.0009847.xyz keeps <device_id>.0009847.xyz pointed at this PC's
# current LAN IP — POST /register-device {"sub","ip"} on every startup and
# whenever the IP changes. Certificates come from two places, in this order:
#   1. ./certs/certificates/_.0009847.xyz.crt/.key — the dev wildcard pair
#      dropped in manually (find_domain_cert below).
#   2. A per-user Let's Encrypt certificate for <device_id>.0009847.xyz that
#      Zynk issues by itself, stored in
#      %LOCALAPPDATA%/Zynk/certs/<device_id>.0009847.xyz.{crt,key}. Nothing
#      private ships with the download: the worker does the DNS-01 touch —
#      POST /acme-txt {"sub","token","action"} sets/clears the TXT record
#      during issuance (sub = the device ID).
# Phones then open https://<device_id>.0009847.xyz:<port> with no browser
# warnings, and the hostname survives Wi-Fi / IP changes forever. Without any
# certificate the server falls back cleanly to plain http://<local-ip>:<port>
# and upgrades itself once one is issued.
CERT_DOMAIN = "0009847.xyz"
PORT = 8000
API_BASE = "https://api.0009847.xyz"
ACME_DIRECTORY = "https://acme-v02.api.letsencrypt.org/directory"
CERT_RENEW_DAYS = 25  # (re)issue once less than this many days remain
ACME_DNS_WAIT = 5.0   # seconds for the worker's TXT record to propagate

_CERT_CACHE = {"at": 0.0, "pair": (None, None)}


def _cert_search_dirs():
    """Folders that may hold ./certs: the script dir, frozen bundle, exe dir."""
    dirs = [BASE_DIR, RESOURCE_DIR]
    if getattr(sys, "frozen", False):
        dirs.insert(0, os.path.dirname(os.path.abspath(sys.executable)))
    return list(dict.fromkeys(dirs))


def find_domain_cert():
    """Return (cert_file, key_file) for ./certs/certificates/_.0009847.xyz.*, or (None, None).

    The pair must actually load via the ssl module; a stale or mismatched pair
    is reported and ignored so the server still comes up on plain HTTP.
    """
    now = time.monotonic()
    if now - _CERT_CACHE["at"] < 2.0:  # same short memo as the Tailscale probe
        return _CERT_CACHE["pair"]
    pair = (None, None)
    for base in _cert_search_dirs():
        cert_file = os.path.join(base, "certs", "certificates", f"_.{CERT_DOMAIN}.crt")
        key_file = os.path.join(base, "certs", "certificates", f"_.{CERT_DOMAIN}.key")
        if not (os.path.isfile(cert_file) and os.path.isfile(key_file)):
            continue
        try:
            probe = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            probe.load_cert_chain(cert_file, key_file)
            pair = (cert_file, key_file)
            break
        except Exception as exc:
            print(f"[!] Ignoring unusable TLS cert pair {cert_file}: {exc!r}")
    _CERT_CACHE["at"] = now
    _CERT_CACHE["pair"] = pair
    return pair


def make_ssl_context():
    """TLS context from the best available cert (dev wildcard or per-user),
    or None when neither exists (plain HTTP)."""
    cert_file, key_file = tls_cert_pair()
    if cert_file is None:
        return None
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_file, key_file)
    return ctx


def lan_urls():
    """(primary, fallback) phone URLs matching the scheme this server serves.

    With a certificate: https://<device_id>.0009847.xyz:<port> — the permanent
    QR URL, which keeps working across Wi-Fi / IP changes because the DNS
    worker re-points the subdomain. Without one: plain http://<local-ip>:<port>,
    and no separate fallback URL.
    """
    ip = get_local_ip()
    if tls_cert_pair()[0] is not None:
        host = device_host() if _usable_lan_ip(ip) else str(ip)
        return f"https://{host}:{PORT}", f"https://{ip}:{PORT}"
    return f"http://{ip}:{PORT}", ""


def local_qr_url():
    """The PC-only page that shows the current pairing PIN.

    The scheme follows the one this server actually serves, so the printed
    URL opens in a browser on this PC instead of failing the handshake.
    """
    scheme = "https" if tls_cert_pair()[0] is not None else "http"
    return f"{scheme}://127.0.0.1:{PORT}/qr"


# --------------------------------------------- Zynk DNS worker + per-user ACME
_USER_CERT_CACHE = {"at": 0.0, "host": None, "status": (None, None, None)}
_DEV_REG_LOCK = threading.Lock()
# The address the DNS worker currently holds for this device, plus the ones
# with a POST in flight. A set of every address ever announced would be
# wrong: coming back to a network used earlier has to re-announce it, or the
# record keeps pointing at the address we left behind.
_DEV_REG_CONFIRMED = {"ip": None}
_DEV_REG_PENDING = set()
_ISSUE_LOCK = threading.Lock()
_ISSUE_THREAD = None
_TLS_SWAP = {"loop": None, "event": None}


def user_cert_dir():
    """Per-user certificate store, outside the app folder and every build."""
    return os.path.join(user_data_dir(), "certs")


def _worker_post(path, payload, timeout=10.0):
    """POST JSON to the Zynk DNS worker; True only on a 2xx reply.

    The named User-Agent matters: Cloudflare's edge answers 403 to the
    default Python-urllib agent.
    """
    req = urllib.request.Request(
        API_BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Zynk/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def register_device(ip=None):
    """Keep <device_id>.0009847.xyz pointed at this PC's current LAN IP.

    POSTs {"sub": device_id, "ip": local_ip} to the Zynk DNS worker on every
    startup and whenever the LAN IP changes (the swap watcher calls this on a
    timer). It is a no-op while the address the worker already holds is still
    ours, so the watcher can call it every 30 s without flooding the worker.

    The remembered address is the one the worker last *confirmed*, not every
    address ever announced: returning to a network used earlier has to
    re-announce it, otherwise the DNS record keeps pointing at the address we
    left behind and the permanent hostname stops resolving to this PC.

    Fire-and-forget: the POST runs on a daemon thread so startup never blocks.
    """
    if ip is None:
        ip = get_local_ip()
    if not _usable_lan_ip(ip):
        return
    dev = get_device_id()
    with _DEV_REG_LOCK:
        if ip == _DEV_REG_CONFIRMED["ip"] or ip in _DEV_REG_PENDING:
            return
        _DEV_REG_PENDING.add(ip)

    def run():
        if _worker_post("/register-device", {"sub": dev, "ip": ip}):
            with _DEV_REG_LOCK:
                _DEV_REG_PENDING.discard(ip)
                _DEV_REG_CONFIRMED["ip"] = ip
            print(f"[+] {dev}.{CERT_DOMAIN} -> {ip} (Zynk DNS worker)")
        else:
            with _DEV_REG_LOCK:
                _DEV_REG_PENDING.discard(ip)
            print("[!] Zynk DNS worker unreachable - will retry later")

    threading.Thread(target=run, daemon=True, name="zynk-device-reg").start()


def _user_cert_status(host):
    """(days_left, cert_file, key_file) for the stored per-user cert of host.

    (None, None, None) when there is no usable pair: missing files, an
    unreadable certificate, or one that has already expired.
    """
    if not HAS_ACME:
        return (None, None, None)
    now = time.monotonic()
    if _USER_CERT_CACHE["host"] == host and now - _USER_CERT_CACHE["at"] < 2.0:
        return _USER_CERT_CACHE["status"]
    status = (None, None, None)
    cert_file = os.path.join(user_cert_dir(), f"{host}.crt")
    key_file = os.path.join(user_cert_dir(), f"{host}.key")
    if os.path.isfile(cert_file) and os.path.isfile(key_file):
        try:
            with open(cert_file, "rb") as fh:
                cert = crypto_x509.load_pem_x509_certificate(fh.read())
            not_after = cert.not_valid_after_utc
            if not_after > datetime.now(timezone.utc):
                try:
                    sans = cert.extensions.get_extension_for_class(
                        crypto_x509.SubjectAlternativeName)
                    names = sans.value.get_values_for_type(crypto_x509.DNSName)
                except Exception:
                    names = [host]
                if host in names:
                    days = (not_after - datetime.now(timezone.utc)).total_seconds() / 86400.0
                    status = (days, cert_file, key_file)
        except Exception as exc:
            print(f"[!] Ignoring unreadable per-user TLS cert {cert_file}: {exc!r}")
    _USER_CERT_CACHE.update(at=now, host=host, status=status)
    return status


def find_user_cert(host=None):
    """(cert_file, key_file) for this device's per-user cert, or (None, None).

    A still-valid cert is returned even when a renewal is due, so the server
    keeps serving HTTPS while the renewal runs in the background.
    """
    if host is None:
        ip = get_local_ip()
        host = device_host() if _usable_lan_ip(ip) else None
    if not host:
        return (None, None)
    _days, cert_file, key_file = _user_cert_status(host)
    return (cert_file, key_file)


def tls_cert_pair():
    """Best available cert pair: the dev wildcard first, then the per-user cert."""
    pair = find_domain_cert()
    if pair[0] is not None:
        return pair
    return find_user_cert()


def _atomic_write(path, data):
    """Write bytes so a reader never sees a half-written cert or key."""
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    try:
        os.chmod(tmp, 0o600)  # keys stay user-only where the platform allows
    except Exception:
        pass
    os.replace(tmp, path)


def _load_or_create_acme_account_key():
    """(jose.JWK, pem) for the persistent per-user Let's Encrypt account key."""
    path = os.path.join(user_cert_dir(), "acme-account.key")
    os.makedirs(user_cert_dir(), exist_ok=True)
    if os.path.isfile(path):
        try:
            with open(path, "rb") as fh:
                pem = fh.read()
            return jose.JWK.load(pem), pem
        except Exception:
            print("[!] Stored ACME account key unreadable - creating a new one")
    key = crypto_rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        crypto_serialization.Encoding.PEM,
        crypto_serialization.PrivateFormat.PKCS8,
        crypto_serialization.NoEncryption(),
    )
    _atomic_write(path, pem)
    return jose.JWK.load(pem), pem


def issue_user_cert(host, sub):
    """Issue one Let's Encrypt cert for host via a pure-Python ACME DNS-01 flow.

    Blocking (network + DNS waits) — run from a worker thread, never from the
    event loop. The Zynk worker sets and clears the DNS-01 TXT record for
    "_acme-challenge.<host>" (sub is the first DNS label, e.g. the device ID),
    so no Cloudflare credentials ever touch this machine. Returns
    (cert_file, key_file), or (None, None) on failure.
    """
    os.makedirs(user_cert_dir(), exist_ok=True)
    txt_set = False
    try:
        # 1) Account: created on the very first run, reused afterwards.
        account_key, _pem = _load_or_create_acme_account_key()
        net = acme_client.ClientNetwork(account_key, user_agent="Zynk")
        directory = acme_client.ClientV2.get_directory(ACME_DIRECTORY, net)
        client = acme_client.ClientV2(directory, net=net)
        try:
            client.new_account(acme_messages.NewRegistration.from_data(
                terms_of_service_agreed=True))
        except acme_errors.ConflictError as exc:
            net.account = acme_messages.RegistrationResource(
                uri=exc.location, body=acme_messages.Registration())

        # 2) A fresh ECDSA key + CSR, for this host only.
        cert_key = crypto_ec.generate_private_key(crypto_ec.SECP256R1())
        key_pem = cert_key.private_bytes(
            crypto_serialization.Encoding.PEM,
            crypto_serialization.PrivateFormat.PKCS8,
            crypto_serialization.NoEncryption(),
        )
        order = client.new_order(acme_crypto_util.make_csr(key_pem, [host]))

        # 3) DNS-01: the worker publishes the validation digest as a TXT record.
        challb = response = validation = None
        for authzr in order.authorizations:
            for ch in authzr.body.challenges:
                if isinstance(ch.chall, acme_challenges.DNS01):
                    challb = ch
                    response, validation = ch.chall.response_and_validation(account_key)
        if challb is None or validation is None:
            raise RuntimeError("the ACME server offered no dns-01 challenge")
        if not _worker_post("/acme-txt", {"sub": sub, "token": validation, "action": "set"}):
            raise RuntimeError("Zynk DNS worker could not set the ACME TXT record")
        txt_set = True
        time.sleep(ACME_DNS_WAIT)  # let the TXT record propagate

        # 4) Answer, wait for validation, finalize, fetch the issued chain.
        client.answer_challenge(challb, response)
        finalized = client.poll_and_finalize(order, datetime.now() + timedelta(seconds=120))
        if not finalized.fullchain_pem:
            raise RuntimeError("empty certificate returned by the ACME server")

        # 5) Store the pair where find_user_cert() expects it.
        cert_file = os.path.join(user_cert_dir(), f"{host}.crt")
        key_file = os.path.join(user_cert_dir(), f"{host}.key")
        _atomic_write(cert_file, finalized.fullchain_pem.encode("utf-8"))
        _atomic_write(key_file, key_pem)
        print(f"[+] Let's Encrypt certificate issued for {host}")
        return cert_file, key_file
    except Exception as exc:
        print(f"[!] Could not issue a per-user HTTPS certificate for {host}: {exc!r}")
        return (None, None)
    finally:
        if txt_set:
            _worker_post("/acme-txt", {"sub": sub, "action": "clear"})


def _issue_and_publish(host, sub):
    """Worker thread: issue/renew, then wake the server to swap onto the new cert."""
    if issue_user_cert(host, sub)[0] is None:
        return
    _USER_CERT_CACHE.update(at=0.0, host=None, status=(None, None, None))
    register_device()  # make sure <device_id>.0009847.xyz resolves for phones
    loop, event = _TLS_SWAP["loop"], _TLS_SWAP["event"]
    if loop is not None and event is not None:
        try:
            loop.call_soon_threadsafe(event.set)
        except Exception:
            pass


def ensure_user_cert():
    """Make sure a fresh per-user cert exists; (re)issue in the background.

    Returns the pair usable right now — possibly (None, None) while the very
    first certificate is still being issued.
    """
    global _ISSUE_THREAD
    if not HAS_ACME or find_domain_cert()[0] is not None:
        return (None, None)  # no acme/cryptography, or dev wildcard present
    ip = get_local_ip()
    if not _usable_lan_ip(ip):
        return (None, None)
    dev = get_device_id()
    host = f"{dev}.{CERT_DOMAIN}"
    days, cert_file, key_file = _user_cert_status(host)
    if cert_file is not None and days > CERT_RENEW_DAYS:
        return (cert_file, key_file)
    with _ISSUE_LOCK:
        if _ISSUE_THREAD is not None and _ISSUE_THREAD.is_alive():
            return (cert_file, key_file)
        reason = "renewing (expiring soon)" if cert_file is not None else "issuing a new one"
        print(f"[*] Per-user HTTPS certificate for {host}: {reason}")
        _ISSUE_THREAD = threading.Thread(
            target=_issue_and_publish, args=(host, dev),
            daemon=True, name="zynk-acme")
        _ISSUE_THREAD.start()
    return (cert_file, key_file)


# ------------------------------------------------------ Trusted phone tokens
# A phone that pairs once (QR scan, ?pin= link or manual PIN entry) is handed
# a long-lived device token. The phone stores it in localStorage and replays
# it over wss:// when opened from its home-screen PWA, so reconnecting needs
# zero rescanning. Tokens live in %LOCALAPPDATA%/Zynk/trusted_devices.json;
# "Forget phones" in the desktop app (or deleting the file) revokes them all,
# and every phone then falls back to the PIN / QR pairing screen.
MAX_TRUSTED_DEVICES = 16
_TRUSTED_LOCK = threading.Lock()


def trusted_devices_path():
    """%LOCALAPPDATA%/Zynk/trusted_devices.json — the paired-phone store."""
    return os.path.join(user_data_dir(), "trusted_devices.json")


def _load_trusted_devices():
    try:
        with open(trusted_devices_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        devices = data.get("devices") if isinstance(data, dict) else None
        if isinstance(devices, dict):
            return {str(k): v for k, v in devices.items() if isinstance(v, dict)}
    except FileNotFoundError:
        pass
    except Exception as exc:
        print(f"[!] Could not read {trusted_devices_path()}: {exc!r}")
    return {}


def _save_trusted_devices(devices):
    try:
        payload = json.dumps({"devices": devices}, indent=2).encode("utf-8")
        _atomic_write(trusted_devices_path(), payload)
    except Exception as exc:
        print(f"[!] Could not save {trusted_devices_path()}: {exc!r}")


def issue_device_token():
    """Create and persist a long-lived token for a phone that just paired."""
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc).isoformat()
    with _TRUSTED_LOCK:
        devices = _load_trusted_devices()
        devices[token] = {"created": now, "last_seen": now}
        if len(devices) > MAX_TRUSTED_DEVICES:  # drop the oldest pairings
            ordered = sorted(devices.items(), key=lambda kv: str(kv[1].get("created", "")))
            for key, _entry in ordered[: len(devices) - MAX_TRUSTED_DEVICES]:
                devices.pop(key, None)
        _save_trusted_devices(devices)
    return token


def check_device_token(token):
    """True when a phone's saved device token is still trusted."""
    value = str(token or "").strip()
    if not value:
        return False
    with _TRUSTED_LOCK:
        devices = _load_trusted_devices()
        entry = devices.get(value)
        if not isinstance(entry, dict):
            return False
        entry["last_seen"] = datetime.now(timezone.utc).isoformat()
        _save_trusted_devices(devices)
    return True


def revoke_trusted_devices():
    """Forget every paired phone; they fall back to the PIN / QR screen."""
    with _TRUSTED_LOCK:
        _save_trusted_devices({})
    # Revocation also retires the PIN: a phone that saw it must not be able to
    # re-pair with it after the owner pressed "Forget phones".
    set_pairing_pin(new_pin())
    print("[*] Trusted phones forgotten - they will need the new PIN")


# ---------------------------------------------------------------- Native input
# Windows uses SendInput via ctypes; Linux/macOS use pynput (installed only on
# those platforms, see requirements.txt). The pynput controller is created
# lazily so importing the server never requires a display.
user32 = ctypes.windll.user32 if IS_WINDOWS else None
PUL = ctypes.POINTER(ctypes.c_ulong)

_PYNPUT_MOUSE = None
_PYNPUT_KEYBOARD = None
_PYNPUT_TRIED = False


def _pynput_controllers():
    """Return (mouse, keyboard) pynput controllers, or (None, None)."""
    global _PYNPUT_MOUSE, _PYNPUT_KEYBOARD, _PYNPUT_TRIED
    if IS_WINDOWS:
        return None, None
    if not _PYNPUT_TRIED:
        _PYNPUT_TRIED = True
        try:
            from pynput import keyboard, mouse

            _PYNPUT_MOUSE = mouse.Controller()
            _PYNPUT_KEYBOARD = keyboard.Controller()
        except Exception as exc:
            print(f"[!] Native keyboard/mouse backend unavailable: {exc!r}")
    return _PYNPUT_MOUSE, _PYNPUT_KEYBOARD


class MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", PUL),
    ]


class KeybdInput(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", PUL),
    ]


class Input_I(ctypes.Union):
    _fields_ = [("mi", MouseInput), ("ki", KeybdInput)]


class Input(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("ii", Input_I)]


INPUT_MOUSE = 0
INPUT_KEYBOARD = 1


def send_input(itype, ii):
    x = Input(ctypes.c_ulong(itype), ii)
    user32.SendInput(1, ctypes.pointer(x), ctypes.sizeof(x))


def _non_windows_screen_size():
    """Best-effort primary display size for Linux/macOS (no Tk threading)."""
    if IS_MACOS:
        try:
            class CGPoint(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

            class CGSize(ctypes.Structure):
                _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

            class CGRect(ctypes.Structure):
                _fields_ = [("origin", CGPoint), ("size", CGSize)]

            framework = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
            cg = ctypes.cdll.LoadLibrary(framework)
            cg.CGMainDisplayID.restype = ctypes.c_uint32
            cg.CGDisplayBounds.argtypes = [ctypes.c_uint32]
            cg.CGDisplayBounds.restype = CGRect
            bounds = cg.CGDisplayBounds(cg.CGMainDisplayID())
            # CGDisplayBounds is in points, matching Quartz mouse coordinates.
            return int(bounds.size.width), int(bounds.size.height)
        except Exception:
            return 1920, 1080

    # Linux: xrandr covers X11 (including XWayland).
    try:
        import re

        out = subprocess.run(
            ["xrandr", "--current"], capture_output=True, text=True, timeout=3
        )
        for line in out.stdout.splitlines():
            if " connected" not in line:
                continue
            for part in line.split():
                match = re.match(r"^(\d+)x(\d+)\+", part)
                if match:
                    return int(match.group(1)), int(match.group(2))
    except Exception:
        pass
    return 1920, 1080


if IS_WINDOWS:
    _SCREEN_W = user32.GetSystemMetrics(0) or 1920
    _SCREEN_H = user32.GetSystemMetrics(1) or 1080
else:
    _SCREEN_W, _SCREEN_H = 1920, 1080


def refresh_screen_size():
    global _SCREEN_W, _SCREEN_H
    if IS_WINDOWS:
        _SCREEN_W = user32.GetSystemMetrics(0) or 1920
        _SCREEN_H = user32.GetSystemMetrics(1) or 1080
    else:
        _SCREEN_W, _SCREEN_H = _non_windows_screen_size()
    return _SCREEN_W, _SCREEN_H


def move_mouse_raw(dx: int, dy: int):
    if dx == 0 and dy == 0:
        return
    if not IS_WINDOWS:
        mouse, _ = _pynput_controllers()
        if mouse is not None:
            try:
                mouse.move(int(dx), int(dy))
            except Exception:
                pass
        return
    extra = ctypes.c_ulong(0)
    ii_ = Input_I()
    ii_.mi = MouseInput(dx, dy, 0, 0x0001, 0, ctypes.pointer(extra))  # MOUSEEVENTF_MOVE
    send_input(INPUT_MOUSE, ii_)


def move_mouse_abs(nx: float, ny: float):
    """Move cursor to normalized primary-screen coordinates (0..1, 0..1)."""
    if not IS_WINDOWS:
        mouse, _ = _pynput_controllers()
        if mouse is not None:
            try:
                # Cached by refresh_screen_size() on connect; avoid running
                # xrandr on every pen/mouse event.
                width, height = _SCREEN_W, _SCREEN_H
                mouse.position = (
                    int(max(0.0, min(1.0, float(nx))) * max(1, width - 1)),
                    int(max(0.0, min(1.0, float(ny))) * max(1, height - 1)),
                )
            except Exception:
                pass
        return
    ax = int(max(0.0, min(1.0, float(nx))) * 65535)
    ay = int(max(0.0, min(1.0, float(ny))) * 65535)
    extra = ctypes.c_ulong(0)
    ii_ = Input_I()
    ii_.mi = MouseInput(ax, ay, 0, 0x8001, 0, ctypes.pointer(extra))  # MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE
    send_input(INPUT_MOUSE, ii_)


# ---------------------------------------------------------------- Windows Ink Pen (optional)
class _Point(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _PointerInfo(ctypes.Structure):
    _fields_ = [
        ("pointerType", ctypes.c_uint32),
        ("pointerId", ctypes.c_uint32),
        ("frameId", ctypes.c_uint32),
        ("pointerFlags", ctypes.c_uint32),
        ("sourceDevice", ctypes.c_void_p),
        ("hwndTarget", ctypes.c_void_p),
        ("ptPixelLocation", _Point),
        ("ptHimetricLocation", _Point),
        ("ptPixelLocationRaw", _Point),
        ("ptHimetricLocationRaw", _Point),
        ("dwTime", ctypes.c_uint32),
        ("historyCount", ctypes.c_uint32),
        ("InputData", ctypes.c_int32),
        ("dwKeyStates", ctypes.c_uint32),
        ("PerformanceCount", ctypes.c_uint64),
        ("ButtonChangeType", ctypes.c_int32),
    ]


class _PointerTouchInfo(ctypes.Structure):
    _fields_ = [
        ("pointerInfo", _PointerInfo),
        ("touchFlags", ctypes.c_uint32),
        ("touchMask", ctypes.c_uint32),
        ("rcContact", ctypes.c_long * 4),
        ("rcContactRaw", ctypes.c_long * 4),
        ("orientation", ctypes.c_uint32),
        ("pressure", ctypes.c_uint32),
    ]


class _PointerPenInfo(ctypes.Structure):
    _fields_ = [
        ("pointerInfo", _PointerInfo),
        ("penFlags", ctypes.c_uint32),
        ("penMask", ctypes.c_uint32),
        ("pressure", ctypes.c_uint32),
        ("rotation", ctypes.c_uint32),
        ("tiltX", ctypes.c_int32),
        ("tiltY", ctypes.c_int32),
    ]


class _PointerUnion(ctypes.Union):
    _fields_ = [("touchInfo", _PointerTouchInfo), ("penInfo", _PointerPenInfo)]


class _PointerTypeInfo(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("u", _PointerUnion)]


class PenInjector:
    """Best-effort Windows 10/11 synthetic pen (Windows Ink pressure/tilt). Falls back to mouse."""
    PT_PEN = 3
    FLAG_NONE = 0x00000000
    FLAG_INRANGE = 0x00000002
    FLAG_INCONTACT = 0x00000004
    FLAG_FIRSTBUTTON = 0x00000010
    FLAG_SECONDBUTTON = 0x00000020
    FLAG_DOWN = 0x00010000
    FLAG_UPDATE = 0x00020000
    FLAG_UP = 0x00040000
    PEN_FLAG_BARREL = 0x00000001
    PEN_FLAG_INVERTED = 0x00000002
    PEN_FLAG_ERASER = 0x00000004
    PEN_MASK_PRESSURE = 0x00000001
    PEN_MASK_TILT_X = 0x00000004
    PEN_MASK_TILT_Y = 0x00000008

    def __init__(self):
        self.handle = None
        self.in_contact = False
        self.available = False
        if not IS_WINDOWS:
            return
        try:
            create_fn = user32.CreateSyntheticPointerDevice
            create_fn.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
            create_fn.restype = ctypes.c_void_p
            inject_fn = user32.InjectSyntheticPointerInput
            inject_fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PointerTypeInfo), ctypes.c_uint32]
            inject_fn.restype = ctypes.c_bool
            self._create = create_fn
            self._inject = inject_fn
            h = self._create(self.PT_PEN, 1, 1)  # POINTER_FEEDBACK_DEFAULT
            if h:
                self.handle = h
                self.available = True
        except Exception:
            self.available = False

    def send(self, nx: float, ny: float, pressure: float, tx: int, ty: int, down: bool, btn: int = 0, in_range: bool = True) -> bool:
        if not self.available or not self.handle:
            return False
        px = int(max(0.0, min(1.0, nx)) * (_SCREEN_W - 1))
        py = int(max(0.0, min(1.0, ny)) * (_SCREEN_H - 1))

        flags = self.FLAG_INRANGE if (down or in_range) else self.FLAG_NONE
        if down:
            flags |= self.FLAG_INCONTACT | self.FLAG_FIRSTBUTTON
            flags |= self.FLAG_UPDATE if self.in_contact else self.FLAG_DOWN
            self.in_contact = True
        else:
            if self.in_contact:
                flags |= self.FLAG_UP
                self.in_contact = False
            elif in_range:
                flags |= self.FLAG_UPDATE
            else:
                return True  # nothing to update when already out of range and not in contact

        pen_flags = 0
        if btn & 2:
            pen_flags |= self.PEN_FLAG_BARREL
            flags |= self.FLAG_SECONDBUTTON
        if btn & 32:
            pen_flags |= self.PEN_FLAG_INVERTED | self.PEN_FLAG_ERASER

        info = _PointerTypeInfo()
        info.type = self.PT_PEN
        pi = info.u.penInfo
        pi.pointerInfo.pointerType = self.PT_PEN
        pi.pointerInfo.pointerId = 1
        pi.pointerInfo.pointerFlags = flags
        pi.pointerInfo.ptPixelLocation.x = px
        pi.pointerInfo.ptPixelLocation.y = py
        pi.penFlags = pen_flags
        pi.penMask = self.PEN_MASK_PRESSURE | self.PEN_MASK_TILT_X | self.PEN_MASK_TILT_Y
        pi.pressure = int(max(0.0, min(1.0, pressure)) * 1024) if down else 0
        pi.tiltX = max(-90, min(90, int(tx)))
        pi.tiltY = max(-90, min(90, int(ty)))
        ok = bool(self._inject(self.handle, ctypes.byref(info), 1))
        if not ok:
            self.in_contact = False
        return ok

    def release(self, nx: float = 0.5, ny: float = 0.5):
        if self.in_contact:
            self.send(nx, ny, 0.0, 0, 0, False, 0)


pen_injector = PenInjector()


MOUSE_FLAGS = {
    ("left", True): 0x0002,
    ("left", False): 0x0004,
    ("right", True): 0x0008,
    ("right", False): 0x0010,
    ("middle", True): 0x0020,
    ("middle", False): 0x0040,
}
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000


def mouse_button(btn: str, down: bool):
    if not IS_WINDOWS:
        mouse, _ = _pynput_controllers()
        if mouse is not None:
            try:
                from pynput.mouse import Button

                button = {
                    "left": Button.left,
                    "right": Button.right,
                    "middle": Button.middle,
                }.get(btn)
                if button is not None:
                    (mouse.press if down else mouse.release)(button)
            except Exception:
                pass
        return
    flags = MOUSE_FLAGS.get((btn, down))
    if flags is None:
        return
    extra = ctypes.c_ulong(0)
    ii_ = Input_I()
    ii_.mi = MouseInput(0, 0, 0, flags, 0, ctypes.pointer(extra))
    send_input(INPUT_MOUSE, ii_)


def mouse_wheel(amount: int, horizontal: bool = False):
    """amount is in 1/120 notch units; positive = up / right."""
    if amount == 0:
        return
    if not IS_WINDOWS:
        mouse, _ = _pynput_controllers()
        if mouse is not None:
            try:
                clicks = int(round(amount / 120.0))
                if clicks:
                    mouse.scroll(clicks if horizontal else 0, 0 if horizontal else clicks)
            except Exception:
                pass
        return
    extra = ctypes.c_ulong(0)
    ii_ = Input_I()
    ii_.mi = MouseInput(0, 0, amount & 0xFFFFFFFF, MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL, 0, ctypes.pointer(extra))
    send_input(INPUT_MOUSE, ii_)


KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_ESCAPE = 0x1B
VK_CONTROL = 0x11

# Keys that need the "extended" flag to be recognised correctly (arrows, nav cluster, Win, media)
EXTENDED_KEYS = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E,  # PgUp..Delete
    0x5B, 0x5C,                                                  # Win keys
    0xAD, 0xAE, 0xAF, 0xB0, 0xB1, 0xB2, 0xB3,                    # volume / media
}


_SPECIAL_VK = {
    0x08: "backspace", 0x09: "tab", 0x0D: "enter",
    0x10: "shift", 0xA0: "shift", 0xA1: "shift",
    0x11: "ctrl", 0xA2: "ctrl", 0xA3: "ctrl",
    0x12: "alt", 0xA4: "alt", 0xA5: "alt",
    0x13: "pause", 0x14: "caps_lock", 0x1B: "esc", 0x20: "space",
    0x21: "page_up", 0x22: "page_down", 0x23: "end", 0x24: "home",
    0x25: "left", 0x26: "up", 0x27: "right", 0x28: "down",
    0x2C: "print_screen", 0x2D: "insert", 0x2E: "delete",
    0x5B: "cmd", 0x5C: "cmd", 0x5D: "menu",
    0x90: "num_lock", 0x91: "scroll_lock",
    0xAD: "media_volume_mute", 0xAE: "media_volume_down", 0xAF: "media_volume_up",
    0xB0: "media_next", 0xB1: "media_previous", 0xB3: "media_play_pause",
}
_SPECIAL_VK.update({0x70 + i: f"f{i + 1}" for i in range(12)})

_VK_CHARS = {
    0xBA: ";", 0xBB: "=", 0xBC: ",", 0xBD: "-", 0xBE: ".", 0xBF: "/",
    0xC0: "`", 0xDB: "[", 0xDC: "\\", 0xDD: "]", 0xDE: "'", 0xE2: "\\",
    0x6A: "*", 0x6B: "+", 0x6D: "-", 0x6E: ".", 0x6F: "/",
}


def _pynput_key_for_vk(vk):
    """Translate a Windows virtual-key code to a pynput key (Linux/macOS)."""
    from pynput.keyboard import Key, KeyCode

    name = _SPECIAL_VK.get(vk)
    if name:
        key = getattr(Key, name, None)
        if key is not None:
            return key
    if 0x41 <= vk <= 0x5A:  # A-Z
        return KeyCode.from_char(chr(vk).lower())
    if 0x30 <= vk <= 0x39:  # 0-9
        return KeyCode.from_char(chr(vk))
    if vk in _VK_CHARS:
        return KeyCode.from_char(_VK_CHARS[vk])
    return None


def press_key(vk: int, down: bool):
    vk = int(vk) & 0xFF
    if not IS_WINDOWS:
        _, keyboard = _pynput_controllers()
        if keyboard is not None:
            try:
                key = _pynput_key_for_vk(vk)
                if key is not None:
                    (keyboard.press if down else keyboard.release)(key)
            except Exception:
                pass
        return
    scan = user32.MapVirtualKeyW(vk, 0)  # real scan code -> works in games that ignore VK-only input
    flags = 0
    if vk in EXTENDED_KEYS:
        flags |= KEYEVENTF_EXTENDEDKEY
    if not down:
        flags |= KEYEVENTF_KEYUP
    user32.keybd_event(vk, scan, flags, 0)


def type_text(text: str):
    """Type arbitrary unicode text (works for normal apps; games usually ignore it)."""
    if not IS_WINDOWS:
        _, keyboard = _pynput_controllers()
        if keyboard is not None:
            try:
                keyboard.type(text)
            except Exception:
                pass
        return
    for ch in text:
        if ch == "\n":
            press_key(0x0D, True)
            press_key(0x0D, False)
            continue
        data = ch.encode("utf-16-le")
        for i in range(0, len(data), 2):
            code = int.from_bytes(data[i:i + 2], "little")
            for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                extra = ctypes.c_ulong(0)
                ii_ = Input_I()
                ii_.ki = KeybdInput(0, code, flags, 0, ctypes.pointer(extra))
                send_input(INPUT_KEYBOARD, ii_)


# ------------------------------------------------------------ System clipboard
# Universal clipboard: a paired phone can push text to this PC's clipboard,
# where a local Ctrl+V pastes it. Fully separate from the controller input
# pipeline — a "clip" message never touches keys, mouse, pen or the virtual
# pads, and the one blocking call (OpenClipboard) runs in the executor so
# gamepad/mouse frames are never delayed. Windows uses the plain Win32
# clipboard API via ctypes (no new packages, no drivers); Linux/macOS fall
# back to the usual clipboard helpers when present.
CF_UNICODETEXT = 13
CF_BITMAP = 2
CF_DIB = 8
CF_DIBV5 = 17
GMEM_MOVEABLE = 0x0002
MAX_CLIPBOARD_IMAGE_BYTES = 16 * 1024 * 1024
CLIP_OPEN_RETRIES = 6
# Guard rail on the incoming message (characters). The WebSocket frame
# itself is already capped by aiohttp's 4 MB message limit.
MAX_CLIPBOARD_CHARS = 100_000

if IS_WINDOWS:
    kernel32 = ctypes.windll.kernel32
    # Explicit 64-bit-safe signatures (the default int return truncates handles).
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_int
    try:
        user32.IsClipboardFormat.argtypes = [ctypes.c_uint]
        user32.IsClipboardFormat.restype = ctypes.c_int
    except AttributeError:
        user32.IsClipboardFormat = lambda fmt: False
    user32.GetClipboardSequenceNumber.argtypes = []
    user32.GetClipboardSequenceNumber.restype = ctypes.c_uint
    kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p


def normalize_clipboard_text(text):
    """Line endings -> Windows CRLF; strip NULs (they truncate pastes)."""
    text = text.replace("\x00", "")
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")


def _win_set_clipboard(text):
    """Write UTF-16 text to the Windows clipboard. True on success."""
    # CF_UNICODETEXT wants a NUL-terminated UTF-16 string in a global block.
    data = text.encode("utf-16-le") + b"\x00\x00"
    for attempt in range(CLIP_OPEN_RETRIES):
        # Another app can hold the clipboard for a moment; retry briefly.
        if not user32.OpenClipboard(None):
            time.sleep(0.02 * (attempt + 1))
            continue
        try:
            if not user32.EmptyClipboard():
                return False
            handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not handle:
                return False
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                kernel32.GlobalFree(handle)
                return False
            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(handle)
            # On success the system owns the handle; it must not be freed.
            if user32.SetClipboardData(CF_UNICODETEXT, handle):
                return True
            kernel32.GlobalFree(handle)
            return False
        finally:
            user32.CloseClipboard()
    return False


def _unix_set_clipboard(text):
    """Best-effort clipboard write on Linux/macOS (pbcopy / xclip / xsel)."""
    for command in (["pbcopy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(command[0]) is None:
            continue
        try:
            subprocess.run(
                command, input=text.encode("utf-8"),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=3, check=True,
            )
            return True
        except Exception:
            continue
    return False


def set_clipboard_text(text):
    """Put text on the system clipboard (Unicode-safe, any platform)."""
    if not isinstance(text, str) or not text:
        return False
    text = normalize_clipboard_text(text)
    try:
        return _win_set_clipboard(text) if IS_WINDOWS else _unix_set_clipboard(text)
    except Exception as exc:
        print(f"[!] Could not write the system clipboard: {exc!r}")
        return False


def _win_get_clipboard():
    """Read UTF-16 text from the Windows clipboard. "" when unavailable."""
    for attempt in range(CLIP_OPEN_RETRIES):
        if not user32.OpenClipboard(None):
            time.sleep(0.02 * (attempt + 1))
            continue
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)[:MAX_CLIPBOARD_CHARS]
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
    return ""


def _unix_get_clipboard():
    """Best-effort clipboard read on Linux/macOS. "" when unavailable."""
    commands = (
        ["pbpaste"],
        ["xclip", "-selection", "clipboard", "-o"],
        ["xsel", "--clipboard", "--output"],
        ["wl-paste"],
    )
    for command in commands:
        if shutil.which(command[0]) is None:
            continue
        try:
            proc = subprocess.run(
                command,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=3, check=True,
            )
            return proc.stdout.decode("utf-8", "replace")[:MAX_CLIPBOARD_CHARS]
        except Exception:
            continue
    return ""


def get_clipboard_text():
    """Read the system clipboard as text. Blocking: call it off the loop."""
    try:
        text = _win_get_clipboard() if IS_WINDOWS else _unix_get_clipboard()
    except Exception:
        return ""
    return text if isinstance(text, str) else ""


def get_clipboard_sequence():
    """Windows clipboard change counter (0 when unavailable/other OS).

    Cheap enough to poll: it changes whenever clipboard ownership changes,
    which is what makes the PC->phone watcher nearly free.
    """
    if not IS_WINDOWS:
        return 0
    try:
        return int(user32.GetClipboardSequenceNumber())
    except Exception:
        return 0


def _dib_to_png(dib):
    """Clipboard DIB bytes -> PNG bytes via Pillow. None when impossible."""
    try:
        from PIL import Image
    except Exception:
        return None
    if not dib or len(dib) < 4:
        return None
    import io
    import struct as _struct

    header_size = _struct.unpack_from("<I", dib, 0)[0]
    if header_size < 40 or len(dib) < header_size:
        return None
    bmp = (
        b"BM" + _struct.pack("<IHHI", len(dib) + 14, 0, 0, 14 + header_size)
        + dib
    )
    try:
        with Image.open(io.BytesIO(bmp)) as image:
            image.load()
            out = io.BytesIO()
            image.save(out, format="PNG")
            return out.getvalue()
    except Exception:
        return None


def get_clipboard_image_png():
    """(png_bytes_or_None, code): code is ok/no_image/unavailable.

    Blocking: call it off the loop (the HTTP handler uses an executor).
    Windows reads CF_DIB/CF_DIBV5 (what screenshots and most apps put on
    the clipboard); other platforms try the usual image helpers.
    """
    if not IS_WINDOWS:
        return None, "unavailable"
    try:
        from PIL import Image  # noqa: F401  (checked early -> unavailable)
    except Exception:
        return None, "unavailable"
    for _attempt in range(CLIP_OPEN_RETRIES):
        if not user32.OpenClipboard(None):
            time.sleep(0.02 * (_attempt + 1))
            continue
        try:
            fmt = None
            for candidate in (CF_DIB, CF_DIBV5):
                try:
                    if user32.IsClipboardFormat(candidate):
                        fmt = candidate
                        break
                except Exception:
                    continue
            if fmt is None:
                return None, "no_image"
            handle = user32.GetClipboardData(fmt)
            if not handle:
                return None, "no_image"
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return None, "unavailable"
            try:
                size = int(kernel32.GlobalSize(handle))
                dib = ctypes.string_at(ptr, size) if size > 0 else b""
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()
        png = _dib_to_png(dib)
        if png:
            return png, "ok"
        return None, "unavailable"
    return None, "unavailable"


def set_clipboard_image_png(png_bytes):
    """Put a PNG image on the PC clipboard. Returns ok/bad_image/unavailable.

    Blocking: call it off the loop. The PNG is decoded with Pillow and
    stored as CF_DIB, the format every Windows app pastes images from.
    """
    if not png_bytes or len(png_bytes) > MAX_CLIPBOARD_IMAGE_BYTES:
        return "bad_image"
    try:
        from PIL import Image
    except Exception:
        return "unavailable"
    import io

    try:
        with Image.open(io.BytesIO(png_bytes)) as image:
            image.load()
            rgb = image.convert("RGB")
            bmp_out = io.BytesIO()
            rgb.save(bmp_out, format="BMP")
    except Exception:
        return "bad_image"
    if not IS_WINDOWS:
        return "unavailable"
    dib = bmp_out.getvalue()[14:]
    if not dib:
        return "unavailable"
    for attempt in range(CLIP_OPEN_RETRIES):
        if not user32.OpenClipboard(None):
            time.sleep(0.02 * (attempt + 1))
            continue
        try:
            if not user32.EmptyClipboard():
                return "unavailable"
            handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(dib))
            if not handle:
                return "unavailable"
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                kernel32.GlobalFree(handle)
                return "unavailable"
            try:
                ctypes.memmove(ptr, dib, len(dib))
            finally:
                kernel32.GlobalUnlock(handle)
            if user32.SetClipboardData(CF_DIB, handle):
                return "ok"
            kernel32.GlobalFree(handle)
            return "unavailable"
        finally:
            user32.CloseClipboard()
    return "unavailable"


# ---------------------------------------------------------- System control
# Backing for the phone's System Control Panel ("sys" messages). The panel
# is a second interface to controls that already exist: volume, mute and
# media ride the phone's existing "combo" message (the same key-injection
# path as the Desk shortcuts), so nothing here duplicates them. The only
# genuinely new capability is Windows display brightness: the internal
# panel's level via the root\wmi WmiSetBrightness method - plain ctypes
# COM, so there are no new packages, no drivers and no admin rights. Every
# entry point is blocking and does its own CoInitializeEx (executor threads
# are pooled), which is why the WebSocket loop always runs them in the
# executor, exactly like the clipboard write. Linux/macOS answer
# "unsupported" instead of pretending.


def _clamp_pct(v):
    """Slider validation: an int clamped into 0..100, or None if malformed."""
    try:
        n = int(round(float(v)))
    except (TypeError, ValueError):
        return None
    return max(0, min(100, n))


if IS_WINDOWS:
    _HR = ctypes.HRESULT
    _COINIT_APARTMENTTHREADED = 0x0
    _RPC_E_CHANGED_MODE = 0x80010106

    class _GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                    ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]

    _ole32 = ctypes.oledll.ole32          # HRESULT-checked calls raise here
    _ole32_raw = ctypes.windll.ole32      # manual HRESULT checks
    _oleaut = ctypes.windll.oleaut32
    _oleaut.SysAllocString.argtypes = [ctypes.c_wchar_p]
    _oleaut.SysAllocString.restype = ctypes.c_void_p
    _oleaut.SysFreeString.argtypes = [ctypes.c_void_p]

    def _guid(s):
        g = _GUID()
        _ole32.CLSIDFromString(str(s), ctypes.byref(g))
        return g

    class _Apartment:
        """Per-call COM init. Executor threads are pooled, so every system
        call pairs its CoInitializeEx with a CoUninitialize; a thread that
        someone else already gave a different apartment model is tolerated."""

        def __enter__(self):
            hr = _ole32_raw.CoInitializeEx(None, _COINIT_APARTMENTTHREADED) & 0xFFFFFFFF
            self.uninit = hr in (0, 1)            # S_OK / S_FALSE: balanced by us
            if not self.uninit and hr != _RPC_E_CHANGED_MODE:
                raise OSError(f"CoInitializeEx hr={hr:#x}")

        def __exit__(self, *exc):
            if self.uninit:
                try:
                    _ole32_raw.CoUninitialize()
                except Exception:
                    pass

    def _vt(p, slot, argtypes=(), *args):
        """Call vtable method `slot` on the COM interface `p`. A failing
        HRESULT raises OSError, so a broken call surfaces to the phone as a
        clean 'unsupported' ack instead of killing the process."""
        iface = p.value if isinstance(p, ctypes.c_void_p) else int(p or 0)
        if not iface:
            raise OSError("null interface pointer")
        vtbl = ctypes.cast(ctypes.c_void_p(iface), ctypes.POINTER(ctypes.c_void_p))[0]
        fn = ctypes.cast(ctypes.c_void_p(vtbl), ctypes.POINTER(ctypes.c_void_p))[slot]
        if not fn:
            raise OSError(f"null vtable slot {slot}")
        hr = ctypes.WINFUNCTYPE(_HR, ctypes.c_void_p, *argtypes)(fn)(iface, *args)
        if hr != 0:
            raise OSError(f"COM slot {slot} hr={hr & 0xFFFFFFFF:#010x}")

    def _rel(p):
        """Release() a COM pointer, best-effort (slot 2 of any interface)."""
        try:
            if p is not None and p.value:
                _vt(p, 2)
        except Exception:
            pass

    # ----- Brightness: root\wmi WmiSetBrightness (internal panels) -----
    _CLSID_WbemLocator = "{4590F811-1D3A-11D0-891F-00AA004B2E24}"
    _IID_IWbemLocator = "{DC12A687-737F-11CF-884D-00AA004B2E24}"
    _WBEM_FLAG_FWD = 0x30               # RETURN_IMMEDIATELY | FORWARD_ONLY
    _WBEM_INFINITE = -1

    class _VARIANT(ctypes.Structure):
        _fields_ = [("vt", ctypes.c_ushort), ("wReserved1", ctypes.c_ushort),
                    ("wReserved2", ctypes.c_ushort), ("wReserved3", ctypes.c_ushort),
                    ("body", ctypes.c_ubyte * 16)]

    def _bstr(s):
        b = _oleaut.SysAllocString(str(s))
        if not b:
            raise MemoryError("SysAllocString failed")
        return b

    def _wmi_services():
        """ConnectServer("root\\wmi") -> (locator, service)."""
        loc = ctypes.c_void_p()
        _ole32.CoCreateInstance(ctypes.byref(_guid(_CLSID_WbemLocator)), None, 1,
                                ctypes.byref(_guid(_IID_IWbemLocator)), ctypes.byref(loc))
        svc = ctypes.c_void_p()
        try:
            ns = _bstr("root\\wmi")
            try:
                # IWbemLocator::ConnectServer(namespace, user, pass, locale,
                #                              flags, authority, ctx, &svc)
                _vt(loc, 3, (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
                    ns, None, None, None, 0, None, None, ctypes.byref(svc))
            finally:
                _oleaut.SysFreeString(ns)
            # WMI wants an explicit proxy blanket; best-effort only.
            try:
                _ole32_raw.CoSetProxyBlanket(svc, 10, 0, None, 6, 3, None, 0)
            except Exception:
                pass
            return loc, svc
        except Exception:
            _rel(loc)
            raise

    def _wmi_first(svc, query):
        """First instance of a forward-only WQL query, or None when the
        class is absent (desktops / external monitors have no backlight)."""
        lang = _bstr("WQL")
        q = _bstr(query)
        enum = ctypes.c_void_p()
        try:
            _vt(svc, 20, (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long,
                          ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
                lang, q, _WBEM_FLAG_FWD, None, ctypes.byref(enum))
        finally:
            _oleaut.SysFreeString(lang)
            _oleaut.SysFreeString(q)
        try:
            objs = (ctypes.c_void_p * 1)()
            got = ctypes.c_ulong()
            # IEnumWbemClassObject: Reset(3), Next(4) - Next is NOT first here
            _vt(enum, 4, (ctypes.c_long, ctypes.c_ulong,
                          ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_ulong)),
                _WBEM_INFINITE, 1, objs, ctypes.byref(got))
            if got.value < 1 or not objs[0]:
                return None
            return ctypes.c_void_p(objs[0])
        finally:
            _rel(enum)

    def _wmi_get_uint(obj, prop):
        """Integer property via IWbemClassObject::Get, or None."""
        var = _VARIANT()
        vt = ctypes.c_long()
        fl = ctypes.c_long()
        try:
            # IWbemClassObject vtable (wbemcli.h): GetQualifierSet(3), Get(4),
            # Put(5), ... SpawnInstance(15), ... GetMethod(19)
            _vt(obj, 4, (ctypes.c_wchar_p, ctypes.c_long, ctypes.POINTER(_VARIANT),
                         ctypes.POINTER(ctypes.c_long), ctypes.POINTER(ctypes.c_long)),
                prop, 0, ctypes.byref(var), ctypes.byref(vt), ctypes.byref(fl))
            if var.vt == 17:   # VT_UI1 (WMI uint8 - CurrentBrightness)
                return int(ctypes.c_ubyte.from_buffer(var, 8).value)
            if var.vt == 19:   # VT_UI2
                return int(ctypes.c_ushort.from_buffer(var, 8).value)
            if var.vt == 3:    # VT_I4
                return int(ctypes.c_long.from_buffer(var, 8).value)
            if var.vt == 23:   # VT_UI4
                return int(ctypes.c_ulong.from_buffer(var, 8).value)
            return None
        finally:
            _oleaut.VariantClear(ctypes.byref(var))

    def sys_brightness_state():
        """Current internal-panel brightness 0..100, or None when this
        machine has no WMI backlight (desktops, most external monitors)."""
        try:
            with _Apartment():
                loc, svc = _wmi_services()
                try:
                    obj = _wmi_first(svc, "SELECT * FROM WmiMonitorBrightness")
                    if obj is None:
                        return None
                    try:
                        return _wmi_get_uint(obj, "CurrentBrightness")
                    finally:
                        _rel(obj)
                finally:
                    _rel(svc)
                    _rel(loc)
        except Exception:
            return None

    def sys_set_brightness(pct):
        """WmiSetBrightness on the first monitor; returns (ok, bri)."""
        try:
            with _Apartment():
                loc, svc = _wmi_services()
                try:
                    obj = _wmi_first(svc, "SELECT * FROM WmiMonitorBrightnessMethods")
                    if obj is None:
                        return False, None
                    try:
                        # GetMethod() is only legal on a CLASS object, so fetch
                        # WmiMonitorBrightnessMethods via IWbemServices::GetObject.
                        cls = ctypes.c_void_p()
                        clspath = _bstr("WmiMonitorBrightnessMethods")
                        try:
                            _vt(svc, 6, (ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p,
                                         ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p)),
                                clspath, 0, None, ctypes.byref(cls), None)
                        finally:
                            _oleaut.SysFreeString(clspath)
                        try:
                            incls = ctypes.c_void_p()
                            # IWbemClassObject::GetMethod("WmiSetBrightness", 0, &in, NULL) - slot 19
                            _vt(cls, 19, (ctypes.c_wchar_p, ctypes.c_long,
                                          ctypes.POINTER(ctypes.c_void_p),
                                          ctypes.POINTER(ctypes.c_void_p)),
                                "WmiSetBrightness", 0, ctypes.byref(incls), None)
                            try:
                                inst = ctypes.c_void_p()
                                # SpawnInstance(0) - slot 15 - an input-parameter instance
                                _vt(incls, 15, (ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)),
                                    0, ctypes.byref(inst))
                                try:
                                    var = _VARIANT()
                                    var.vt = 3   # VT_I4
                                    # WmiSetBrightness(Timeout, Brightness): both input
                                    # parameters must be present or ExecMethod rejects.
                                    ctypes.c_long.from_buffer(var, 8).value = 1
                                    try:
                                        # IWbemClassObject::Put(...) - slot 5
                                        _vt(inst, 5, (ctypes.c_wchar_p, ctypes.c_long,
                                                      ctypes.POINTER(_VARIANT), ctypes.c_long),
                                            "Timeout", 0, ctypes.byref(var), 0)
                                    finally:
                                        # VariantClear resets vt, so set it again below
                                        _oleaut.VariantClear(ctypes.byref(var))
                                    var.vt = 3   # VT_I4 again after the clear
                                    ctypes.c_long.from_buffer(var, 8).value = int(pct)
                                    try:
                                        # IWbemClassObject::Put("Brightness", 0, v, 0) - slot 5
                                        _vt(inst, 5, (ctypes.c_wchar_p, ctypes.c_long,
                                                      ctypes.POINTER(_VARIANT), ctypes.c_long),
                                            "Brightness", 0, ctypes.byref(var), 0)
                                    finally:
                                        _oleaut.VariantClear(ctypes.byref(var))
                                    pathvar = _VARIANT()
                                    try:
                                        # The instance's __PATH names the target monitor (Get - slot 4)
                                        _vt(obj, 4, (ctypes.c_wchar_p, ctypes.c_long,
                                                     ctypes.POINTER(_VARIANT),
                                                     ctypes.POINTER(ctypes.c_long),
                                                     ctypes.POINTER(ctypes.c_long)),
                                            "__PATH", 0, ctypes.byref(pathvar), None, None)
                                        if pathvar.vt != 8:   # VT_BSTR
                                            return False, None
                                        path = ctypes.c_void_p.from_buffer(pathvar, 8).value
                                        m = _bstr("WmiSetBrightness")
                                        try:
                                            # IWbemServices::ExecMethod(path, method, 0,
                                            #                            NULL, inst, NULL, NULL)
                                            _vt(svc, 24, (ctypes.c_void_p, ctypes.c_void_p,
                                                          ctypes.c_long, ctypes.c_void_p,
                                                          ctypes.c_void_p, ctypes.c_void_p,
                                                          ctypes.c_void_p),
                                                path, m, 0, None, inst.value, None, None)
                                        finally:
                                            _oleaut.SysFreeString(m)
                                    finally:
                                        _oleaut.VariantClear(ctypes.byref(pathvar))
                                finally:
                                    _rel(inst)
                                return True, max(0, min(100, int(pct)))
                            finally:
                                _rel(incls)
                        finally:
                            _rel(cls)
                    finally:
                        _rel(obj)
                finally:
                    _rel(svc)
                    _rel(loc)
        except Exception:
            return False, None

else:
    def sys_brightness_state():
        return None

    def sys_set_brightness(pct):
        return False, None


def sys_state_snapshot():
    """One-shot snapshot for the panel (always run in the executor): the
    blocking WMI brightness read plus the cached Now Playing state - a
    dict copy, never a WinRT call, so this stays instant. A None bri
    means 'this control is unavailable here'."""
    return {"bri": sys_brightness_state(), "media": MEDIA.snapshot()}


# ------------------------------------------------------- Now Playing (SMTC)
# Windows "Now Playing" for the phone's System panel: what is playing and
# from which app, read straight from the System Media Transport Controls
# (the same source the OS media overlay uses). Optional by design: it
# needs a WinRT projection package (winsdk, or the newer winrt-* modules)
# and without one the panel simply keeps its always-working media keys.
#
# Cost discipline, matching the rest of the server:
#   * one daemon thread with its own tiny event loop; every WinRT call,
#     the thumbnail decode and the JPEG encode happen there
#   * changes arrive as WinRT events (no polling); a burst of events
#     coalesces into a single refresh
#   * updates cross into the server loop only as a put_nowait on a
#     per-connection queue, so pad / touchpad / gyro frames never wait
#     on media work
#   * album art is downscaled once per track to a <=96px JPEG (~4-6 KB as
#     base64) and cached as that string; no bitmaps are retained


def _load_smtc_projection():
    """(control, streams) modules for whichever WinRT projection package
    is installed, or (None, None). Imported lazily on the SMTC thread so
    startup never pays for it and non-Windows never touches WinRT."""
    if not IS_WINDOWS:
        return None, None
    for ns in ("winsdk", "winrt"):
        try:
            control = importlib.import_module(ns + ".windows.media.control")
            streams = importlib.import_module(ns + ".windows.storage.streams")
            if hasattr(control, "GlobalSystemMediaTransportControlsSessionManager"):
                return control, streams
        except Exception:
            continue
    return None, None


def _app_display_name(aumid):
    """Best-effort friendly name from a SourceAppUserModelId such as
    'C:\\...\\chrome.exe' or 'SpotifyAB.SpotifyMusic-1a2b3c!Spotify'."""
    s = str(aumid or "")
    if "!" in s:                     # packaged apps: keep the family, drop the page
        s = s.split("!")[0]
    s = s.replace("\\", "/").rsplit("/", 1)[-1]
    if s.lower().endswith(".exe"):
        s = s[:-4]
    if "-" in s:                      # packaged apps: 'Company.App-<hash>'
        head, tail = s.split("-", 1)
        if "." in head and len(tail) >= 8:
            s = head
    s = s.strip(".") or "Media"
    return (s[:1].upper() + s[1:])[:24]


def _span_seconds(value):
    """WinRT TimeSpan -> seconds. pywinrt projects TimeSpan as a
    datetime.timedelta; older projections may hand back 100-ns ticks."""
    if value is None:
        return 0.0
    try:
        if hasattr(value, "total_seconds"):
            return float(value.total_seconds())
        return float(value) / 10_000_000.0
    except Exception:
        return 0.0


def _encode_art_jpeg(raw, max_px=96):
    """Raw image bytes -> 'data:image/jpeg;base64,...' at <=max_px, or
    None. Pillow is already a dependency of qrcode[pil]; any decode or
    memory hiccup just omits the art for that track."""
    try:
        from io import BytesIO
        from PIL import Image
        img = Image.open(BytesIO(raw))
        img.thumbnail((max_px, max_px), getattr(Image, "Resampling", Image).LANCZOS)
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        out = BytesIO()
        img.save(out, "JPEG", quality=72, optimize=True)
        data = out.getvalue()
    except Exception:
        return None
    if not (0 < len(data) <= 64 * 1024):
        return None
    return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")


class _NowPlaying:
    """Event-driven SMTC bridge. The server loop only ever sees
    non-blocking calls: snapshot() copies a cached dict, attach/detach
    shuffle a queue, request_refresh() sets a flag. Everything WinRT
    lives on one daemon thread, so media can never add latency to input."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"active": False}
        self.clients = set()          # per-connection asyncio.Queue objects
        self.loop0 = None             # the aiohttp loop (for thread-safe puts)
        self.smtc_loop = None         # the SMTC thread's loop (kicks/diagnostics)
        self._dirty = None            # asyncio.Event on the SMTC loop
        self.thread = None
        self.started = False
        self._control = self._streams = None
        self._manager = None
        self._session = None
        self._tokens = {}             # (id(obj), event name) -> (obj, name, token)
        self._playing_status = 4     # ...SessionPlaybackStatus.playing
        self._art_sig = None          # (title, artist, album) the cached art is for
        self._art_cache = None        # small base64 data URL for that track
        self._seek_req = None         # pending absolute seek (seconds), SMTC thread

    # ---- aiohttp-loop side (all non-blocking) ----
    def start(self, loop0):
        """Remember the server loop and spawn the SMTC thread once."""
        if self.started:
            return
        self.started = True
        self.loop0 = loop0
        if IS_WINDOWS:
            self.thread = threading.Thread(target=self._thread_main,
                                           name="zynk-smtc", daemon=True)
            self.thread.start()

    def attach(self, q):
        """Register a phone's queue and hand it the current state."""
        with self.lock:
            self.clients.add(q)
            state = dict(self.state)
        try:
            q.put_nowait(json.dumps({"t": "media", **state}, separators=(",", ":")))
        except Exception:
            pass

    def detach(self, q):
        with self.lock:
            self.clients.discard(q)

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def request_refresh(self):
        """Ask the SMTC thread for a fresh pass (used by the 'sys' poll)."""
        self._kick_threadsafe()

    def seek(self, pos_s):
        """Queue an absolute seek in seconds for the SMTC thread. Never
        blocks: seek() only stores the request and wakes the worker, which
        performs the WinRT call on its own event loop."""
        try:
            pos = float(pos_s)
        except (TypeError, ValueError):
            return False
        if not (0.0 <= pos <= 86400.0):       # also rejects NaN / infinity
            return False
        loop = self.smtc_loop
        if loop is None or loop.is_closed():
            return False
        with self.lock:
            self._seek_req = pos
        self._kick_threadsafe()
        return True

    def _kick_threadsafe(self):
        """Wake the SMTC worker from any thread (WinRT event callbacks, the
        server loop). Never blocks and never parks a pooled executor
        thread, so process shutdown is never held up by a waiter."""
        loop, ev = self.smtc_loop, self._dirty
        if loop is None or ev is None:
            return
        try:
            loop.call_soon_threadsafe(ev.set)
        except RuntimeError:
            pass                      # loop already closed

    # ---- SMTC thread side ----
    def _thread_main(self):
        loop = asyncio.new_event_loop()
        self.smtc_loop = loop
        try:
            asyncio.set_event_loop(loop)
            with _Apartment():
                loop.run_until_complete(self._worker())
        except Exception as exc:
            print(f"[!] Now Playing disabled: {exc!r}")
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _worker(self):
        control, streams = _load_smtc_projection()
        if control is None:
            print("[i] Now Playing: no WinRT package installed (winsdk / winrt-*) - "
                  "media buttons work, track info does not")
            return
        self._control, self._streams = control, streams
        try:
            status_cls = control.GlobalSystemMediaTransportControlsSessionPlaybackStatus
            self._playing_status = int(status_cls.playing)
        except Exception:
            pass
        self._dirty = asyncio.Event()
        self._manager = await control.GlobalSystemMediaTransportControlsSessionManager.request_async()
        self._hook(self._manager, "current_session_changed")
        print("[+] Now Playing enabled (Windows SMTC)")
        self._kick_threadsafe()             # build the first snapshot
        while True:
            await self._dirty.wait()
            self._dirty.clear()
            await asyncio.sleep(0.15)       # coalesce an event burst into one pass
            try:
                await self._refresh()
            except Exception as exc:
                print(f"[!] Now Playing refresh failed: {exc!r}")
                await asyncio.sleep(2.0)

    def _hook(self, obj, name):
        """Register a WinRT event, tolerating projection naming variants.
        Failure only disables live push; snapshot refresh still works."""
        try:
            add = getattr(obj, "add_" + name, None)
            if callable(add):
                token = add(lambda *a: self._kick_threadsafe())
                self._tokens[(id(obj), name)] = (obj, name, token)
        except Exception as exc:
            print(f"[i] SMTC event '{name}' unavailable: {exc!r}")

    def _unhook(self, obj, name):
        entry = self._tokens.pop((id(obj), name), None)
        if entry is None:
            return
        _, _, token = entry
        try:
            remove = getattr(entry[0], "remove_" + name, None)
            if callable(remove):
                remove(token)
        except Exception:
            pass

    def _current_session(self):
        mgr = self._manager
        try:
            get = getattr(mgr, "get_current_session", None)
            if callable(get):
                return get()
            return mgr.current_session
        except Exception:
            return None

    async def _bind_session(self):
        """Follow the active session and re-target its events on change."""
        s = self._current_session()
        if s is self._session:
            return
        if self._session is not None:
            self._unhook(self._session, "media_properties_changed")
            self._unhook(self._session, "playback_info_changed")
            self._unhook(self._session, "timeline_properties_changed")
        self._session = s
        with self.lock:
            self._seek_req = None        # a queued seek belonged to the old track
        if s is not None:
            self._hook(s, "media_properties_changed")
            self._hook(s, "playback_info_changed")
            self._hook(s, "timeline_properties_changed")

    async def _fetch_art(self, thumb):
        """Thumbnail -> <=96px JPEG data URL, or None. Runs on the SMTC
        thread only; the bytes never reach the server loop."""
        if thumb is None:
            return None
        try:
            stream = await thumb.open_read_async()
            try:
                size = int(getattr(stream, "size", 0) or 0)
                if not (0 < size <= 4 * 1024 * 1024):
                    return None
                reader = self._streams.DataReader(stream.get_input_stream_at(0))
                await reader.load_async(size)
                buf = bytearray(size)   # this projection fills a buffer in place
                reader.read_bytes(buf)
                raw = bytes(buf)
            finally:
                try:
                    stream.close()
                except Exception:
                    pass
        except Exception:
            return None
        return _encode_art_jpeg(raw)

    async def _refresh(self):
        state = {"active": False}
        try:
            await self._bind_session()
            s = self._session
            if s is not None:
                with self.lock:
                    seek_pos = self._seek_req
                    self._seek_req = None
                if seek_pos is not None:
                    try:
                        change = getattr(s, "try_change_playback_position_async", None)
                        if callable(change):
                            await change(int(round(seek_pos * 10_000_000)))
                    except Exception as exc:
                        print(f"[!] Now Playing seek failed: {exc!r}")
                playing = False
                try:
                    info = s.get_playback_info()
                    playing = int(getattr(info, "playback_status", 3) or 3) == self._playing_status
                except Exception:
                    pass
                state = {
                    "active": True,
                    "title": "",
                    "artist": "",
                    "app": _app_display_name(getattr(s, "source_app_user_model_id", "")),
                    "playing": bool(playing),
                }
                try:
                    props = await s.try_get_media_properties_async()
                except Exception:
                    props = None
                if props is not None:
                    title = str(getattr(props, "title", "") or "")[:80]
                    artist = str(getattr(props, "artist", "") or "")[:80]
                    album = str(getattr(props, "album_title", "") or "")[:80]
                    state["title"], state["artist"] = title, artist
                    sig = (title, artist, album)
                    if sig != self._art_sig:        # only touch art on a track change
                        self._art_sig = sig
                        self._art_cache = await self._fetch_art(getattr(props, "thumbnail", None))
                    if self._art_cache:
                        state["art"] = self._art_cache
                # Timeline for the phone's Now Playing progress bar: SMTC
                # reports position / end time as 100-ns ticks. Apps that report
                # nothing sane (live streams, end_time == 0) omit both fields
                # and the panel keeps its "0:00 / --:--" placeholder.
                try:
                    get_tl = getattr(s, "get_timeline_properties", None)
                    tl = get_tl() if callable(get_tl) else getattr(s, "timeline_properties", None)
                    pos_s = _span_seconds(getattr(tl, "position", 0) if tl is not None else 0)
                    end_s = _span_seconds(getattr(tl, "end_time", 0) if tl is not None else 0)
                    # SMTC updates timeline properties on events, not every
                    # second. Extrapolate from LastUpdatedTime while playing so
                    # a poll an hour into a track is not stuck at its old spot.
                    if playing and 0 < end_s <= 86400:
                        last = getattr(tl, "last_updated_time", None) if tl is not None else None
                        if isinstance(last, datetime):
                            if last.tzinfo is None:
                                last = last.replace(tzinfo=timezone.utc)
                            age = (datetime.now(timezone.utc) - last).total_seconds()
                            if 0 < age <= 120:
                                pos_s += age
                except Exception:
                    pos_s = end_s = 0.0
                if 0 < end_s <= 86400:            # a day: some feeds report absurd spans
                    state["pos"] = round(min(max(pos_s, 0.0), end_s), 1)
                    state["dur"] = round(end_s, 1)
        except Exception as exc:
            state = {"active": False}
            print(f"[!] Now Playing state failed: {exc!r}")
        with self.lock:
            self.state = state
        self._broadcast({"t": "media", **state})

    def _broadcast(self, payload):
        """One JSON frame to every phone's queue. Runs on the SMTC thread;
        the puts themselves happen on the server loop (thread-safe)."""
        loop0 = self.loop0
        if loop0 is None or loop0.is_closed():
            return
        data = json.dumps(payload, separators=(",", ":"))

        def _fan():
            with self.lock:
                queues = list(self.clients)
            for q in queues:
                if q.qsize() >= 2:    # slow phone: skip, next frame is a full state anyway
                    continue
                try:
                    q.put_nowait(data)
                except Exception:
                    pass

        try:
            loop0.call_soon_threadsafe(_fan)
        except RuntimeError:
            pass                      # server shutting down


MEDIA = _NowPlaying()

# The feature plane. One instance for the whole process: the registry, the
# dispatcher, the capability grants, the approvals, the audit log, the bus
# and the private executor all live here.
FEATURES = FeatureService()

# OpenCode, read-only, as a source of developer activity events. Arming it
# starts nothing: the worker is created when a connected phone holds the
# `devactivity` grant, and shut down again when the last one goes away.
OPENCODE = OpenCodeSource(FEATURES)

# Phone <-> PC file transfer store. Creating it makes no folder and starts
# no thread; the folder is created on the first upload.
TRANSFER = TransferStore(downloads_dir())

# Real phone push (Web Push/VAPID). Subscriptions are keyed by device
# fingerprint; the VAPID key lives in the per-user folder. Sending runs
# on the service's own thread; creating it starts nothing.
PUSH = PushService(
    FEATURES.has_capability,
    key_path=os.path.join(user_data_dir(), "vapid_private.pem"),
    subs_path=os.path.join(user_data_dir(), "push_subscriptions.json"),
)

# PC notification mirroring. Arming it only registers a listener: the
# optional WinRT listener thread starts when a phone holding `notify`
# connects and goes away again when the last one leaves. New items also
# feed the push queue so a subscribed phone is woken up for real.
NOTIFICATIONS = NotificationService(FEATURES, on_new_item=PUSH.enqueue)

# PC -> phone clipboard watcher. Watches the clipboard sequence number
# on its own thread and publishes changes to `transfer`-granted phones.
CLIP_SYNC = ClipboardSyncService(
    FEATURES, get_clipboard_text,
    get_image=lambda: get_clipboard_image_png()[0],
    get_sequence=get_clipboard_sequence,
)


def publish_transfer_ready(info):
    """Tell transfer-granted phones a file just landed in the shared folder.

    Called by the desktop app's "Send file to phone" button. Carries only
    the display name and size - the phone still downloads over HTTP.
    """
    try:
        FEATURES.publish(
            "pc.transfer",
            {
                "name": str((info or {}).get("name") or "")[:120],
                "size": int((info or {}).get("size") or 0),
            },
            capability=CAP_TRANSFER,
        )
    except Exception:
        pass


# ------------------------------------------------------------------- Gamepad
B = vg.XUSB_BUTTON if HAS_VGAMEPAD else None

MAX_PLAYERS = 4


class _NullPad:
    """Stand-in when no virtual-pad backend exists (macOS, or missing driver).

    Every gamepad method becomes a no-op so keyboard/mouse/pen input still
    works and phones can still connect.
    """

    def __getattr__(self, _name):
        return lambda *args, **kwargs: None


class _PadSlot:
    """One virtual Xbox controller, owned by at most one phone at a time."""

    def __init__(self, index):
        self.index = index
        self.pad = None
        self.ws = None
        self.loop = None
        self.device_id = None   # fingerprint of the connected phone, if any
        self.last_rumble = 0.0

    def ensure(self):
        """Create the virtual pad lazily, and route rumble to its phone."""
        if self.pad is not None:
            return self.pad
        if not HAS_VGAMEPAD:
            print("[!] vgamepad is not available on this platform; gamepad input disabled")
            self.pad = _NullPad()
            return self.pad
        try:
            pad = vg.VX360Gamepad()
        except Exception:
            if IS_WINDOWS:
                raise
            print("[!] Could not create a uinput gamepad (check /dev/uinput permissions); gamepad input disabled")
            self.pad = _NullPad()
            return self.pad

        def on_rumble(client, target, large_motor, small_motor, led_number, user_data, _slot=self):
            ws = _slot.ws
            loop = _slot.loop
            if not ws or ws.closed or not loop:
                return
            import time
            now = time.monotonic()
            if (large_motor or small_motor) and now - _slot.last_rumble < 0.06:
                return
            _slot.last_rumble = now
            payload = json.dumps({"t": "rumble", "l": int(large_motor), "s": int(small_motor)})
            try:
                loop.call_soon_threadsafe(
                    lambda: asyncio.ensure_future(ws.send_str(payload)) if not ws.closed else None
                )
            except Exception:
                pass

        try:
            pad.register_notification(callback_function=on_rumble)
        except Exception:
            pass
        self.pad = pad
        return pad

    def reset(self):
        if self.pad is None:
            return
        try:
            self.pad.reset()
            self.pad.update()
        except Exception:
            pass


_SLOTS = [_PadSlot(i) for i in range(MAX_PLAYERS)]

BUTTON_MAP = {} if B is None else {
    "A": B.XUSB_GAMEPAD_A,
    "B": B.XUSB_GAMEPAD_B,
    "X": B.XUSB_GAMEPAD_X,
    "Y": B.XUSB_GAMEPAD_Y,
    "LB": B.XUSB_GAMEPAD_LEFT_SHOULDER,
    "RB": B.XUSB_GAMEPAD_RIGHT_SHOULDER,
    "LS": B.XUSB_GAMEPAD_LEFT_THUMB,
    "RS": B.XUSB_GAMEPAD_RIGHT_THUMB,
    "START": B.XUSB_GAMEPAD_START,
    "BACK": B.XUSB_GAMEPAD_BACK,
    "DPAD_UP": B.XUSB_GAMEPAD_DPAD_UP,
    "DPAD_DOWN": B.XUSB_GAMEPAD_DPAD_DOWN,
    "DPAD_LEFT": B.XUSB_GAMEPAD_DPAD_LEFT,
    "DPAD_RIGHT": B.XUSB_GAMEPAD_DPAD_RIGHT,
}

# Kept for reference / custom keybinds (the client now sends raw virtual-key codes)
PAIRING_PIN = None

KEY_MAP = {
    "ESC": 0x1B, "SPACE": 0x20, "SHIFT": 0x10, "CTRL": 0x11, "ALT": 0x12, "TAB": 0x09, "ENTER": 0x0D,
    "W": 0x57, "A": 0x41, "S": 0x53, "D": 0x44, "E": 0x45, "Q": 0x51, "R": 0x52, "F": 0x46, "G": 0x47,
    "1": 0x31, "2": 0x32, "3": 0x33, "4": 0x34, "5": 0x35,
}


def set_pad_button(pad, code, down):
    """Press or release one virtual Xbox button, including the two triggers."""
    if code == "RT":
        pad.right_trigger(value=255 if down else 0)
    elif code == "LT":
        pad.left_trigger(value=255 if down else 0)
    elif code in BUTTON_MAP:
        if down:
            pad.press_button(button=BUTTON_MAP[code])
        else:
            pad.release_button(button=BUTTON_MAP[code])
    else:
        return
    pad.update()


async def execute_macro(steps, pad, allow_pointer=True):
    """Run a validated macro step list. Never leaves a key or button held down.

    Co-op phones get pad steps only, so a macro can never move the shared
    cursor or type into the focused window behind another player's back.
    """
    pressed_keys = []
    pressed_mouse = set()
    pressed_pad = set()

    def release_pressed():
        nonlocal pressed_keys
        for vk in reversed(pressed_keys):
            try:
                press_key(vk, False)
            except Exception:
                pass
        pressed_keys = []
        for btn in list(pressed_mouse):
            try:
                mouse_button(btn, False)
            except Exception:
                pass
        pressed_mouse.clear()
        for code in list(pressed_pad):
            try:
                set_pad_button(pad, code, False)
            except Exception:
                pass
        pressed_pad.clear()

    try:
        for step in steps[:60]:
            if not isinstance(step, dict):
                continue
            kind = step.get("t")
            if not allow_pointer and kind in ("keys", "mouse", "wheel", "txt"):
                continue

            if kind == "wait":
                try:
                    ms = float(step.get("ms", 50))
                except (TypeError, ValueError):
                    ms = 50.0
                await asyncio.sleep(max(0.0, min(5.0, ms / 1000.0)))

            elif kind == "keys":
                vks = []
                for value in step.get("vks", [])[:6]:
                    try:
                        vk = int(value)
                    except (TypeError, ValueError):
                        continue
                    if 0 <= vk <= 255:
                        vks.append(vk)
                if not vks:
                    continue
                try:
                    for vk in vks:
                        press_key(vk, True)
                        pressed_keys.append(vk)
                    await asyncio.sleep(0.03)
                finally:
                    for vk in reversed(pressed_keys):
                        press_key(vk, False)
                    pressed_keys = []

            elif kind == "mouse":
                btn = step.get("b")
                if btn not in ("left", "right", "middle"):
                    continue
                try:
                    mouse_button(btn, True)
                    pressed_mouse.add(btn)
                    await asyncio.sleep(0.03)
                finally:
                    mouse_button(btn, False)
                    pressed_mouse.discard(btn)

            elif kind == "wheel":
                try:
                    direction = 1 if int(step.get("dir", 1)) >= 0 else -1
                except (TypeError, ValueError):
                    direction = 1
                mouse_wheel(direction * 120)

            elif kind == "pad":
                code = str(step.get("b", "")).upper()
                if code not in ("RT", "LT") and code not in BUTTON_MAP:
                    continue
                try:
                    set_pad_button(pad, code, True)
                    pressed_pad.add(code)
                    await asyncio.sleep(0.06)
                finally:
                    set_pad_button(pad, code, False)
                    pressed_pad.discard(code)

            elif kind == "txt":
                text = str(step.get("s", ""))[:500]
                if text:
                    type_text(text)

    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[!] macro failed: {exc!r}")
    finally:
        release_pressed()


def _stick(v):
    return int(max(-1.0, min(1.0, float(v))) * 32767)


# ------------------------------------------------------- Pairing security
# The six-digit PIN is the only thing that authorises a new phone, so it is
# bounded in time, rate limited, and never handed to a client that is not on
# this PC (docs/M0_FEASIBILITY_AUDIT.md S1/S2/S3, fixed in M2.5A).
PIN_TTL = 300.0               # a displayed PIN pairs for five minutes
PIN_MAX_FAILURES = 20         # per client address, per window
PIN_FAIL_WINDOW = 60.0
PIN_LOCKOUT = 300.0
PIN_MAX_FAILURES_ALL = 100    # global backstop for a rotating-address flood
MAX_TRACKED_CLIENTS = 256     # bounded state; the oldest address is evicted
ALLOWED_HOST_CACHE = 30.0     # seconds a local-name/address snapshot is reused

# One patch point for the expiry/lockout clock. Nothing in this section sleeps
# and none of it is reachable from the real-time input path: it runs once per
# connection at authentication time.
_CLOCK = time.monotonic
_PIN_LOCK = threading.Lock()
_PIN_ISSUED_AT = 0.0
_QR_PIN = None                # PIN value baked into DATA_DIR/qr.png
_LOCAL_NAMES = {"at": 0.0, "names": frozenset()}
_LOCAL_ADDRS = {"at": 0.0, "addrs": frozenset()}


def pairing_pin():
    """Return the live PIN, rotating it first if its lifetime has elapsed."""
    global PAIRING_PIN, _PIN_ISSUED_AT
    with _PIN_LOCK:
        now = _CLOCK()
        if PAIRING_PIN is None or now - _PIN_ISSUED_AT > PIN_TTL:
            PAIRING_PIN = new_pin()
            _PIN_ISSUED_AT = now
        return PAIRING_PIN


def pin_is_valid(candidate):
    """Constant-time compare against the live PIN (rotating it if expired)."""
    if not candidate:
        return False
    return secrets.compare_digest(str(candidate), str(pairing_pin()))


def _qr_stale():
    """True when qr.png was not built from the PIN that is live right now."""
    live = pairing_pin()          # rotates first if the PIN has expired
    with _PIN_LOCK:
        return _QR_PIN != live


class PinThrottle:
    """Bounded per-address and global budget for wrong-PIN attempts.

    Only PIN failures count. A device token is 256 bits, so counting token
    failures would add no security and would let a revoked phone lock out the
    address it tries to reconnect from.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._fails = collections.OrderedDict()   # ip -> [monotonic, ...]
        self._locked = {}                         # ip -> locked until
        self._global = collections.deque()
        self._global_until = 0.0

    def reset(self):
        with self._lock:
            self._fails.clear()
            self._locked.clear()
            self._global.clear()
            self._global_until = 0.0

    def blocked(self, ip):
        with self._lock:
            now = _CLOCK()
            if now < self._global_until:
                return True
            until = self._locked.get(ip)
            if until is None:
                return False
            if now < until:
                return True
            self._locked.pop(ip, None)
            self._fails.pop(ip, None)
            return False

    def failed(self, ip):
        """Record one wrong PIN; True when this attempt tripped a lockout."""
        with self._lock:
            now = _CLOCK()
            fails = [t for t in self._fails.get(ip, ()) if now - t <= PIN_FAIL_WINDOW]
            fails.append(now)
            self._global = collections.deque(
                t for t in self._global if now - t <= PIN_FAIL_WINDOW
            )
            self._global.append(now)
            self._fails[ip] = fails
            self._fails.move_to_end(ip)
            while len(self._fails) > MAX_TRACKED_CLIENTS:
                stale, _seq = self._fails.popitem(last=False)
                self._locked.pop(stale, None)
            locked = False
            if len(fails) >= PIN_MAX_FAILURES:
                self._locked[ip] = now + PIN_LOCKOUT
                self._fails[ip] = []
                locked = True
            if len(self._global) >= PIN_MAX_FAILURES_ALL:
                self._global_until = now + PIN_LOCKOUT
                self._global.clear()
                locked = True
            return locked

    def succeeded(self, ip):
        with self._lock:
            self._fails.pop(ip, None)
            self._locked.pop(ip, None)


PIN_THROTTLE = PinThrottle()


def pin_attempt_blocked(ip):
    return PIN_THROTTLE.blocked(ip)


def pin_attempt_failed(ip):
    return PIN_THROTTLE.failed(ip)


def pin_attempt_ok(ip):
    PIN_THROTTLE.succeeded(ip)


def _client_ip(request):
    """Rate-limit key: the peer address, never a client-supplied header."""
    return str(getattr(request, "remote", "") or "unknown")


async def _reject_pin(ws, blocked):
    """Close a fresh-pairing attempt that must not be honoured."""
    try:
        # Same frame and close code as a wrong PIN: a lockout must not become
        # an oracle ("this PIN exists") nor a new state for the phone to learn.
        await _send_auth(ws, False, "pin")
        await ws.close(code=4003, message=b"Invalid pairing PIN")
    except Exception:
        pass
    print("[!] Pairing rejected: too many attempts" if blocked
          else "[!] Pairing rejected: wrong PIN")


def _request_hostname(request):
    """Lowercased Host header without its port, or "" when it is unusable."""
    raw = (request.headers.get("Host") or "").strip().lower()
    if raw.startswith("["):                    # [::1]:8000
        end = raw.find("]")
        return raw[1:end] if end > 0 else ""
    if raw.count(":") == 1:
        raw = raw.split(":", 1)[0]
    return raw


def _normalise_host(name):
    """Lowercase a hostname and drop the root label's trailing dot."""
    value = str(name or "").strip().lower()
    while value.endswith("."):
        value = value[:-1]
    return value


def _valid_allowed_host(name):
    """True for a syntactically valid DNS hostname the owner may approve.

    Wildcards are refused on purpose: a pattern would turn one approved name
    into a family of names, which is the DNS-rebinding hole this allowlist
    exists to close.
    """
    value = _normalise_host(name)
    if not value or len(value) > 253:
        return False
    if value.startswith("[") or value.endswith("]"):
        return False
    for label in value.split("."):
        if not label or len(label) > 63:
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
        for char in label:
            if not (char.isascii() and (char.isalnum() or char == "-")):
                return False
    return True


# --- owner-approved extra hostnames -------------------------------------
# The phone's "remote" mode and the Tailscale MagicDNS name are real ways to
# reach this PC, but the PC cannot guess them: a hostname only proves
# something when the owner says so. Approved names live next to the device id
# in %LOCALAPPDATA%/Zynk/allowed_hosts.json and hold exact names only - no
# wildcards, no zone suffixes.

def allowed_hosts_path():
    """%LOCALAPPDATA%/Zynk/allowed_hosts.json - owner-approved hostnames."""
    return os.path.join(user_data_dir(), "allowed_hosts.json")


def load_allowed_hosts():
    """The hostnames the owner approved (exact names, no wildcards)."""
    try:
        with open(allowed_hosts_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return frozenset()
    except Exception:
        return frozenset()
    raw = data.get("hosts") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return frozenset()
    names = set()
    for item in raw:
        value = _normalise_host(item)
        if _valid_allowed_host(value):
            names.add(value)
    return frozenset(names)


def _save_allowed_hosts(names):
    """Persist the approved hostnames (exact names, sorted)."""
    os.makedirs(user_data_dir(), exist_ok=True)
    payload = {"hosts": sorted(names)}
    _atomic_write(allowed_hosts_path(), json.dumps(payload, indent=2).encode("utf-8"))


def add_allowed_host(name):
    """Approve one extra hostname. Returns the stored name; raises on junk."""
    value = _normalise_host(name)
    if not _valid_allowed_host(value):
        raise ValueError(f"not a valid hostname: {name!r}")
    hosts = set(load_allowed_hosts())
    hosts.add(value)
    _save_allowed_hosts(hosts)
    _LOCAL_NAMES.update(at=0.0, names=frozenset())   # take effect at once
    return value


def remove_allowed_host(name):
    """Withdraw an approved hostname. True when one was removed."""
    value = _normalise_host(name)
    hosts = set(load_allowed_hosts())
    if value not in hosts:
        return False
    hosts.discard(value)
    _save_allowed_hosts(hosts)
    _LOCAL_NAMES.update(at=0.0, names=frozenset())
    return True


def allowed_hostnames():
    """Names that legitimately address this PC, cached for a few seconds.

    Exact names only: this PC's own names, its permanent hostname, the
    owner-approved extra names and the MagicDNS name the local Tailscale
    client reports. There is no wildcard rule, so a sibling label under our
    own zone cannot borrow this PC's identity.
    """
    now = time.monotonic()
    names = _LOCAL_NAMES["names"]
    if names and now - _LOCAL_NAMES["at"] < ALLOWED_HOST_CACHE:
        return names
    found = {"localhost"}
    try:
        local = get_local_hostname()
        found.add(local)
        if local.endswith(".local"):
            found.add(local[:-6])              # bare machine name
    except Exception:
        pass
    try:
        host = (socket.gethostname() or "").strip().lower()
        if host:
            found.add(host)
        found.add(device_host())
    except Exception:
        pass
    found |= load_allowed_hosts()
    magic = get_tailscale_dns_name()
    if magic:
        found.add(magic)
    names = frozenset(found)
    _LOCAL_NAMES.update(at=now, names=names)
    return names


def host_allowed(hostname):
    """True for a Host we serve: one of this PC's exact names, or a
    non-public IP literal.

    An unknown DNS name is refused: that is what a DNS-rebinding attack looks
    like (attacker.example resolves to 127.0.0.1, so the browser sends
    Host: attacker.example). Wildcards are never accepted, so neither a
    sibling label under our own zone nor any other look-alike can borrow this
    PC's identity; the owner approves extra names explicitly instead. A
    globally routable IP literal cannot be this machine, so it is refused too;
    LAN, loopback, CGNAT/Tailscale and IPv6 unique-local literals stay allowed.
    """
    name = _normalise_host(hostname)
    if name.startswith("[") and name.endswith("]"):
        name = name[1:-1]
    if not name:
        return False
    if name in allowed_hostnames():
        return True
    try:
        addr = ipaddress.ip_address(name)
    except ValueError:
        return False
    return not addr.is_global


def origin_allowed(request):
    """Refuse a WebSocket upgrade started by another site's page.

    Checked once per connection, never per frame. A missing Origin is allowed
    because native clients and the perf probe send none; "null" (sandboxed or
    file:// pages) is refused.
    """
    site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if site and site not in ("same-origin", "same-site", "none"):
        return False
    origin = (request.headers.get("Origin") or "").strip()
    if not origin:
        return True
    if origin.lower() == "null":
        return False
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    return host_allowed((parts.hostname or "").lower())


@web.middleware
async def host_guard(request, handler):
    """Host-header allowlist for every route (DNS-rebinding defence).

    The check runs in the default executor: refreshing the allowlist reads a
    small file, and the event loop must never wait for it. The handler that
    follows then reads the warm cache, so the WebSocket auth path stays a
    plain string compare.
    """
    host = _request_hostname(request)
    allowed = await asyncio.get_running_loop().run_in_executor(None, host_allowed, host)
    if not allowed:
        print(f"[!] Blocked request with a foreign Host header: {host or '(none)'!r}")
        return web.Response(status=403, text="Forbidden")
    return await handler(request)


def _local_addresses():
    """Addresses this machine owns (blocking: call it from an executor)."""
    now = time.monotonic()
    addrs = _LOCAL_ADDRS["addrs"]
    if addrs and now - _LOCAL_ADDRS["at"] < ALLOWED_HOST_CACHE:
        return addrs
    found = {"127.0.0.1", "::1"}
    try:
        for entry in socket.getaddrinfo(socket.gethostname(), None):
            found.add(str(entry[4][0]))
    except Exception:
        pass
    for lookup in (get_local_ip, get_tailscale_ip):
        try:
            ip = lookup()
        except Exception:
            ip = None
        if ip:
            found.add(str(ip))
    addrs = frozenset(found)
    _LOCAL_ADDRS.update(at=now, addrs=addrs)
    return addrs


async def is_local_client(request):
    """True only for a client on this PC — the only one allowed to see /qr.

    The PIN page and the PIN-bearing QR image are for the screen the owner is
    looking at, not for anyone who can reach the port.
    """
    peer = str(getattr(request, "remote", "") or "")
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    addrs = await asyncio.get_running_loop().run_in_executor(None, _local_addresses)
    return peer in addrs


# ------------------------------------------------------------------- Web app
NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}


async def index_handler(request):
    return web.FileResponse(os.path.join(RESOURCE_DIR, "index.html"), headers=NO_CACHE)


async def manifest_handler(request):
    return web.FileResponse(os.path.join(RESOURCE_DIR, "manifest.json"), headers={**NO_CACHE, "Content-Type": "application/manifest+json"})


async def qr_handler(request):
    if not await is_local_client(request):
        print(f"[!] Blocked {request.path} for a client that is not on this PC")
        return web.Response(status=403, text="Forbidden")
    path = os.path.join(DATA_DIR, "qr.png")
    if _qr_stale() or not os.path.exists(path):
        # Rotated PIN or first request: rebuild off the event loop.
        try:
            pin = pairing_pin()
            await asyncio.get_running_loop().run_in_executor(None, build_pairing, pin)
        except Exception as exc:
            print(f"[!] Could not build the pairing QR: {exc!r}")
    if not os.path.exists(path):
        return web.Response(status=404, text="No QR available")
    return web.FileResponse(path, headers=NO_CACHE)


async def jsqr_handler(request):
    return web.FileResponse(os.path.join(RESOURCE_DIR, "jsqr.min.js"))


async def sw_handler(request):
    # Served with no-store so the browser re-checks it and picks up updates.
    return web.FileResponse(os.path.join(RESOURCE_DIR, "sw.js"), headers=NO_CACHE)


async def qr_page_handler(request):
    if not await is_local_client(request):
        print("[!] Blocked /qr for a client that is not on this PC")
        return web.Response(status=403, text="Forbidden")
    pin = pairing_pin()
    url, fallback_url = lan_urls()
    fallback_html = f"<div class='fallback'>Fallback: {fallback_url}</div>" if fallback_url else ""
    html = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Zynk — Pair</title>"
        "<link rel='icon' type='image/png' href='/icons/icon-192.png'>"
        "<style>"
        "*{box-sizing:border-box}"
        "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;"
        "background:radial-gradient(60% 50% at 50% 0%,rgba(52,211,153,.14),transparent 70%),#07090d;"
        "color:#f3f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;text-align:center}"
        ".card{display:flex;flex-direction:column;align-items:center;gap:14px;padding:28px 32px;border-radius:28px;"
        "background:rgba(18,22,31,.82);border:1px solid rgba(255,255,255,.1);box-shadow:0 24px 60px rgba(0,0,0,.55)}"
        ".brand{display:flex;align-items:center;gap:10px;font-size:20px;font-weight:800}"
        ".brand img{width:34px;height:34px;border-radius:10px}"
        ".qr{width:236px;height:236px;border-radius:18px;background:#fff;padding:10px}"
        ".pin{font-size:34px;font-weight:850;letter-spacing:7px;color:#34d399;font-variant-numeric:tabular-nums}"
        ".url{color:#f3f5f9;font-size:13px}"
        ".fallback{color:#8a93a6;font-size:12px}"
        "</style></head>"
        "<body><div class='card'>"
        "<div class='brand'><img src='/icons/icon-192.png' alt='Zynk'><span>Zynk</span></div>"
        "<img class='qr' src='/qr.png' alt='QR'>"
        f"<div class='pin'>{pin}</div>"
        f"<div class='url'>{url}</div>"
        f"{fallback_html}"
        "</div></body></html>"
    )
    return web.Response(text=html, content_type="text/html", headers=NO_CACHE)


_STATUS_CB = None


def new_pin():
    return f"{secrets.randbelow(1000000):06d}"


def set_pairing_pin(pin):
    """Install a caller-chosen PIN and restart its lifetime."""
    global PAIRING_PIN, _PIN_ISSUED_AT
    with _PIN_LOCK:
        PAIRING_PIN = pin
        _PIN_ISSUED_AT = _CLOCK()


def phone_count():
    """How many phones currently own a virtual pad slot."""
    return sum(1 for slot in _SLOTS if slot.ws is not None)


def connected_device_ids():
    """The fingerprints of phones currently connected to a pad slot."""
    ids = []
    for slot in _SLOTS:
        if slot.ws is not None and slot.device_id:
            ids.append(slot.device_id)
    return ids


def is_phone_connected():
    return phone_count() > 0


def set_status_callback(cb):
    """Called with the phone count when a phone connects or disconnects."""
    global _STATUS_CB
    _STATUS_CB = cb


def _notify_status():
    cb = _STATUS_CB
    if not cb:
        return
    try:
        cb(phone_count())
    except Exception:
        pass


def _acquire_slot(ws, loop):
    """Give this connection the first free virtual pad, or None if all 4 are used.

    Raises if the virtual pad cannot be created (e.g. ViGEmBus missing); the
    slot is left free in that case so it can never leak.
    """
    for slot in _SLOTS:
        if slot.ws is None:
            slot.ensure()          # may raise -> slot stays free
            slot.ws = ws
            slot.loop = loop
            return slot
    return None


def _release_slot(slot):
    slot.ws = None
    slot.loop = None
    slot.device_id = None
    slot.reset()


# If a phone sends nothing at all (not even its 1 s keep-alive ping) for this
# long, the link is dead: release every held input so nothing can stay stuck.
WATCHDOG_TIMEOUT = 5.0
# Seconds the server waits for the first {"t":"auth"} message before hanging
# up on an unauthenticated socket.
WS_AUTH_TIMEOUT = 12.0


async def _send_auth(ws, ok, reason=None, tok=None):
    try:
        payload = {"t": "auth", "ok": bool(ok)}
        if reason:
            payload["reason"] = reason
        if tok:
            payload["tok"] = tok
        await ws.send_str(json.dumps(payload))
    except Exception:
        pass


# ---------------------------------------------------------------------------
# M1 performance instrumentation (opt-in, test only)
#
# The benchmark harness in tools/perf needs the time spent inside one input
# message (receive -> inject) to compare future features against the current
# engine. Two perf_counter() calls per message, a deque append and one branch.
#
# Everything is behind ZYNK_PERF=1. With the variable unset the only cost on
# the hot path is the single `if PERF_ENABLED:` branch per message, and the
# flag is read once at import so the disabled path is deterministic. Nothing
# is written to disk, no handler is added and no frame is modified; the
# samples are read in-process by tools/perf/serve.py. Overhead is measured
# A/B in docs/M1_PERFORMANCE_BASELINE.md rather than assumed.
# ---------------------------------------------------------------------------
PERF_ENABLED = os.environ.get("ZYNK_PERF") == "1"
# Bounded so a long session cannot grow without limit. 100k frames is roughly
# 3.5 minutes at 4 phones x 120 Hz, far more than one measurement window.
PERF_SAMPLES = collections.deque(maxlen=100_000)


async def ws_handler(request):
    # Origin/Sec-Fetch-Site first: a page from another site must not be able
    # to open this socket at all. One check per connection, never per frame.
    if not origin_allowed(request):
        print("[!] WebSocket rejected: foreign Origin")
        return web.Response(status=403, text="Origin not allowed")
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    try:
        sock = request.transport.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass

    # --- Authentication --------------------------------------------------
    # A phone proves itself with the current pairing PIN (fresh pair: QR
    # scan, ?pin= link, manual entry) or with the long-lived device token a
    # previous PIN pairing handed it (permanent home-screen reconnect).
    # Two transports exist so shells cached by the service worker keep
    # working while they update:
    #   * legacy: pin/token in the query string
    #   * new: the first socket message {"t":"auth","pin"|"token"}, which
    #     lets the phone tell an explicit rejection (close 4003 = bad PIN,
    #     4001 = unknown token) apart from "PC unreachable", so its saved
    #     token survives while the PC is simply offline.
    fresh_pair = False
    used_token = False
    reuse_token = None
    # The bearer token this connection proved itself with. It is never
    # written to the capability store or the audit log: the feature plane
    # uses only its fingerprint (see FEATURES.device_id).
    device_token = None
    client_ip = _client_ip(request)
    blocked = pin_attempt_blocked(client_ip)
    query_pin = str(request.rel_url.query.get("pin") or "")
    query_token = str(request.rel_url.query.get("token") or "")
    if query_pin and not blocked and pin_is_valid(query_pin):
        pin_attempt_ok(client_ip)
        # Re-pairing the same phone with a valid PIN while it still holds
        # its trusted token must not mint a new identity: the device ID
        # (the token fingerprint) and its grants stay stable across
        # reconnects.
        if query_token and check_device_token(query_token):
            reuse_token = query_token
        else:
            fresh_pair = True
    elif query_pin:
        # Locked out or wrong PIN: one close code for both, so an attacker
        # cannot tell "that PIN is right but throttled" from "wrong PIN".
        if not blocked:
            pin_attempt_failed(client_ip)
        await _reject_pin(ws, blocked)
        return ws
    elif query_token and check_device_token(query_token):
        used_token = True
        device_token = query_token
    else:
        pin = token = None
        try:
            msg = await ws.receive(timeout=WS_AUTH_TIMEOUT)
        except Exception:
            msg = None
        if msg is not None and msg.type == web.WSMsgType.TEXT:
            try:
                data = json.loads(msg.data)
            except Exception:
                data = None
            if isinstance(data, dict) and data.get("t") == "auth":
                pin = str(data.get("pin") or "")
                token = str(data.get("token") or "")
        if pin and not blocked and pin_is_valid(pin):
            pin_attempt_ok(client_ip)
            if token and check_device_token(token):
                reuse_token = token
            else:
                fresh_pair = True
        elif token and check_device_token(token):
            # A paired phone reconnects with its token even while this address
            # is locked out for PIN guessing.
            used_token = True
            device_token = token
        elif pin:
            if not blocked:
                pin_attempt_failed(client_ip)
            await _reject_pin(ws, blocked)
            return ws
        else:
            try:
                await _send_auth(ws, False, "token")
                await ws.close(code=4001, message=b"Unknown device token")
                print("[!] Reconnect rejected: unknown device token")
            except Exception:
                pass
            return ws
    if fresh_pair:
        # This phone just proved it holds the current PIN: hand it a
        # long-lived device token so it can reconnect from its home screen
        # with zero rescanning, until revoked on the PC.
        device_token = issue_device_token()
        try:
            await _send_auth(ws, True, tok=device_token)
            print("[+] Phone trusted with a permanent device token")
        except Exception:
            pass
    elif reuse_token:
        # Same phone re-paired with the PIN: keep its old token, and echo it
        # back so the client clears the PIN and reconnects with the token.
        device_token = reuse_token
        try:
            await _send_auth(ws, True, tok=device_token)
        except Exception:
            pass
    elif used_token:
        # Ack a returning trusted phone so it knows its token still works.
        await _send_auth(ws, True)

    # The feature plane identifies this phone by the fingerprint of its
    # token, never by the token itself. (The fingerprint ignores
    # surrounding whitespace, so it matches the one check_device_token
    # would have used.)
    feature_device = FEATURES.device_id(device_token) if device_token else None

    try:
        slot = _acquire_slot(ws, asyncio.get_running_loop())
    except Exception as exc:
        print(f"[!] Could not create the virtual gamepad: {exc!r}")
        await ws.close()
        return ws
    if slot is None:
        try:
            await ws.send_str(json.dumps({"t": "hello", "full": True}))
        except Exception:
            pass
        await ws.close()
        print("[!] Connection rejected: all 4 player slots are in use")
        return ws

    slot.device_id = feature_device
    pad = slot.pad
    rem_x = rem_y = 0.0
    rem_wy = rem_wx = 0.0
    paused = False
    coop = False
    held_keys = set()
    held_mouse = set()
    last_pen_x = 0.5
    last_pen_y = 0.5
    macro_task = None
    wd_task = None
    media_q = None        # Now Playing push queue (created after pairing)
    media_pump = None     # task that drains it, so the input loop never sends here
    feat_q = None         # feature push queue (created after pairing)
    feat_pump = None      # task that drains it, same reason as media_pump
    feat_conn = None      # feature-plane connection id (binds approvals)
    last_activity = time.monotonic()

    # NOTE: every helper below must be defined BEFORE it is used (the old code
    # started the watchdog task before `_watchdog_wd` existed -> UnboundLocalError,
    # which killed every connection and leaked the pad slot).
    def release_everything():
        for vk in list(held_keys):
            try:
                press_key(vk, False)
            except Exception:
                pass
        for b in list(held_mouse):
            try:
                mouse_button(b, False)
            except Exception:
                pass
        held_keys.clear()
        held_mouse.clear()
        try:
            pen_injector.release(last_pen_x, last_pen_y)
        except Exception:
            pass
        slot.reset()

    async def cancel_macro():
        nonlocal macro_task
        task = macro_task
        macro_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _watchdog_wd():
        """Dead-link detector: no frame (incl. keep-alive ping) for WATCHDOG_TIMEOUT s."""
        while True:
            await asyncio.sleep(1.0)
            if time.monotonic() - last_activity > WATCHDOG_TIMEOUT:
                print(f"[!] Watchdog: no data for {WATCHDOG_TIMEOUT:.0f}s, releasing held inputs")
                release_everything()
                await ws.close()
                return

    try:
        _notify_status()
        sw, sh = refresh_screen_size()
        await ws.send_str(json.dumps({
            "t": "hello",
            "ar": round(sw / max(1, sh), 4),
            "slot": slot.index,
            "slots": MAX_PLAYERS,
        }))
        print(f"[+] Phone connected (player {slot.index + 1}).")
        wd_task = asyncio.create_task(_watchdog_wd())
        # Now Playing: SMTC pushes land in this queue and go out through a
        # dedicated task, so media never blocks or interleaves with the
        # request/response traffic the input loop itself writes.
        media_q = asyncio.Queue(maxsize=4)
        MEDIA.attach(media_q)

        async def _media_pump():
            while True:
                await ws.send_str(await media_q.get())

        media_pump = asyncio.create_task(_media_pump())
        # The feature plane gets its own queue and its own pump, exactly
        # like the media bridge: feature frames never interleave with the
        # request/response traffic the input loop writes, and a phone that
        # stops reading cannot slow the input loop down. The queue is a
        # little deeper than the media one because it also carries the
        # direct answers to feature requests, which a phone is waiting on.
        feat_q = asyncio.Queue(maxsize=32)
        # The connection carries the fingerprint of the phone's token, so
        # a capability-filtered publish can tell which device may see a
        # given frame. A phone that has no token yet has no device, and
        # a connection without a device is never given gated content.
        feat_conn = FEATURES.attach(feat_q, device_id=feature_device)

        async def _feature_pump():
            while True:
                await ws.send_str(await feat_q.get())

        feat_pump = asyncio.create_task(_feature_pump())
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            if PERF_ENABLED:
                _perf_t0 = time.perf_counter()
            try:
                data = json.loads(msg.data)
                last_activity = time.monotonic()  # Reset watchdog timer
                t = data.get("t")

                if t == "ping":  # latency probe
                    await ws.send_str(json.dumps({"t": "pong", "ts": data.get("ts", 0)}))
                    continue

                if t == "cfg":  # this phone is a co-op controller: pad input only
                    coop = bool(data.get("coop", False))
                    if coop:
                        rem_x = rem_y = rem_wx = rem_wy = 0.0
                        await cancel_macro()
                        release_everything()
                        if media_q is not None:
                            MEDIA.detach(media_q)   # a co-op phone is a pad only
                    elif media_q is not None:
                        MEDIA.attach(media_q)
                    print("[+] Co-op pad" if coop else "[+] Co-op pad off")
                    continue

                if t == "p":
                    paused = bool(data.get("p", False))
                    if paused:
                        rem_x = rem_y = rem_wx = rem_wy = 0.0
                        await cancel_macro()
                        release_everything()
                        print("[!] Input paused")
                    else:
                        print("[!] Input resumed")
                    continue

                if t == "r":
                    rem_x = rem_y = rem_wx = rem_wy = 0.0
                    paused = False
                    await cancel_macro()
                    release_everything()
                    print("[!] Reset")
                    continue

                if t in ("sys", "sysbright"):
                    # System Control Panel - the only new system capability is
                    # brightness; volume, mute and media ride the existing
                    # "combo" handler, so they never appear here. Brightness
                    # is a system setting rather than controller input, so it
                    # deliberately stays alive while input is paused; a co-op
                    # phone is a pad only and is refused. The blocking WMI
                    # work runs in the executor (like the clipboard write) so
                    # pad and touchpad frames are never delayed, and every
                    # value is clamped and validated server-side.
                    if coop:
                        k = {"sys": "state", "sysbright": "bright"}[t]
                        await ws.send_str(json.dumps({"t": "sysack", "k": k, "ok": False, "e": "coop"}))
                        continue
                    if t == "sys":  # state snapshot request
                        snap = {}
                        try:
                            snap = await asyncio.get_running_loop().run_in_executor(None, sys_state_snapshot)
                        except Exception as exc:
                            print(f"[!] sys snapshot failed: {exc!r}")
                        await ws.send_str(json.dumps({"t": "sysstate", **snap}))
                        MEDIA.request_refresh()   # follow with a fresh 'media' push
                    else:  # sysbright
                        pct = _clamp_pct(data.get("v"))
                        if pct is None:
                            await ws.send_str(json.dumps({"t": "sysack", "k": "bright", "ok": False, "e": "bad_value"}))
                        else:
                            ok, bri = await asyncio.get_running_loop().run_in_executor(None, sys_set_brightness, pct)
                            await ws.send_str(json.dumps({"t": "sysack", "k": "bright", "ok": ok, "bri": bri,
                                                           **({} if ok else {"e": "unavailable"})}))
                    continue

                if t == "media_seek":
                    # Now Playing scrub: queue an absolute seek onto the SMTC
                    # worker thread; MEDIA.seek never blocks the input loop.
                    if not coop:
                        try:
                            seek_s = float(data.get("v"))
                        except (TypeError, ValueError):
                            seek_s = None
                        if seek_s is not None and 0.0 <= seek_s <= 86400.0:
                            MEDIA.seek(seek_s)
                    continue

                if paused:
                    continue

                if coop and t in ("m", "mb", "mouse_down", "mouse_up", "double_click", "w", "key", "combo", "txt", "pen", "k", "clip"):
                    continue

                if t == "macro":
                    steps = data.get("steps")
                    if isinstance(steps, list) and steps:
                        await cancel_macro()
                        macro_task = asyncio.create_task(
                            execute_macro(steps, pad, allow_pointer=not coop)
                        )
                    continue

                if t == "m":
                    rem_x += data["dx"]
                    rem_y += data["dy"]
                    ix, iy = int(rem_x), int(rem_y)
                    rem_x -= ix
                    rem_y -= iy
                    move_mouse_raw(ix, iy)

                elif t == "s":  # left stick
                    pad.left_joystick(x_value=_stick(data["x"]), y_value=_stick(-data["y"]))
                    pad.update()

                elif t == "rs":  # right stick
                    pad.right_joystick(x_value=_stick(data["x"]), y_value=_stick(-data["y"]))
                    pad.update()

                elif t == "b":
                    set_pad_button(pad, data["b"], bool(data["d"]))

                elif t == "ax":  # analog axis (driving): throttle/brake 0..1, steer -1..1
                    name = data.get("a")
                    v = float(data.get("v", 0.0))
                    if name == "throttle":
                        pad.right_trigger(value=int(max(0.0, min(1.0, v)) * 255))
                    elif name == "brake":
                        pad.left_trigger(value=int(max(0.0, min(1.0, v)) * 255))
                    elif name == "steer":
                        pad.left_joystick(x_value=_stick(max(-1.0, min(1.0, v))), y_value=0)
                    pad.update()

                elif t == "mb":
                    b, down = data["b"], bool(data["d"])
                    mouse_button(b, down)
                    (held_mouse.add if down else held_mouse.discard)(b)

                elif t == "mouse_down":
                    b = data.get("b", "left")
                    if b in ("left", "right", "middle"):
                        mouse_button(b, True)
                        held_mouse.add(b)

                elif t == "mouse_up":
                    b = data.get("b", "left")
                    if b in ("left", "right", "middle"):
                        mouse_button(b, False)
                        held_mouse.discard(b)

                elif t == "double_click":
                    b = data.get("b", "left")
                    if b in ("left", "right", "middle"):
                        mouse_button(b, True)
                        mouse_button(b, False)
                        await asyncio.sleep(0.04)
                        mouse_button(b, True)
                        mouse_button(b, False)
                        held_mouse.discard(b)

                elif t == "pen":  # canvas absolute tablet / stylus input
                    nx = float(data.get("x", 0.5))
                    ny = float(data.get("y", 0.5))
                    down = bool(data.get("d", False))
                    ink = bool(data.get("ink", True))
                    last_pen_x, last_pen_y = nx, ny
                    used_ink = False
                    if ink and pen_injector.available:
                        used_ink = pen_injector.send(
                            nx, ny,
                            float(data.get("p", 0.5)),
                            int(data.get("tx", 0)),
                            int(data.get("ty", 0)),
                            down,
                            int(data.get("btn", 0)),
                            bool(data.get("hover", False)),
                        )
                    if not used_ink:
                        move_mouse_abs(nx, ny)
                        if down and "left" not in held_mouse:
                            mouse_button("left", True)
                            held_mouse.add("left")
                        elif not down and "left" in held_mouse:
                            mouse_button("left", False)
                            held_mouse.discard("left")

                elif t == "w":  # scroll wheel / pinch-zoom (notches, fractional ok)
                    rem_wy += float(data.get("dy", 0)) * 120.0
                    rem_wx += float(data.get("dx", 0)) * 120.0
                    iy, ix = int(rem_wy), int(rem_wx)
                    rem_wy -= iy
                    rem_wx -= ix
                    ctrl = bool(data.get("c"))
                    if ctrl and iy:
                        press_key(VK_CONTROL, True)
                    mouse_wheel(iy)
                    if ctrl and iy:
                        press_key(VK_CONTROL, False)
                    mouse_wheel(ix, horizontal=True)

                elif t == "key":
                    vk, down = int(data["vk"]), bool(data["d"])
                    press_key(vk, down)
                    (held_keys.add if down else held_keys.discard)(vk)

                elif t == "combo":  # press in order, release in reverse (shortcuts, media keys)
                    vks = [int(v) for v in data.get("vks", [])]
                    for vk in vks:
                        press_key(vk, True)
                    await asyncio.sleep(0.015)
                    for vk in reversed(vks):
                        press_key(vk, False)

                elif t == "txt":
                    await asyncio.get_running_loop().run_in_executor(
                        None, type_text, str(data.get("s", ""))[:2000])

                elif t == "clip":  # universal clipboard: text -> PC clipboard
                    # Explicit phone action only; never sent automatically.
                    # Blocked while paused (above) and for co-op pads.
                    text = data.get("s")
                    if not isinstance(text, str) or not text:
                        await ws.send_str(json.dumps({"t": "clip_ack", "ok": False, "e": "empty"}))
                    elif len(text) > MAX_CLIPBOARD_CHARS:
                        await ws.send_str(json.dumps({"t": "clip_ack", "ok": False, "e": "too_large"}))
                    else:
                        ok = await asyncio.get_running_loop().run_in_executor(
                            None, set_clipboard_text, text)
                        if ok:
                            print(f"[+] Clipboard: {len(text)} chars from player {slot.index + 1}")
                        else:
                            print(f"[!] Clipboard write failed (player {slot.index + 1})")
                        await ws.send_str(json.dumps(
                            {"t": "clip_ack", "ok": True} if ok
                            else {"t": "clip_ack", "ok": False, "e": "clipboard"}))

                elif t == "k":  # legacy
                    if data.get("k") == "ESC":
                        press_key(VK_ESCAPE, False)
                        press_key(VK_ESCAPE, True)
                        press_key(VK_ESCAPE, False)
                else:
                    # Feature plane (M2/M2.5). Every known input type has
                    # had its turn by now, so what is left is either a
                    # feature frame or a frame nobody understands.
                    # FEATURES.dispatch never blocks, never raises, and
                    # runs no handler on this loop: the handler goes to
                    # the feature executor, and only after the capability
                    # check, the argument check and the approval check
                    # have all passed.
                    await FEATURES.dispatch(
                        data,
                        device_id=feature_device,
                        connection_id=feat_conn,
                    )
            except Exception as e:  # never let one bad message drop the connection
                print(f"[!] bad message ignored: {e!r}")
            finally:
                # Runs for every branch, including the `continue` fast paths,
                # so the recorded duration really is handler time only. The
                # start timestamp is kept as well: the gap between consecutive
                # starts is a timer-free measure of how long the loop went
                # without servicing a frame.
                if PERF_ENABLED:
                    PERF_SAMPLES.append((_perf_t0, time.perf_counter() - _perf_t0))
    finally:
        if media_q is not None:
            MEDIA.detach(media_q)
        if media_pump is not None:
            media_pump.cancel()
        if feat_conn is not None:
            FEATURES.detach(feat_conn)
        if feat_pump is not None:
            feat_pump.cancel()
        if wd_task is not None and not wd_task.done():
            wd_task.cancel()
        await cancel_macro()
        release_everything()
        _release_slot(slot)
        _notify_status()
        print(f"[-] Phone disconnected (player {slot.index + 1}).")
    return ws


def _usable_lan_ip(ip):
    """True for a real private LAN IPv4 address (not loopback/APIPA/Tailscale)."""
    try:
        addr = ipaddress.IPv4Address(str(ip).strip())
    except ValueError:
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return False
    if addr in ipaddress.IPv4Network("100.64.0.0/10"):
        return False  # Tailscale / carrier-grade NAT
    return addr.is_private


def get_local_ip():
    """Prefer the real Wi-Fi/LAN address that a phone on the same network can reach."""
    candidates = []

    # The routing trick is the most reliable when the PC has internet access.
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        candidates.append(s.getsockname()[0])
    except Exception:
        pass
    finally:
        s.close()

    # Fall back to resolving the machine name (works on offline LANs).
    try:
        for entry in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            candidates.append(entry[4][0])
    except Exception:
        pass

    for ip in candidates:
        if _usable_lan_ip(ip):
            return ip

    # Keep a usable address even when the Wi-Fi is down and only a private
    # (non-loopback) address exists.
    for ip in candidates:
        try:
            addr = ipaddress.IPv4Address(str(ip).strip())
        except ValueError:
            continue
        if not (addr.is_loopback or addr.is_link_local or addr.is_unspecified):
            return ip

    return "127.0.0.1"


def _tailscale_exe():
    """Find tailscale.exe even when its folder is not on PATH."""
    found = shutil.which("tailscale") or shutil.which("tailscale.exe")
    if found:
        return found
    for path in (
        r"C:\Program Files\Tailscale\tailscale.exe",
        r"C:\Program Files (x86)\Tailscale\tailscale.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Tailscale\tailscale.exe"),
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
        "/usr/bin/tailscale",
        "/usr/local/bin/tailscale",
        "/opt/homebrew/bin/tailscale",
    ):
        if os.path.isfile(path):
            return path
    return None


_TS_CACHE = {"at": 0.0, "ip": None}


def get_tailscale_ip():
    """Return the Tailscale IPv4 address if Tailscale is installed and online."""
    now = time.monotonic()
    if now - _TS_CACHE["at"] < 2.0:
        return _TS_CACHE["ip"]

    ip = _detect_tailscale_ip()
    _TS_CACHE["at"] = now
    _TS_CACHE["ip"] = ip
    return ip


def _detect_tailscale_ip():
    exe = _tailscale_exe()
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except Exception:
        return None
    if out.returncode != 0:
        return None
    for line in out.stdout.splitlines():
        ip = line.strip().split()[0] if line.strip() else ""
        try:
            addr = ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if addr in ipaddress.IPv4Network("100.64.0.0/10"):
            return str(addr)
    return None


# --- Tailscale MagicDNS name (M2.5B) ------------------------------------
# The MagicDNS name is this machine's own identity inside the tailnet, so it
# can be trusted: it is read from the local Tailscale client, never from a
# request. It is refreshed by a background thread so no request ever waits
# for the tailscale process.

_TS_DNS = {"at": 0.0, "name": ""}
_TS_DNS_THREAD = None


def _detect_tailscale_dns_name():
    """This PC's Tailscale MagicDNS name, or "" when it is not available."""
    exe = _tailscale_exe()
    if not exe:
        return ""
    try:
        out = subprocess.run(
            [exe, "status", "--json"],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
    except Exception:
        return ""
    if out.returncode != 0:
        return ""
    try:
        data = json.loads(out.stdout)
    except Exception:
        return ""
    name = ""
    try:
        name = str((data.get("Self") or {}).get("DNSName") or "")
    except Exception:
        name = ""
    if not name:
        # Older clients: HostName + MagicDNSSuffix.
        try:
            own = data.get("Self") or {}
            host = str(own.get("HostName") or "")
            suffix = str(data.get("MagicDNSSuffix") or "")
            if host and suffix:
                name = f"{host}.{suffix}"
        except Exception:
            name = ""
    name = _normalise_host(name)
    return name if _valid_allowed_host(name) else ""


def get_tailscale_dns_name():
    """This PC's MagicDNS name (cached; refreshed in the background)."""
    return _TS_DNS["name"]


def refresh_tailscale_dns_name():
    """Ask the local Tailscale client for this PC's MagicDNS name."""
    name = _detect_tailscale_dns_name()
    _TS_DNS.update(at=time.monotonic(), name=name)
    return name


def start_tailscale_dns_watcher(interval=30.0):
    """Keep the cached MagicDNS name fresh without blocking any request."""
    global _TS_DNS_THREAD
    if _TS_DNS_THREAD is not None and _TS_DNS_THREAD.is_alive():
        return

    def run():
        while True:
            try:
                refresh_tailscale_dns_name()
            except Exception:
                pass
            time.sleep(interval)

    _TS_DNS_THREAD = threading.Thread(target=run, daemon=True, name="zynk-tsdns")
    _TS_DNS_THREAD.start()


async def _feature_startup(app):
    """Start the feature plane together with the server.

    The registry is filled a few lines below, but registering starts
    nothing: the plane costs no threads and no wake-ups until a feature
    is actually used.

    Two files are opened here, both in the per-user data directory:

      * `capabilities.json` - the owner's per-device grants. It is keyed
        by the *fingerprint* of a device token, never by the token.
      * `audit.log` - the append-only record of every feature request.

    The control areas are registered afterwards. Registration only fills
    the registry: it starts no thread, arms no timer and subscribes to
    nothing, so a server with no phone attached stays idle.
    """
    FEATURES.start(
        asyncio.get_running_loop(),
        capability_path=os.path.join(user_data_dir(), "capabilities.json"),
        audit_path=os.path.join(user_data_dir(), "audit.log"),
    )
    register_all(FEATURES)
    # The OpenCode source is armed here, not started: arming only lets it
    # hear about a phone that wants its events. No thread and no
    # connection exist until one does. The notification listener follows
    # the same rule and stays completely idle until a phone holding
    # `notify` connects.
    OPENCODE.start()
    NOTIFICATIONS.start()
    PUSH.start()
    CLIP_SYNC.start()


async def _feature_shutdown(app):
    """Stop the feature plane together with the server.

    Never blocks: a feature that hangs must not keep the server from
    shutting down.
    """
    CLIP_SYNC.stop()
    PUSH.stop()
    NOTIFICATIONS.stop()
    OPENCODE.stop()
    FEATURES.stop()


# --------------------------------------------------------------------------
# Owner-side capability controls.
#
# These are the only functions that may create a grant. They live on the PC
# side of the product and are called by the desktop app; there is no
# phone-reachable route to any of them. The phone-facing path can read
# the grants (to answer "not granted") but cannot change them.
# --------------------------------------------------------------------------

def paired_device_ids():
    """The fingerprints of every paired device.

    The paired-phone store is keyed by the raw token. The owner never
    sees a token and the capability store never holds one, so this
    returns the same fingerprint the grants are keyed by.
    """
    ids = []
    try:
        with _TRUSTED_LOCK:
            devices = _load_trusted_devices()
        for token in devices:
            try:
                ids.append(FEATURES.device_id(token))
            except Exception:
                continue
    except Exception:
        pass
    return sorted(set(ids))


def feature_capabilities():
    """The capability ids the owner can grant, with their short labels."""
    return sorted(
        (cap, CAPABILITY_LABELS.get(cap, description))
        for cap, description in CAPABILITIES.items()
    )


def feature_grants(device):
    """The capabilities one device holds."""
    try:
        return sorted(FEATURES.capability_grants(device))
    except Exception:
        return []


def grant_feature_capability(device, capability):
    """Grant one capability to one paired device. Owner side only.

    Only a device *fingerprint* is accepted. A caller that passes a raw
    device token by mistake is refused rather than persisting a bearer
    credential to the capability store.
    """
    if not is_device_id(device):
        return False
    try:
        return FEATURES.grant_capability(device, capability)
    except Exception:
        return False


def revoke_feature_capability(device, capability):
    """Withdraw one capability from one paired device. Owner side only."""
    if not is_device_id(device):
        return False
    try:
        return FEATURES.revoke_capability(device, capability)
    except Exception:
        return False


def revoke_all_feature_capabilities():
    """Withdraw every capability from every device. Owner side only.

    Used by "Forget phones": a phone that has been unpaired loses its
    permissions with it.
    """
    revoked = 0
    try:
        for device in FEATURES.granted_devices():
            if FEATURES.revoke_all_capabilities(device):
                revoked += 1
    except Exception:
        pass
    return revoked


# --------------------------------------------------------------------------
# Phone <-> PC transfer and PC notification HTTP routes.
#
# These are deliberately outside the WebSocket input path: streaming a file
# or reading notifications can never delay a pad / touchpad / gyro frame.
# Every route authenticates the paired device token from a request header -
# never a URL - checks Origin/Host, and enforces the owner's capability grant
# (default-deny). No file name, path, clipboard text, notification text or
# token is ever logged.
# --------------------------------------------------------------------------

def _private_json(payload, status=200):
    return web.json_response(
        payload,
        status=status,
        headers={
            "Cache-Control": "no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _feature_http_token(request):
    """The device token from X-Zynk-Token or Authorization: Bearer."""
    token = (request.headers.get("X-Zynk-Token") or "").strip()
    if not token:
        auth = (request.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    return token


async def _authorize_feature_http(request, capability):
    """(device_id, None) when allowed, else (None, error response)."""
    if not origin_allowed(request):
        return None, _private_json({"ok": False, "e": "forbidden"}, status=403)
    token = _feature_http_token(request)
    if not token:
        return None, _private_json({"ok": False, "e": "unauthorized"}, status=401)
    loop = asyncio.get_running_loop()
    try:
        trusted = await loop.run_in_executor(None, check_device_token, token)
    except Exception:
        trusted = False
    if not trusted:
        return None, _private_json({"ok": False, "e": "unauthorized"}, status=401)
    try:
        device = FEATURES.device_id(token)
        allowed = FEATURES.has_capability(device, capability)
    except Exception:
        allowed = False
    if not allowed:
        return None, _private_json({"ok": False, "e": "not_granted"}, status=403)
    return device, None


def _download_disposition(name):
    fallback = name.encode("ascii", "replace").decode("ascii")
    fallback = "".join(
        ch if ord(ch) >= 32 and ch not in '"\\\r\n' else "_"
        for ch in fallback
    )
    return (
        f'attachment; filename="{fallback}"; '
        f"filename*=UTF-8''{quote(name, safe='')}"
    )


async def _abort_upload(loop, upload):
    try:
        await asyncio.shield(loop.run_in_executor(None, upload.abort))
    except BaseException:
        pass


async def _read_body_limited(request, limit):
    """Request body up to `limit` bytes, or None when it exceeds that."""
    chunks = []
    total = 0
    async for chunk in request.content.iter_chunked(64 * 1024):
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_json_limited(request, limit=16384):
    body = await _read_body_limited(request, limit)
    if body is None:
        return None
    try:
        data = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


async def transfer_list_handler(request):
    _device, err = await _authorize_feature_http(request, CAP_TRANSFER)
    if err is not None:
        return err
    loop = asyncio.get_running_loop()
    try:
        files = await loop.run_in_executor(None, TRANSFER.list_files)
    except TransferError:
        return _private_json({"ok": False, "e": "unavailable"}, status=503)
    except Exception:
        return _private_json({"ok": False, "e": "unavailable"}, status=503)
    return _private_json({
        "ok": True,
        "files": files,
        "maxBytes": TRANSFER.max_bytes,
    })


async def transfer_upload_handler(request):
    _device, err = await _authorize_feature_http(request, CAP_TRANSFER)
    if err is not None:
        return err
    raw_name = request.headers.get("X-Zynk-Filename")
    if raw_name:
        try:
            name = unquote(raw_name, encoding="utf-8", errors="replace")
        except Exception:
            name = raw_name
    else:
        name = request.query.get("name", "")
    if not safe_filename(name):
        return _private_json({"ok": False, "e": "bad_name"}, status=400)
    loop = asyncio.get_running_loop()
    try:
        upload = await loop.run_in_executor(
            None, TRANSFER.begin_upload, name
        )
    except TransferError as exc:
        status = 400 if exc.code == "bad_name" else 503
        return _private_json({"ok": False, "e": exc.code}, status=status)
    except Exception:
        return _private_json({"ok": False, "e": "unavailable"}, status=503)
    try:
        declared = request.content_length
        if declared is not None and declared > TRANSFER.max_bytes:
            raise TransferError("too_large")
        async for chunk in request.content.iter_chunked(UPLOAD_CHUNK):
            if not chunk:
                continue
            await loop.run_in_executor(None, upload.write, chunk)
        info = await loop.run_in_executor(None, upload.commit)
        return _private_json({"ok": True, "file": info}, status=201)
    except TransferError as exc:
        await _abort_upload(loop, upload)
        if exc.code == "too_large":
            return _private_json({"ok": False, "e": "too_large"}, status=413)
        if exc.code == "bad_name":
            return _private_json({"ok": False, "e": "bad_name"}, status=400)
        return _private_json({"ok": False, "e": "unavailable"}, status=503)
    except web.HTTPException as exc:
        await _abort_upload(loop, upload)
        code = "too_large" if exc.status == 413 else "unavailable"
        return _private_json({"ok": False, "e": code}, status=exc.status)
    except asyncio.CancelledError:
        await _abort_upload(loop, upload)
        raise
    except Exception:
        await _abort_upload(loop, upload)
        return _private_json({"ok": False, "e": "unavailable"}, status=503)


async def transfer_file_handler(request):
    _device, err = await _authorize_feature_http(request, CAP_TRANSFER)
    if err is not None:
        return err
    name = request.match_info.get("name", "")
    loop = asyncio.get_running_loop()
    try:
        path = await loop.run_in_executor(
            None, TRANSFER.resolve_download, name
        )
    except Exception:
        path = None
    if not path:
        return _private_json({"ok": False, "e": "not_found"}, status=404)
    return web.FileResponse(path, headers={
        "Cache-Control": "no-store, max-age=0",
        "Content-Type": "application/octet-stream",
        "Content-Disposition": _download_disposition(name),
        "X-Content-Type-Options": "nosniff",
    })


async def transfer_clipboard_handler(request):
    _device, err = await _authorize_feature_http(request, CAP_TRANSFER)
    if err is not None:
        return err
    loop = asyncio.get_running_loop()
    text = await loop.run_in_executor(None, get_clipboard_text)
    return _private_json({"ok": True, "text": text or ""})


async def notifications_get_handler(request):
    _device, err = await _authorize_feature_http(request, CAP_NOTIFY)
    if err is not None:
        return err
    return _private_json({"ok": True, **NOTIFICATIONS.snapshot()})


async def notifications_clear_handler(request):
    _device, err = await _authorize_feature_http(request, CAP_NOTIFY)
    if err is not None:
        return err
    NOTIFICATIONS.clear()
    return _private_json({"ok": True, **NOTIFICATIONS.snapshot()})


async def notifications_action_handler(request):
    _device, err = await _authorize_feature_http(request, CAP_NOTIFY)
    if err is not None:
        return err
    data = await _read_json_limited(request)
    if data is None:
        return _private_json({"ok": False, "e": "bad_request"}, status=400)
    nid = data.get("id")
    action = data.get("action")
    if not isinstance(nid, str) or not nid or len(nid) > 80 \
            or action not in ("open", "dismiss"):
        return _private_json({"ok": False, "e": "bad_request"}, status=400)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, NOTIFICATIONS.act, nid, action)
    if result == "ok":
        return _private_json({"ok": True})
    if result == "not_found":
        return _private_json({"ok": False, "e": "not_found"}, status=404)
    if result == "bad_action":
        return _private_json({"ok": False, "e": "bad_request"}, status=400)
    return _private_json({"ok": False, "e": "unavailable"}, status=503)


async def transfer_clipboard_post_handler(request):
    """Phone -> PC clipboard text (auto-sync). Body: {"text": "..."}."""
    _device, err = await _authorize_feature_http(request, CAP_TRANSFER)
    if err is not None:
        return err
    limit = MAX_CLIPBOARD_CHARS * 4 + 4096
    data = await _read_json_limited(request, limit=limit)
    if data is None:
        declared = request.content_length or 0
        if declared > limit:
            return _private_json({"ok": False, "e": "too_large"}, status=413)
        return _private_json({"ok": False, "e": "bad_request"}, status=400)
    text = data.get("text")
    if not isinstance(text, str) or not text:
        return _private_json({"ok": False, "e": "empty"}, status=400)
    if len(text) > MAX_CLIPBOARD_CHARS:
        return _private_json({"ok": False, "e": "too_large"}, status=413)
    loop = asyncio.get_running_loop()
    ok = await loop.run_in_executor(None, set_clipboard_text, text)
    if not ok:
        return _private_json({"ok": False, "e": "unavailable"}, status=503)
    return _private_json({"ok": True})


async def transfer_clipboard_image_get_handler(request):
    _device, err = await _authorize_feature_http(request, CAP_TRANSFER)
    if err is not None:
        return err
    loop = asyncio.get_running_loop()
    png, code = await loop.run_in_executor(None, get_clipboard_image_png)
    if not png:
        status = 404 if code == "no_image" else 503
        return _private_json({"ok": False, "e": code}, status=status)
    return web.Response(
        body=png,
        content_type="image/png",
        headers={
            "Cache-Control": "no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
        },
    )


async def transfer_clipboard_image_post_handler(request):
    """Phone -> PC clipboard image. Body: raw PNG bytes."""
    _device, err = await _authorize_feature_http(request, CAP_TRANSFER)
    if err is not None:
        return err
    body = await _read_body_limited(request, MAX_CLIPBOARD_IMAGE_BYTES)
    if body is None:
        return _private_json({"ok": False, "e": "too_large"}, status=413)
    if not body:
        return _private_json({"ok": False, "e": "empty"}, status=400)
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(
        None, set_clipboard_image_png, body)
    if result == "ok":
        return _private_json({"ok": True})
    if result == "bad_image":
        return _private_json({"ok": False, "e": "bad_image"}, status=400)
    return _private_json({"ok": False, "e": "unavailable"}, status=503)


async def push_public_handler(request):
    _device, err = await _authorize_feature_http(request, CAP_NOTIFY)
    if err is not None:
        return err
    try:
        key = PUSH.public_key_b64()
    except Exception:
        return _private_json({"ok": False, "e": "unavailable"}, status=503)
    return _private_json({"ok": True, "key": key})


async def push_subscribe_handler(request):
    device, err = await _authorize_feature_http(request, CAP_NOTIFY)
    if err is not None:
        return err
    data = await _read_json_limited(request)
    if data is None:
        return _private_json({"ok": False, "e": "bad_request"}, status=400)
    keys = data.get("keys") if isinstance(data.get("keys"), dict) else {}
    try:
        PUSH.subscribe(
            device,
            data.get("endpoint"),
            keys.get("p256dh") or data.get("p256dh"),
            keys.get("auth") or data.get("auth"),
        )
    except (ValueError, TypeError):
        return _private_json({"ok": False, "e": "bad_subscription"}, status=400)
    PUSH.start()
    return _private_json({"ok": True})


async def push_unsubscribe_handler(request):
    device, err = await _authorize_feature_http(request, CAP_NOTIFY)
    if err is not None:
        return err
    data = await _read_json_limited(request)
    endpoint = (data or {}).get("endpoint")
    PUSH.unsubscribe(device, endpoint if isinstance(endpoint, str) else None)
    return _private_json({"ok": True})


def make_app():
    app = web.Application(
        middlewares=[host_guard],
        client_max_size=TRANSFER.max_bytes + 1024 * 1024,
    )
    app.router.add_get("/", index_handler)
    app.router.add_get("/index.html", index_handler)
    app.router.add_get("/manifest.json", manifest_handler)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/qr.png", qr_handler)
    app.router.add_get("/qr", qr_page_handler)
    app.router.add_get("/jsqr.min.js", jsqr_handler)
    app.router.add_get("/sw.js", sw_handler)
    app.router.add_get("/transfer/list", transfer_list_handler)
    app.router.add_post("/transfer/upload", transfer_upload_handler)
    app.router.add_get("/transfer/file/{name}", transfer_file_handler)
    app.router.add_get("/transfer/clipboard", transfer_clipboard_handler)
    app.router.add_post("/transfer/clipboard", transfer_clipboard_post_handler)
    app.router.add_get("/transfer/clipboard/image", transfer_clipboard_image_get_handler)
    app.router.add_post("/transfer/clipboard/image", transfer_clipboard_image_post_handler)
    app.router.add_get("/notifications", notifications_get_handler)
    app.router.add_post("/notifications/clear", notifications_clear_handler)
    app.router.add_post("/notifications/action", notifications_action_handler)
    app.router.add_get("/push/vapid-public", push_public_handler)
    app.router.add_post("/push/subscribe", push_subscribe_handler)
    app.router.add_post("/push/unsubscribe", push_unsubscribe_handler)
    icons = os.path.join(RESOURCE_DIR, "icons")
    if os.path.isdir(icons):
        app.router.add_static("/icons/", icons)
    app.on_startup.append(_feature_startup)
    app.on_cleanup.append(_feature_shutdown)
    return app


def _save_qr(qr, path):
    """Write a QR image atomically so a phone never fetches a half-written file."""
    tmp = path + ".tmp"
    qr.make_image(fill_color="black", back_color="white").save(tmp)
    os.replace(tmp, path)


def build_pairing(pairing_pin):
    """Build URL/QR data for a PIN and save the QR images to DATA_DIR."""
    global _QR_PIN
    ip = get_local_ip()
    local_ok = _usable_lan_ip(ip)
    hostname = get_local_hostname()
    # Primary URL: https://<device_id>.0009847.xyz:<port> with a certificate,
    # plain http://<local-ip>:<port> without it — matching the scheme the
    # server actually serves. The device hostname is permanent, so a QR saved
    # on a phone keeps working across Wi-Fi / IP changes.
    url, fallback_url = lan_urls()
    pair_url = f"{url}/?pin={pairing_pin}"
    fallback_pair_url = f"{fallback_url}/?pin={pairing_pin}" if fallback_url else ""

    # Optional remote (Tailscale) address, works outside the local network
    scheme = "https" if tls_cert_pair()[0] is not None else "http"
    ts_ip = get_tailscale_ip()
    remote_url = f"{scheme}://{ts_ip}:{PORT}" if ts_ip else None
    remote_pair_url = f"{remote_url}/?pin={pairing_pin}" if remote_url else None
    remote_status = "online" if ts_ip else ("offline" if _tailscale_exe() else "missing")

    # QR code images for easy sharing (includes PIN for one-scan pairing)
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(pair_url)
    qr.make(fit=True)
    qr_path = os.path.join(DATA_DIR, "qr.png")
    _save_qr(qr, qr_path)
    with _PIN_LOCK:
        _QR_PIN = pairing_pin          # so /qr.png knows it is still current

    qr_remote = None
    qr_remote_path = None
    if remote_pair_url:
        qr_remote = qrcode.QRCode(version=1, box_size=10, border=4)
        qr_remote.add_data(remote_pair_url)
        qr_remote.make(fit=True)
        qr_remote_path = os.path.join(DATA_DIR, "qr_remote.png")
        _save_qr(qr_remote, qr_remote_path)
    elif os.path.exists(os.path.join(DATA_DIR, "qr_remote.png")):
        try:
            os.remove(os.path.join(DATA_DIR, "qr_remote.png"))  # stale Tailscale QR
        except OSError:
            pass

    return {
        "pin": pairing_pin,
        "ip": ip,
        "hostname": hostname,
        "local_ok": local_ok,
        "url": url,
        "pair_url": pair_url,
        "fallback_url": fallback_url,
        "fallback_pair_url": fallback_pair_url,
        "remote_url": remote_url,
        "remote_pair_url": remote_pair_url,
        "remote_status": remote_status,
        "qr_path": qr_path,
        "qr_remote_path": qr_remote_path,
        "qr": qr,
        "qr_remote": qr_remote,
    }


def print_pairing_info(pairing_pin):
    """Print local + remote (Tailscale) URLs and QR codes to the console.

    This is the one place the PIN is shown, and it is called once at start-up.
    A rotation must not print it again (see watch_pairing_rotation): a PIN
    that lives in the scrollback - or in a captured console log - is a
    secret that stays valid long after it was rotated away.
    """
    info = build_pairing(pairing_pin)
    qr = info["qr"]
    qr_remote = info["qr_remote"]
    url = info["url"]
    fallback_url = info.get("fallback_url")
    remote_url = info["remote_url"]

    print("\n==========================================")
    if not info["local_ok"]:
        print(" [!] No Wi-Fi / LAN address found - connect this PC to the same")
        print("     Wi-Fi as your phone, then press New PIN in the app.")
    print(f" Open on phone (local Wi-Fi): {url}")
    if fallback_url:
        print(f" Fallback IP address:         {fallback_url}")
    print(f" Pairing PIN: {pairing_pin}")
    print("\n [ LOCAL Wi-Fi QR ]  scan for instant pairing")
    qr.print_ascii()
    if remote_url:
        print(f"\n Open on phone (remote/Tailscale): {remote_url}")
        print(" [ REMOTE / TAILSCALE QR ]  same PIN, works from anywhere")
        qr_remote.print_ascii()
    else:
        print("\n Remote/Tailscale: not detected (install Tailscale and log in")
        print(" to also get a remote QR code here).")
    print(f" QR image: {info['qr_path']}")
    print(f" The PIN is valid for {int(PIN_TTL // 60)} minutes. After that the app")
    print(f" and {local_qr_url()} (this PC only) show the current one.")
    print(" Extra hostnames for remote access (Tailscale MagicDNS, router")
    print(" aliases) are approved in the app, or with --allow-host <name>.")
    print("==========================================\n")


def disconnect_active():
    """Close every paired phone (used when the PIN changes)."""
    for slot in _SLOTS:
        ws, loop = slot.ws, slot.loop
        if ws is not None and loop is not None and not ws.closed:
            try:
                loop.call_soon_threadsafe(lambda ws=ws: asyncio.ensure_future(ws.close()))
            except Exception:
                pass


# ---------------------------------------------------- Background server (GUI)
_SERVER_THREAD = None
_SERVER_LOOP = None
_SERVER_STOP_EVENT = None
_SERVER_ERROR = None


async def _tls_swap_watcher(runner, site, bound):
    """Move the listener onto a better certificate whenever one appears.

    Covers the first run (plain HTTP until the per-user cert is issued), plus
    renewals and a wildcard pair dropped into ./certs while Zynk stays open.
    Existing phone connections are untouched: only the listener is rebound.
    """
    loop = asyncio.get_running_loop()
    event = asyncio.Event()
    _TLS_SWAP["loop"] = loop
    _TLS_SWAP["event"] = event
    last_pass = 0.0
    last_ip_check = 0.0
    while True:
        try:
            await asyncio.wait_for(event.wait(), timeout=10.0)
        except asyncio.TimeoutError:
            pass
        event.clear()
        if time.monotonic() - last_pass > 3600.0:  # hourly housekeeping pass
            last_pass = time.monotonic()
            try:
                ensure_user_cert()
            except Exception:
                pass
        # Keep <device_id>.0009847.xyz pointed at this PC's current LAN IP:
        # a cheap no-op unless the IP changed (or the last POST failed).
        if time.monotonic() - last_ip_check > 30.0:
            last_ip_check = time.monotonic()
            try:
                register_device(get_local_ip())
            except Exception:
                pass
        pair = tls_cert_pair()
        if pair[0] is None or pair == bound:
            continue
        try:
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.load_cert_chain(*pair)
            await site.stop()
            site = web.TCPSite(runner, "0.0.0.0", PORT, ssl_context=ssl_ctx)
            await site.start()
            bound = pair
            url, _fallback = lan_urls()
            print(f"[+] HTTPS active: {url}")  # never log the PIN
            pin = pairing_pin()
            if pin:
                build_pairing(pin)  # regenerate the QR with the https URL
        except Exception as exc:
            print(f"[!] Could not switch the listener to HTTPS: {exc!r}")


async def _serve_forever(ssl_ctx, ready, bound_pair):
    global _SERVER_STOP_EVENT
    app = make_app()
    # The access log is switched OFF on purpose. aiohttp's access log
    # writes the whole request line, query string included, and a phone
    # that reconnects with the legacy `?token=` transport puts its
    # long-lived bearer credential right there. Nothing in Zynk reads
    # the access log, so disabling it costs nothing and keeps a device
    # token out of any log file the owner (or a log shipper) may keep.
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT, ssl_context=ssl_ctx)
    _SERVER_STOP_EVENT = asyncio.Event()
    await site.start()
    MEDIA.start(asyncio.get_running_loop())   # optional Now Playing bridge
    ready.set()
    watcher = asyncio.create_task(_tls_swap_watcher(runner, site, bound_pair))
    try:
        await _SERVER_STOP_EVENT.wait()
    finally:
        watcher.cancel()
        try:
            await watcher
        except (asyncio.CancelledError, Exception):
            pass
        await runner.cleanup()


def start_background(pairing_pin=None):
    """Start the web server on a background thread (HTTPS when a certificate
    is available, plain HTTP otherwise — the per-user cert is issued in the
    background and the listener upgrades itself once it lands). Returns after
    it is listening."""
    global _SERVER_THREAD, _SERVER_LOOP, _SERVER_ERROR
    if _SERVER_THREAD is not None and _SERVER_THREAD.is_alive():
        return True
    if pairing_pin is not None:
        set_pairing_pin(pairing_pin)

    ssl_ctx = make_ssl_context()
    bound_pair = tls_cert_pair()
    if ssl_ctx is None:
        print("[!] No TLS certificate yet - plain HTTP for now; a per-user "
              "HTTPS certificate is issued automatically in the background")
    register_device()
    ensure_user_cert()
    start_tailscale_dns_watcher()

    ready = threading.Event()
    _SERVER_ERROR = None

    def run():
        global _SERVER_LOOP
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _SERVER_LOOP = loop
        try:
            loop.run_until_complete(_serve_forever(ssl_ctx, ready, bound_pair))
        except Exception as exc:
            _SERVER_ERROR = exc
            ready.set()
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()
            _SERVER_LOOP = None

    _SERVER_THREAD = threading.Thread(target=run, daemon=True, name="zynk-server")
    _SERVER_THREAD.start()
    ready.wait(timeout=15)
    if _SERVER_ERROR is not None:
        raise _SERVER_ERROR
    if not ready.is_set():
        raise RuntimeError("Server did not start in time")
    return True


def stop_background():
    global _SERVER_THREAD
    loop = _SERVER_LOOP
    stop_event = _SERVER_STOP_EVENT
    if loop is not None and stop_event is not None:
        try:
            loop.call_soon_threadsafe(stop_event.set)
        except Exception:
            pass
    if _SERVER_THREAD is not None:
        _SERVER_THREAD.join(timeout=5)
    _SERVER_THREAD = None


def watch_pairing_rotation(stop=None, interval=5.0):
    """CLI mode: refresh the QR when the PIN expires, without reprinting it.

    The GUI refreshes itself (zynk_gui._poll_pairing); the console has to do
    it here, otherwise the QR file would quietly go stale. The new PIN itself
    is NOT printed: the console already showed one, and a PIN that is written
    to the scrollback (or to a captured log) outlives its five-minute
    lifetime. The app and the PC-only /qr page always show the current one.
    """
    last = pairing_pin()
    while True:
        if stop is not None:
            if stop.wait(interval):
                return
        else:
            time.sleep(interval)
        current = pairing_pin()
        if current != last:
            last = current
            try:
                build_pairing(current)       # refresh qr.png / qr_remote.png
            except Exception as exc:
                print(f"[!] Could not refresh the pairing QR: {exc!r}")
            print(f"[*] The pairing PIN expired - it rotated. The app and "
                  f"{local_qr_url()} (this PC only) show the new one.")


def _host_command(argv):
    """Owner-side host management for console users (M2.5B).

    --allow-host NAME   approve one extra hostname (Tailscale MagicDNS,
                        a router alias, any name this PC is reached by)
    --forget-host NAME  withdraw an approved hostname
    --list-hosts        show the approved hostnames
    """
    for i, arg in enumerate(argv):
        if arg == "--list-hosts":
            hosts = sorted(load_allowed_hosts())
            print("Approved hostnames:", ", ".join(hosts) if hosts else "(none)")
            return True
        if arg in ("--allow-host", "--forget-host"):
            name = argv[i + 1] if i + 1 < len(argv) else ""
            try:
                if arg == "--allow-host":
                    print(f"[+] Allowed hostname: {add_allowed_host(name)}")
                else:
                    removed = remove_allowed_host(name)
                    print(f"[*] Removed hostname: {name}" if removed
                          else f"[!] Not in the approved list: {name}")
            except ValueError as exc:
                print(f"[!] {exc}")
            return True
    return False


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if _host_command(argv):
        return
    ssl_ctx = make_ssl_context()
    bound_pair = tls_cert_pair()
    if ssl_ctx is None:
        print("[!] No TLS certificate yet - plain HTTP for now; a per-user "
              "HTTPS certificate is issued automatically in the background")
    register_device()
    ensure_user_cert()
    start_tailscale_dns_watcher()

    set_pairing_pin(new_pin())
    print_pairing_info(pairing_pin())
    threading.Thread(target=watch_pairing_rotation, daemon=True).start()
    # Same serving loop as the GUI path so the listener can upgrade itself to
    # HTTPS once the per-user certificate lands.
    ready = threading.Event()
    try:
        asyncio.run(_serve_forever(ssl_ctx, ready, bound_pair))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
