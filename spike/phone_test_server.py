"""Phase 2 phone-to-PC WebRTC test server.

This is a standalone spike, not the Zynk app. It serves a small HTTPS page to
a phone, exchanges SDP with `aiortc` over the same local origin, and then
carries test input over three DataChannels:

  zynk-move     unreliable, unordered
  zynk-control  reliable, ordered
  zynk-state    reliable, unordered

It intentionally uses `RTCConfiguration(iceServers=[])` so no STUN/TURN or
internet access is involved. The phone and PC must be on the same LAN (or the
same Tailscale network, which will be tested separately).

Usage:
    python spike/phone_test_server.py
    python spike/phone_test_server.py --port 8443 --no-qr

Open the printed URL on the phone, accept the self-signed certificate warning,
and press Connect. The server prints channel opens, button changes, and test
results. `/stats?t=<token>` returns JSON counters for automation.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import ipaddress
import json
import os
import secrets
import socket
import ssl
import sys
import time
import traceback

import aiohttp.web as web
import qrcode
from aiortc import RTCConfiguration, RTCSessionDescription, RTCPeerConnection
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
    "ZynkBuild",
    "webrtc-spike",
    "cert",
)
NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}

TOKEN = ""
SESSIONS: dict[str, "Session"] = {}


# ---------------------------------------------------------------- networking


def local_ipv4_addresses() -> list[str]:
    """Return private IPv4 addresses, excluding loopback, APIPA and multicast."""
    found: set[str] = set()
    try:
        import ifaddr

        for adapter in ifaddr.get_adapters():
            for ip in adapter.ips:
                if not isinstance(ip.ip, str):
                    continue
                try:
                    addr = ipaddress.ip_address(ip.ip)
                except ValueError:
                    continue
                if addr.version != 4:
                    continue
                if addr.is_loopback or addr.is_link_local or addr.is_multicast:
                    continue
                if addr.is_private:
                    found.add(str(addr))
    except Exception:
        pass

    if not found:
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(("8.8.8.8", 80))
            found.add(probe.getsockname()[0])
            probe.close()
        except Exception:
            pass
    return sorted(found)


def _ip_rank(value: str) -> tuple[int, str]:
    addr = ipaddress.ip_address(value)
    if addr in ipaddress.ip_network("192.168.0.0/16"):
        return (0, value)
    if addr in ipaddress.ip_network("10.0.0.0/8"):
        return (1, value)
    if addr in ipaddress.ip_network("172.16.0.0/12"):
        return (2, value)
    if addr in ipaddress.ip_network("100.64.0.0/10"):
        return (4, value)
    return (3, value)


def primary_ip(ips: list[str]) -> str:
    if not ips:
        return "127.0.0.1"
    return sorted(ips, key=_ip_rank)[0]


# ------------------------------------------------------------------- TLS cert


def _cert_covers(cert_path: str, ip_strings: list[str]) -> bool:
    try:
        with open(cert_path, "rb") as handle:
            cert = x509.load_pem_x509_certificate(handle.read())
        now = datetime.datetime.now(datetime.timezone.utc)
        not_before = getattr(cert, "not_valid_before_utc", None)
        not_after = getattr(cert, "not_valid_after_utc", None)
        if not_before is None:
            not_before = cert.not_valid_before.replace(tzinfo=datetime.timezone.utc)
        if not_after is None:
            not_after = cert.not_valid_after.replace(tzinfo=datetime.timezone.utc)
        if not (not_before <= now <= not_after):
            return False
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        have = {str(value) for value in san.get_values_for_type(x509.IPAddress)}
        return "127.0.0.1" in have and set(ip_strings) <= have
    except Exception:
        return False


def ensure_cert(ip_strings: list[str]) -> tuple[str, str]:
    os.makedirs(DATA_DIR, exist_ok=True)
    cert_path = os.path.join(DATA_DIR, "cert.pem")
    key_path = os.path.join(DATA_DIR, "key.pem")
    if os.path.exists(cert_path) and os.path.exists(key_path):
        if _cert_covers(cert_path, ip_strings):
            return cert_path, key_path

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    names = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    seen = {"127.0.0.1"}
    for value in ip_strings:
        if value in seen:
            continue
        seen.add(value)
        names.append(x509.IPAddress(ipaddress.ip_address(value)))

    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "zynk-webrtc-spike")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .sign(key, hashes.SHA256())
    )

    with open(key_path, "wb") as handle:
        handle.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
    with open(cert_path, "wb") as handle:
        handle.write(cert.public_bytes(serialization.Encoding.PEM))
    print(f"[i] generated test certificate in {DATA_DIR}")
    return cert_path, key_path


# ------------------------------------------------------------------- sessions


class Session:
    def __init__(self, client: str, pc: RTCPeerConnection) -> None:
        self.client = client
        self.pc = pc
        self.created = time.time()
        self.closed = False
        self.channels: dict[str, object] = {}
        self.messages = 0
        self.pings = 0
        self.pongs_sent = 0
        self.buttons = 0
        self.button_state: dict[str, bool] = {}
        self.states = 0
        self.seen: set[int] = set()
        self.max_seq = -1
        self.epoch = None
        self.first_move_at: float | None = None
        self.last_move_at: float | None = None
        self.last_message_at: float | None = None

    def note(self, data: dict, channel: str) -> None:
        self.messages += 1
        self.last_message_at = time.time()
        kind = data.get("t")
        if kind == "ping":
            self.pings += 1
        elif kind == "move":
            sequence = data.get("seq")
            epoch = data.get("epoch")
            if epoch != self.epoch:
                self.epoch = epoch
                self.seen.clear()
                self.max_seq = -1
            if isinstance(sequence, int) and sequence >= 0:
                self.seen.add(sequence)
                self.max_seq = max(self.max_seq, sequence)
                now = time.time()
                if self.first_move_at is None:
                    self.first_move_at = now
                self.last_move_at = now
        elif kind == "b":
            self.buttons += 1
            self.button_state[str(data.get("b"))] = bool(data.get("d"))
        elif kind == "state":
            self.states += 1

    def as_dict(self) -> dict:
        received = len(self.seen)
        lost = max(0, self.max_seq + 1 - received) if self.max_seq >= 0 else 0
        duration = 0.0
        if self.first_move_at is not None and self.last_move_at is not None:
            duration = max(0.0, self.last_move_at - self.first_move_at)
        rate = (received / duration) if duration > 0.001 else 0.0
        return {
            "client": self.client,
            "closed": self.closed,
            "created": self.created,
            "channels": sorted(self.channels),
            "channel_states": {
                label: getattr(ch, "readyState", "?")
                for label, ch in self.channels.items()
            },
            "connection_state": getattr(self.pc, "connectionState", "?"),
            "messages": self.messages,
            "pings": self.pings,
            "pongs_sent": self.pongs_sent,
            "buttons": self.buttons,
            "button_state": self.button_state,
            "states": self.states,
            "move_received": received,
            "move_lost": lost,
            "move_max_seq": self.max_seq,
            "move_rate_hz": round(rate, 2),
            "last_message_age_s": (
                round(time.time() - self.last_message_at, 2)
                if self.last_message_at
                else None
            ),
        }

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if SESSIONS.get(self.client) is self:
            SESSIONS.pop(self.client, None)
        for channel in list(self.channels.values()):
            try:
                channel.close()
            except Exception:
                pass
        try:
            await self.pc.close()
        except Exception:
            pass


async def wait_for_ice(pc: RTCPeerConnection, timeout: float = 10.0) -> None:
    if pc.iceGatheringState == "complete":
        return
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def check(*_args) -> None:
        if pc.iceGatheringState == "complete" and not done.done():
            done.set_result(None)

    pc.on("icegatheringstatechange", check)
    check()
    try:
        await asyncio.wait_for(done, timeout)
    except asyncio.TimeoutError:
        print("[!] ICE gathering timed out; using candidates gathered so far")
    finally:
        try:
            pc.remove_listener("icegatheringstatechange", check)
        except Exception:
            pass


async def create_answer(client: str, offer_sdp: str, offer_type: str) -> dict:
    old = SESSIONS.pop(client, None)
    if old is not None:
        await old.close()

    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    session = Session(client, pc)
    SESSIONS[client] = session
    print(f"[+] {client}: new peer connection")
    for line in offer_sdp.splitlines():
        if line.startswith("a=candidate:"):
            print(f"[i] {client}: remote {line.strip()}")

    @pc.on("datachannel")
    def on_datachannel(channel) -> None:
        session.channels[channel.label] = channel
        print(f"[+] {client}: channel {channel.label} opened")

        @channel.on("message")
        def on_message(message, ch=channel) -> None:
            if isinstance(message, bytes):
                message = message.decode("utf-8", "replace")
            try:
                data = json.loads(message)
            except Exception:
                print(f"[!] {client}: non-JSON message on {ch.label}")
                return
            session.note(data, ch.label)
            kind = data.get("t")
            if kind == "ping":
                try:
                    ch.send(json.dumps({"t": "pong", "seq": data.get("seq"), "ts": data.get("ts")}))
                    session.pongs_sent += 1
                except Exception:
                    pass
            elif kind == "hello":
                try:
                    ch.send(json.dumps({"t": "hello-ack", "server": "spike"}))
                except Exception:
                    pass
            elif kind == "b":
                print(f"[i] {client}: button {data.get('b')} -> {bool(data.get('d'))}")
            elif kind == "test-end":
                print(f"[i] {client}: test end {data}")

        @channel.on("close")
        def on_close() -> None:
            print(f"[-] {client}: channel {channel.label} closed")

        if channel.label == "zynk-control":
            try:
                channel.send(
                    json.dumps(
                        {
                            "t": "hello",
                            "slot": 0,
                            "ar": 16 / 9,
                            "server": "spike",
                            "channels": ["zynk-move", "zynk-control", "zynk-state"],
                        }
                    )
                )
            except Exception:
                pass

    @pc.on("connectionstatechange")
    async def on_connectionstatechange() -> None:
        print(f"[i] {client}: connection {pc.connectionState}")
        if pc.connectionState in ("failed", "closed"):
            await session.close()

    await pc.setRemoteDescription(RTCSessionDescription(sdp=offer_sdp, type=offer_type))
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    await wait_for_ice(pc)
    return {"type": "answer", "sdp": pc.localDescription.sdp}


# --------------------------------------------------------------------- server


def token_ok(request: web.Request) -> bool:
    return request.query.get("t") == TOKEN


async def index_handler(request: web.Request) -> web.Response:
    path = os.path.join(BASE_DIR, "phone_test.html")
    with open(path, "r", encoding="utf-8") as handle:
        html = handle.read()
    return web.Response(text=html, content_type="text/html", headers=NO_CACHE)


async def health_handler(request: web.Request) -> web.Response:
    return web.json_response(
        {"ok": True, "clients": len(SESSIONS), "token_required": True}
    )


async def stats_handler(request: web.Request) -> web.Response:
    if not token_ok(request):
        return web.json_response({"error": "bad token"}, status=403)
    return web.json_response(
        {
            "ok": True,
            "now": time.time(),
            "clients": [session.as_dict() for session in list(SESSIONS.values())],
        }
    )


async def offer_handler(request: web.Request) -> web.Response:
    if not token_ok(request):
        return web.json_response({"error": "bad token"}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    sdp = data.get("sdp")
    offer_type = data.get("type", "offer")
    client = str(data.get("client") or "default")[:64]
    if not sdp or offer_type != "offer":
        return web.json_response({"error": "missing offer SDP"}, status=400)
    try:
        answer = await create_answer(client, sdp, offer_type)
    except Exception as exc:
        traceback.print_exc()
        return web.json_response({"error": str(exc)}, status=500)
    return web.json_response(answer)


async def favicon_handler(request: web.Request) -> web.Response:
    return web.Response(status=204)


def make_app() -> web.Application:
    app = web.Application(client_max_size=1024 * 1024)
    app.router.add_get("/", index_handler)
    app.router.add_get("/index.html", index_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/stats", stats_handler)
    app.router.add_post("/offer", offer_handler)
    app.router.add_get("/favicon.ico", favicon_handler)
    return app


def print_banner(ips: list[str], port: int, show_qr: bool, ascii_qr: bool) -> None:
    urls = [f"https://{ip}:{port}/?t={TOKEN}" for ip in ips] or [
        f"https://127.0.0.1:{port}/?t={TOKEN}"
    ]
    primary = urls[0]
    print("\n" + "=" * 68)
    print(" Zynk WebRTC phone test (Phase 2)")
    print("=" * 68)
    print(" Open on the phone (same Wi-Fi):")
    print(f"   {primary}")
    if len(urls) > 1:
        print(" Other addresses:")
        for url in urls[1:]:
            print(f"   {url}")
    print("\n Accept the self-signed certificate warning, then press Connect.")
    print(" The PC and phone must be on the same LAN. No STUN/TURN is used.")
    print("\n Test token:", TOKEN)
    print(" Server stats:")
    print(f"   https://{primary_ip(ips)}:{port}/stats?t={TOKEN}")
    print("=" * 68)
    if show_qr:
        qr_path = os.path.join(os.path.dirname(DATA_DIR), "phone_qr.png")
        try:
            qrcode.make(primary).save(qr_path)
            print(f" QR image: {qr_path}")
        except Exception as exc:
            print(f"[!] could not write QR image: {exc}")
        if ascii_qr:
            try:
                qr = qrcode.QRCode(border=1)
                qr.add_data(primary)
                qr.make(fit=True)
                qr.print_ascii(invert=True)
            except Exception as exc:
                print(f"[!] could not print ASCII QR: {exc}")
        print("=" * 68)


async def run(args) -> None:
    global TOKEN

    ips = local_ipv4_addresses()
    TOKEN = args.token or secrets.token_urlsafe(9)
    cert_path, key_path = ensure_cert(ips)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)

    runner = web.AppRunner(make_app())
    await runner.setup()
    site = web.TCPSite(runner, args.host, args.port, ssl_context=context)
    await site.start()
    print_banner(ips, args.port, not args.no_qr, args.ascii_qr)
    try:
        await asyncio.Event().wait()
    finally:
        await asyncio.gather(
            *(session.close() for session in list(SESSIONS.values())),
            return_exceptions=True,
        )
        await runner.cleanup()


def main() -> int:
    parser = argparse.ArgumentParser(description="Zynk phone-to-PC WebRTC spike")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--no-qr", action="store_true")
    parser.add_argument("--ascii-qr", action="store_true", help="also print the QR to the terminal")
    parser.add_argument("--token", default="", help="fixed token (for automation)")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\n[!] stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
