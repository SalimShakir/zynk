import asyncio
import atexit
import ctypes
import datetime
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import qrcode
import aiohttp
from aiohttp import web
import vgamepad as vg

# aiortc (WebRTC) is optional at import time so the app still runs without it;
# the WebRTC transport is enabled when the package is available.
try:
    from aiortc import RTCPeerConnection, RTCSessionDescription, RTCIceCandidate, RTCConfiguration
    from aiortc.sdp import candidate_from_sdp
    HAVE_AIOORTC = True
except Exception:
    HAVE_AIOORTC = False

if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# When frozen into a single .exe, bundled files live in a read-only temp folder.
# Keep generated files (TLS cert, QR images) in a writable per-user folder.
if getattr(sys, "frozen", False):
    RESOURCE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Zynk")
else:
    RESOURCE_DIR = BASE_DIR
    DATA_DIR = BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)


def _cert_has_required_names(cert):
    """Check expiry and that the SAN covers the current LAN/Tailscale addresses."""
    from cryptography import x509

    def utc(value):
        return value if value.tzinfo else value.replace(tzinfo=datetime.timezone.utc)

    now = datetime.datetime.now(datetime.timezone.utc)
    not_before = getattr(cert, "not_valid_before_utc", None) or utc(cert.not_valid_before)
    not_after = getattr(cert, "not_valid_after_utc", None) or utc(cert.not_valid_after)
    if not (not_before <= now <= not_after):
        return False
    wanted = {ip for ip in (get_local_ip(), get_tailscale_ip()) if ip and _usable_lan_ip(ip)}
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return False
    have_ips = {str(addr) for addr in san.get_values_for_type(x509.IPAddress)}
    have_dns = {name.lower() for name in san.get_values_for_type(x509.DNSName)}
    required_dns = {"mc-gyro.local", "localhost"}
    if not (required_dns <= have_dns and "127.0.0.1" in have_ips):
        return False
    return wanted <= have_ips


def ensure_ssl_cert(cert_file="cert.pem", key_file="key.pem", base_dir=None):
    """Return a usable HTTPS cert/key pair, regenerating it if missing or broken."""
    base_dir = base_dir or DATA_DIR
    cert_file = os.path.join(base_dir, cert_file)
    key_file = os.path.join(base_dir, key_file)
    if os.path.exists(cert_file) and os.path.exists(key_file):
        try:
            probe = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            probe.load_cert_chain(cert_file, key_file)
            from cryptography import x509

            with open(cert_file, "rb") as f:
                cert = x509.load_pem_x509_certificate(f.read())
            if _cert_has_required_names(cert):
                return cert_file, key_file
        except Exception:
            pass  # stale, mismatched, expired or corrupt: replace it below

    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    host = (socket.gethostname() or "pc").strip()
    dns_names = ["mc-gyro.local", "localhost", host]
    if host and not host.lower().endswith(".local"):
        dns_names.append(host + ".local")
    names = []
    seen = set()
    for name in dns_names:
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(x509.DNSName(name))
    names.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
    for ip in (get_local_ip(), get_tailscale_ip()):
        if not ip:
            continue
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if str(addr) not in seen:
            seen.add(str(addr))
            names.append(x509.IPAddress(addr))
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "mc-gyro.local")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .sign(key, hashes.SHA256())
    )
    with open(key_file, "wb") as f:
        f.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
    with open(cert_file, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    return cert_file, key_file


# ---------------------------------------------------------------- Win32 input
user32 = ctypes.windll.user32
PUL = ctypes.POINTER(ctypes.c_ulong)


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


_SCREEN_W = user32.GetSystemMetrics(0) or 1920
_SCREEN_H = user32.GetSystemMetrics(1) or 1080


def refresh_screen_size():
    global _SCREEN_W, _SCREEN_H
    _SCREEN_W = user32.GetSystemMetrics(0) or 1920
    _SCREEN_H = user32.GetSystemMetrics(1) or 1080
    return _SCREEN_W, _SCREEN_H


def move_mouse_raw(dx: int, dy: int):
    if dx == 0 and dy == 0:
        return
    extra = ctypes.c_ulong(0)
    ii_ = Input_I()
    ii_.mi = MouseInput(dx, dy, 0, 0x0001, 0, ctypes.pointer(extra))  # MOUSEEVENTF_MOVE
    send_input(INPUT_MOUSE, ii_)


def move_mouse_abs(nx: float, ny: float):
    """Move cursor to normalized primary-screen coordinates (0..1, 0..1)."""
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


def press_key(vk: int, down: bool):
    vk = int(vk) & 0xFF
    scan = user32.MapVirtualKeyW(vk, 0)  # real scan code -> works in games that ignore VK-only input
    flags = 0
    if vk in EXTENDED_KEYS:
        flags |= KEYEVENTF_EXTENDEDKEY
    if not down:
        flags |= KEYEVENTF_KEYUP
    user32.keybd_event(vk, scan, flags, 0)


def type_text(text: str):
    """Type arbitrary unicode text (works for normal apps; games usually ignore it)."""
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


# ------------------------------------------------------------------- Gamepad
B = vg.XUSB_BUTTON

MAX_PLAYERS = 4


class _PadSlot:
    """One virtual Xbox controller, owned by at most one phone at a time."""

    def __init__(self, index):
        self.index = index
        self.pad = None
        self.ws = None
        self.loop = None
        self.last_rumble = 0.0

    def ensure(self):
        """Create the virtual pad lazily, and route rumble to its phone."""
        if self.pad is not None:
            return self.pad
        pad = vg.VX360Gamepad()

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

BUTTON_MAP = {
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

_WEBRTC_PAD = None  # single virtual Xbox pad owned by the connected WebRTC phone


def _webrtc_pad():
    global _WEBRTC_PAD
    if _WEBRTC_PAD is None:
        _WEBRTC_PAD = vg.VX360Gamepad()
    return _WEBRTC_PAD


# ------------------------------------------------------------------- WebRTC transport
# Room-scoped signaling (mirrors api/signal.js on Vercel + Upstash; local,
# in-memory store used when the phone talks to zynk_server.py directly).
_WEBRTC_ROOM = os.environ.get("ZYNK_WEBRTC_ROOM") or os.urandom(16).hex()  # 128-bit room id
_WEBRTC_SIGNAL_URL = os.environ.get("ZYNK_SIGNAL_URL") or "https://zynk-drab.vercel.app"  # baked-in default
_WEBRTC_HTTP = None                                                         # aiohttp.ClientSession (remote signaling)

_WEBRTC = {
    "pc": None,
    "control": None,
    "input": None,
    "room": _WEBRTC_ROOM,
    "connected": False,
    "paused": False,
    "coop": False,
    "held": set(),      # (kind, identifier) for outstanding button presses
    "watchdog": {},     # (kind, identifier) -> asyncio timer handle (250 ms release)
    "rem_x": 0.0,
    "rem_y": 0.0,
    "rem_wx": 0.0,
    "rem_wy": 0.0,
}

_SIGNAL_STORE = {}   # key -> (payload_json, expiry_monotonic)
_SIGNAL_PIN_STORE = {}  # pin -> (room, expiry_monotonic)
_WEBRTC_TASKS = []   # background tasks started with the app

# A PIN lives for the whole Zynk session. Redis gets a 24h safety cap only so an
# unclean kill can never leave a PIN behind forever; it is explicitly deleted on
# a clean shutdown. Only SDP offer/answer/candidate values use a 60s TTL.
_PIN_TTL_SECONDS = 24 * 60 * 60
_PIN_LOCK = threading.Lock()
_REGISTERED_PIN = None
_PIN_DELETE_DONE = False
_SHUTDOWN_HOOKS_INSTALLED = False


def _signal_endpoint():
    return (_WEBRTC_SIGNAL_URL or "").rstrip("/") + "/api/signal"


def _signal_request(method, url, payload=None, timeout=8):
    """Small blocking REST helper for PIN registration/cleanup at startup/exit."""
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        status = exc.code
        raw = exc.read()
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        body = {}
    return status, body


def register_pairing_pin(pin=None):
    """Register this session's PIN -> room once; retry only on a 409 collision."""
    global PAIRING_PIN, _REGISTERED_PIN
    if not _WEBRTC_SIGNAL_URL:
        return PAIRING_PIN
    session_pin = str(pin or PAIRING_PIN or new_pin())
    while True:
        try:
            status, body = _signal_request(
                "POST", _signal_endpoint(), {"pin": session_pin, "room": _WEBRTC_ROOM}
            )
        except Exception as exc:
            print(f"[pairing] PIN registration failed: {exc}", flush=True)
            return PAIRING_PIN
        if status == 409:
            session_pin = new_pin()
            PAIRING_PIN = session_pin
            print(f"[pairing] PIN collision, retrying with {session_pin}", flush=True)
            continue
        if 200 <= status < 300:
            PAIRING_PIN = session_pin
            _REGISTERED_PIN = session_pin
            print(f"[pairing] PIN {session_pin} registered for this session", flush=True)
            return session_pin
        print(f"[pairing] PIN registration HTTP {status}: {body}", flush=True)
        return PAIRING_PIN


def _delete_pairing_pin(pin):
    if not pin or not _WEBRTC_SIGNAL_URL:
        return
    url = (
        _signal_endpoint()
        + "?pin=" + urllib.parse.quote(str(pin))
        + "&room=" + urllib.parse.quote(str(_WEBRTC_ROOM))
    )
    try:
        status, _ = _signal_request("DELETE", url, timeout=5)
        print(f"[pairing] PIN {pin} deleted (HTTP {status})", flush=True)
    except Exception as exc:
        print(f"[pairing] PIN delete failed: {exc}", flush=True)


def unregister_pairing_pin():
    """Send exactly one DELETE for the active PIN (safe to call from several hooks)."""
    global _PIN_DELETE_DONE
    with _PIN_LOCK:
        if _PIN_DELETE_DONE:
            return
        _PIN_DELETE_DONE = True
        pin = _REGISTERED_PIN or PAIRING_PIN
    _delete_pairing_pin(pin)


def rotate_pairing_pin():
    """Explicit New PIN action: remove the old mapping, register the new one once."""
    global _REGISTERED_PIN
    with _PIN_LOCK:
        old_pin = _REGISTERED_PIN
        _REGISTERED_PIN = None
    _delete_pairing_pin(old_pin)
    candidate = new_pin()
    set_pairing_pin(candidate)
    return register_pairing_pin(candidate)


def _install_shutdown_hooks():
    global _SHUTDOWN_HOOKS_INSTALLED
    with _PIN_LOCK:
        if _SHUTDOWN_HOOKS_INSTALLED:
            return
        _SHUTDOWN_HOOKS_INSTALLED = True
    atexit.register(unregister_pairing_pin)

    def _on_signal(signum, _frame):
        unregister_pairing_pin()
        if signum == getattr(signal, "SIGINT", None):
            raise KeyboardInterrupt
        raise SystemExit(128 + int(signum))

    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _on_signal)
        except Exception:
            pass


def _signal_key(room, mtype):
    return "signal:" + str(room) + ":" + str(mtype)


async def _signal_put(key, value, ttl=60):
    _SIGNAL_STORE[key] = (json.dumps(value), time.monotonic() + ttl)


async def _signal_get_del(key):
    entry = _SIGNAL_STORE.pop(key, None)
    if entry is None:
        return None
    payload, expiry = entry
    if time.monotonic() > expiry:
        return None
    try:
        return json.loads(payload)
    except Exception:
        return payload


async def _signal_push(key, value, ttl=60):
    now = time.monotonic()
    items = _SIGNAL_STORE.get(key)
    if not isinstance(items, list):
        items = []
    items = [item for item in items if item[1] >= now]
    items.append((json.dumps(value), now + ttl))
    _SIGNAL_STORE[key] = items


async def _signal_pop(key):
    items = _SIGNAL_STORE.get(key)
    if not isinstance(items, list):
        return None
    now = time.monotonic()
    while items:
        payload, expiry = items.pop(0)
        if expiry >= now:
            if not items:
                _SIGNAL_STORE.pop(key, None)
            try:
                return json.loads(payload)
            except Exception:
                return payload
    _SIGNAL_STORE.pop(key, None)
    return None


async def _signal_sweep():
    while True:
        await asyncio.sleep(5)
        now = time.monotonic()
        for key in list(_SIGNAL_STORE.keys()):
            val = _SIGNAL_STORE[key]
            if isinstance(val, list):
                kept = [item for item in val if item[1] >= now]
                if kept:
                    _SIGNAL_STORE[key] = kept
                else:
                    del _SIGNAL_STORE[key]
            elif val[1] < now:
                del _SIGNAL_STORE[key]


# 250 ms button-release watchdog: a press that is never explicitly released is
# let go automatically so a dropped phone can never leave a key/button held.
def _webrtc_watchdog_schedule(key):
    loop = asyncio.get_running_loop()
    old = _WEBRTC["watchdog"].pop(key, None)
    if old is not None:
        try:
            old.cancel()
        except Exception:
            pass

    async def _release():
        _WEBRTC["watchdog"].pop(key, None)
        _WEBRTC["held"].discard(key)
        try:
            kind, ident = key
            if kind == "mb":
                mouse_button(ident, False)
            elif kind == "key":
                press_key(int(ident), False)
            elif kind == "b":
                set_pad_button(_webrtc_pad(), ident, False)
                _webrtc_pad().update()
        except Exception:
            pass
        print("[webrtc] release watchdog fired", key, flush=True)

    _WEBRTC["watchdog"][key] = loop.call_later(0.25, lambda: asyncio.ensure_future(_release()))


def _webrtc_watchdog_clear(key):
    h = _WEBRTC["watchdog"].pop(key, None)
    if h is not None:
        try:
            h.cancel()
        except Exception:
            pass


async def _webrtc_release_all():
    for key in list(_WEBRTC["held"]):
        _webrtc_watchdog_clear(key)
        kind, ident = key
        try:
            if kind == "mb":
                mouse_button(ident, False)
            elif kind == "key":
                press_key(int(ident), False)
            elif kind == "b":
                set_pad_button(_webrtc_pad(), ident, False)
                _webrtc_pad().update()
        except Exception:
            pass
    _WEBRTC["held"].clear()
    pen_injector.release(0.5, 0.5)
    try:
        _webrtc_pad().reset()
    except Exception:
        pass


async def _webrtc_send(obj):
    ch = _WEBRTC["control"]
    if ch is not None and getattr(ch, "readyState", None) == "open":
        try:
            ch.send(json.dumps(obj))
        except Exception:
            pass


async def _webrtc_signal_candidate(payload):
    if payload is None:
        return
    # Phone and PC exchange ICE candidates through the signaling store so both
    # sides can complete trickle ICE over REST.
    key = _signal_key(_WEBRTC["room"], "candidate:pc")
    await _signal_push(key, payload, 60)
    if _WEBRTC_HTTP and _WEBRTC_SIGNAL_URL:
        try:
            await _WEBRTC_HTTP.post(
                _WEBRTC_SIGNAL_URL.rstrip("/") + "/api/signal",
                json={"room": _WEBRTC["room"], "type": "candidate", "from": "pc", "data": payload},
            )
        except Exception:
            pass


async def _webrtc_handle_message(data):
    """Route one incoming WebRTC data-channel message to the virtual input."""
    t = data.get("t")
    if t == "ping":
        await _webrtc_send({"t": "pong", "ts": data.get("ts", 0)})
        return
    if t == "cfg":
        _WEBRTC["coop"] = bool(data.get("coop", False))
        print("[webrtc] co-op", _WEBRTC["coop"], flush=True)
        return
    if t == "p":
        _WEBRTC["paused"] = bool(data.get("p", False))
        if _WEBRTC["paused"]:
            await _webrtc_release_all()
        return
    if t == "r":
        await _webrtc_release_all()
        _WEBRTC["paused"] = False
        _WEBRTC["rem_x"] = _WEBRTC["rem_y"] = _WEBRTC["rem_wx"] = _WEBRTC["rem_wy"] = 0.0
        return
    if _WEBRTC["paused"]:
        return
    if _WEBRTC["coop"] and t in ("m", "mb", "w", "key", "combo", "txt", "pen", "k"):
        return

    if t == "m":
        _WEBRTC["rem_x"] += float(data.get("dx", 0))
        _WEBRTC["rem_y"] += float(data.get("dy", 0))
        ix, iy = int(_WEBRTC["rem_x"]), int(_WEBRTC["rem_y"])
        _WEBRTC["rem_x"] -= ix
        _WEBRTC["rem_y"] -= iy
        if ix or iy:
            move_mouse_raw(ix, iy)
        return
    if t == "s":
        pad = _webrtc_pad()
        pad.left_joystick(x_value=_stick(data["x"]), y_value=_stick(-data["y"]))
        pad.update()
        return
    if t == "rs":
        pad = _webrtc_pad()
        pad.right_joystick(x_value=_stick(data["x"]), y_value=_stick(-data["y"]))
        pad.update()
        return
    if t == "ax":
        name = data.get("a")
        v = float(data.get("v", 0.0))
        pad = _webrtc_pad()
        if name == "throttle":
            pad.right_trigger(value=int(max(0.0, min(1.0, v)) * 255))
        elif name == "brake":
            pad.left_trigger(value=int(max(0.0, min(1.0, v)) * 255))
        elif name == "steer":
            pad.left_joystick(x_value=_stick(max(-1.0, min(1.0, v))), y_value=0)
        pad.update()
        return
    if t == "w":
        _WEBRTC["rem_wy"] += float(data.get("dy", 0)) * 120.0
        _WEBRTC["rem_wx"] += float(data.get("dx", 0)) * 120.0
        iy, ix = int(_WEBRTC["rem_wy"]), int(_WEBRTC["rem_wx"])
        _WEBRTC["rem_wy"] -= iy
        _WEBRTC["rem_wx"] -= ix
        ctrl = bool(data.get("c"))
        if ctrl and iy:
            press_key(VK_CONTROL, True)
        if iy:
            mouse_wheel(iy)
        if ctrl and iy:
            press_key(VK_CONTROL, False)
        if ix:
            mouse_wheel(ix, horizontal=True)
        return
    if t == "combo":
        vks = [int(v) for v in data.get("vks", [])]
        for vk in vks:
            press_key(vk, True)
        await asyncio.sleep(0.015)
        for vk in reversed(vks):
            press_key(vk, False)
        return
    if t == "txt":
        type_text(str(data.get("s", ""))[:2000])
        return
    if t == "pen":
        nx = float(data.get("x", 0.5))
        ny = float(data.get("y", 0.5))
        down = bool(data.get("d", False))
        used = pen_injector.send(
            nx, ny,
            float(data.get("p", 0.5)),
            int(data.get("tx", 0)),
            int(data.get("ty", 0)),
            down,
            int(data.get("btn", 0)),
            bool(data.get("hover", False)),
        )
        if not used:
            move_mouse_abs(nx, ny)
        return
    if t == "macro":
        steps = data.get("steps")
        if isinstance(steps, list):
            asyncio.ensure_future(execute_macro(steps, _webrtc_pad(), allow_pointer=not _WEBRTC["coop"]))
        return

    if t in ("b", "mb", "key"):
        down = bool(data.get("d", False))
        ident = data.get("b", data.get("vk"))
        key = (t, str(ident))
        if down:
            if t == "b":
                set_pad_button(_webrtc_pad(), ident, True)
                _webrtc_pad().update()
            elif t == "mb":
                mouse_button(ident, True)
            else:
                press_key(int(ident), True)
            _WEBRTC["held"].add(key)
            _webrtc_watchdog_schedule(key)
        else:
            _webrtc_watchdog_clear(key)
            if t == "b":
                set_pad_button(_webrtc_pad(), ident, False)
                _webrtc_pad().update()
            elif t == "mb":
                mouse_button(ident, False)
            else:
                press_key(int(ident), False)
            _WEBRTC["held"].discard(key)
        return


async def _webrtc_handle_offer(sdp_s):
    """Phone offered: answer and return the local answer SDP."""
    old_pc = _WEBRTC.get("pc")
    if old_pc is not None:
        _WEBRTC["pc"] = None
        _WEBRTC["control"] = None
        _WEBRTC["input"] = None
        _WEBRTC["connected"] = False
        try:
            await old_pc.close()
        except Exception:
            pass
    pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=[]))
    _WEBRTC["pc"] = pc

    @pc.on("datachannel")
    def on_datachannel(channel):
        if channel.label == "zynk-control":
            _WEBRTC["control"] = channel
        elif channel.label == "zynk-input":
            _WEBRTC["input"] = channel
        channel.on("open", lambda ch=channel: _webrtc_on_channel_open(ch))
        channel.on("message", lambda msg, ch=channel: asyncio.ensure_future(_webrtc_on_channel_message(ch, msg)))
        channel.on("close", lambda ch=channel: _webrtc_on_channel_close(ch))

    @pc.on("iceconnectionstatechange")
    def on_ice_state():
        st = pc.iceConnectionState
        _WEBRTC["connected"] = st in ("connected", "completed")
        print("[webrtc] ICE", st, flush=True)

    @pc.on("icecandidate")
    def on_candidate(event):
        cand = event.candidate
        if cand is None or not cand.candidate:
            return
        payload = {
            "candidate": cand.candidate,
            "sdpMid": cand.sdpMid,
            "sdpMLineIndex": cand.sdpMLineIndex,
            "usernameFragment": cand.usernameFragment,
        }
        asyncio.ensure_future(_webrtc_signal_candidate(payload))

    await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp_s, type="offer"))
    answer = await pc.createAnswer()
    await pc.setLocalDescription(answer)
    return pc.localDescription.sdp


def _webrtc_on_channel_open(ch):
    print("[webrtc] data channel open:", ch.label, flush=True)


def _webrtc_on_channel_close(ch):
    if _WEBRTC["control"] is ch:
        _WEBRTC["control"] = None
    if _WEBRTC["input"] is ch:
        _WEBRTC["input"] = None


async def _webrtc_on_channel_message(ch, msg):
    try:
        data = json.loads(msg) if isinstance(msg, str) else json.loads(bytes(msg))
    except Exception:
        return
    await _webrtc_handle_message(data)


async def _webrtc_remote_poller():
    """Poll the remote (Vercel + Upstash) signaling API for our room's offer/answer/candidates."""
    base = _WEBRTC_SIGNAL_URL.rstrip("/")
    room = _WEBRTC["room"]
    while True:
        await asyncio.sleep(0.7)
        try:
            async with _WEBRTC_HTTP.get(base + "/api/signal?room=" + room + "&type=offer") as resp:
                if resp.status == 200:
                    offer = await resp.json()
                    if offer and offer.get("data") and offer["data"].get("sdp"):
                        sdp = await _webrtc_handle_offer(offer["data"]["sdp"])
                        await _WEBRTC_HTTP.post(
                            base + "/api/signal",
                            json={"room": room, "type": "answer", "data": {"sdp": sdp, "type": "answer"}},
                        )
            for _ in range(16):
                async with _WEBRTC_HTTP.get(base + "/api/signal?room=" + room + "&type=candidate&from=phone") as resp:
                    if resp.status != 200:
                        break
                    cand = await resp.json()
                    c = cand.get("data") if isinstance(cand, dict) else None
                    if isinstance(c, dict) and c.get("candidate") and _WEBRTC["pc"]:
                        cand_str = str(c["candidate"]).strip()
                        if cand_str.startswith("candidate:"):
                            cand_str = cand_str[len("candidate:"):]
                        if cand_str:
                            ice_cand = candidate_from_sdp(cand_str)
                            ice_cand.sdpMid = c.get("sdpMid")
                            ice_cand.sdpMLineIndex = c.get("sdpMLineIndex")
                            await _WEBRTC["pc"].addIceCandidate(ice_cand)
        except Exception as exc:
            print("[webrtc] poller error:", exc, flush=True)


# ------------------------------------------------------------------- Local signaling endpoint (aiohttp)
# Same semantics as api/signal.js but backed by the in-memory store above, so
# a phone on the same LAN can pair with zynk_server.py without Vercel/Upstash.


async def api_signal_handler(request):
    if request.method == "DELETE":
        pin = request.rel_url.query.get("pin")
        room = request.rel_url.query.get("room")
        if not pin or not re.match(r"^\d{6}$", str(pin)):
            return web.json_response({"error": "PIN must be 6 digits"}, status=400)
        pin = str(pin)
        mapped = _SIGNAL_PIN_STORE.get(pin)
        if mapped and (not room or mapped[0] == str(room)):
            _SIGNAL_PIN_STORE.pop(pin, None)
        return web.json_response({"status": "deleted"})

    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        room = body.get("room")
        pin = body.get("pin")
        mtype = body.get("type")
        data = body.get("data")

        # PC registers its 6-digit PIN -> room mapping for the whole session.
        if pin and re.match(r"^\d{6}$", str(pin)) and mtype is None and data is None and room:
            pin = str(pin)
            room = str(room)
            now = time.monotonic()
            existing = _SIGNAL_PIN_STORE.get(pin)
            if existing and existing[1] > now and existing[0] != room:
                return web.json_response({"error": "PIN already in use"}, status=409)
            _SIGNAL_PIN_STORE[pin] = (room, now + _PIN_TTL_SECONDS)
            return web.json_response({"status": "registered", "room": room})

        if mtype not in ("offer", "answer", "candidate") or data is None:
            return web.json_response({"error": "missing type or data"}, status=400)

        target = room
        if pin:
            pin = str(pin)
            mapped = _SIGNAL_PIN_STORE.get(pin)
            if mapped and time.monotonic() < mapped[1]:
                target = mapped[0]
            elif not target:
                return web.json_response({"error": "PIN not found or expired"}, status=400)
        if not target:
            return web.json_response({"error": "missing room or PIN"}, status=400)

        if mtype == "candidate":
            cfrom = body.get("from")
            suffix = f"candidate:{cfrom}" if cfrom in ("phone", "pc") else "candidate"
            await _signal_push(_signal_key(target, suffix), {"data": data, "from": cfrom}, 60)
        else:
            await _signal_put(_signal_key(target, mtype), {"data": data}, 60)
            # Local phone↔PC pairing: answer a locally posted offer right away.
            if mtype == "offer" and HAVE_AIOORTC:
                asyncio.ensure_future(_answer_local_offer(target, data.get("sdp")))
        return web.json_response({"status": "ok"})

    # GET ?room=...&type=  or  ?pin=...&type=   (one-shot consume)
    room = request.rel_url.query.get("room")
    pin = request.rel_url.query.get("pin")
    mtype = request.rel_url.query.get("type")
    cfrom = request.rel_url.query.get("from")
    target = room
    if not target and pin:
        mapped = _SIGNAL_PIN_STORE.get(str(pin))
        if mapped and time.monotonic() < mapped[1]:
            target = mapped[0]
    if not target or mtype not in ("offer", "answer", "candidate"):
        return web.json_response({"error": "missing room/pin or invalid type"}, status=400)
    if mtype == "candidate":
        suffix = f"candidate:{cfrom}" if cfrom in ("phone", "pc") else "candidate"
        payload = await _signal_pop(_signal_key(target, suffix))
    else:
        payload = await _signal_get_del(_signal_key(target, mtype))
    if payload is None:
        return web.json_response({"error": "signal data not found"}, status=404)
    return web.json_response(payload)


async def _answer_local_offer(room, sdp_s):
    try:
        answer_sdp = await _webrtc_handle_offer(sdp_s)
        await _signal_put(_signal_key(room, "answer"), {"data": {"sdp": answer_sdp, "type": "answer"}}, 60)
    except Exception as exc:
        print("[webrtc] local answer failed:", exc, flush=True)


async def service_worker_handler(request):
    path = os.path.join(RESOURCE_DIR, "web", "service-worker.js")
    if not os.path.exists(path):
        path = os.path.join(BASE_DIR, "web", "service-worker.js")
    return web.FileResponse(
        path,
        headers={**NO_CACHE, "Content-Type": "application/javascript", "Service-Worker-Allowed": "/"},
    )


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


# ------------------------------------------------------------------- Web app
NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}


async def index_handler(request):
    return web.FileResponse(os.path.join(RESOURCE_DIR, "index.html"), headers=NO_CACHE)


async def manifest_handler(request):
    return web.FileResponse(os.path.join(RESOURCE_DIR, "manifest.json"), headers={**NO_CACHE, "Content-Type": "application/manifest+json"})


async def qr_handler(request):
    path = os.path.join(DATA_DIR, "qr.png")
    if not os.path.exists(path):
        try:
            build_pairing(PAIRING_PIN)
        except Exception:
            pass
    return web.FileResponse(path, headers=NO_CACHE)


async def jsqr_handler(request):
    return web.FileResponse(os.path.join(RESOURCE_DIR, "jsqr.min.js"))


async def qr_page_handler(request):
    ip = get_local_ip()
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
        ".url{color:#8a93a6;font-size:13px}"
        "</style></head>"
        "<body><div class='card'>"
        "<div class='brand'><img src='/icons/icon-192.png' alt='Zynk'><span>Zynk</span></div>"
        "<img class='qr' src='/qr.png' alt='QR'>"
        f"<div class='pin'>{PAIRING_PIN}</div>"
        f"<div class='url'>https://{ip}:8000</div>"
        "</div></body></html>"
    )
    return web.Response(text=html, content_type="text/html", headers=NO_CACHE)


_STATUS_CB = None


def new_pin():
    return f"{secrets.randbelow(1000000):06d}"


def set_pairing_pin(pin):
    global PAIRING_PIN
    PAIRING_PIN = pin


def phone_count():
    """How many phones currently own a virtual pad slot."""
    return sum(1 for slot in _SLOTS if slot.ws is not None)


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
    """Give this connection the first free virtual pad, or None if all 4 are used."""
    for slot in _SLOTS:
        if slot.ws is None:
            slot.ws = ws
            slot.loop = loop
            slot.ensure()
            return slot
    return None


def _release_slot(slot):
    slot.ws = None
    slot.loop = None
    slot.reset()


async def ws_handler(request):
    pin = request.rel_url.query.get("pin")
    if pin != PAIRING_PIN:
        return web.Response(status=403, text="Invalid pairing PIN")
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    try:
        sock = request.transport.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass
    slot = _acquire_slot(ws, asyncio.get_running_loop())
    if slot is None:
        try:
            await ws.send_str(json.dumps({"t": "hello", "full": True}))
        except Exception:
            pass
        await ws.close()
        print("[!] Connection rejected: all 4 player slots are in use")
        return ws

    pad = slot.ensure()
    _notify_status()
    sw, sh = refresh_screen_size()
    try:
        await ws.send_str(json.dumps({
            "t": "hello",
            "ar": round(sw / max(1, sh), 4),
            "slot": slot.index,
            "slots": MAX_PLAYERS,
        }))
    except Exception:
        pass
    print(f"[+] Phone connected (player {slot.index + 1}).")

    rem_x = rem_y = 0.0
    rem_wy = rem_wx = 0.0
    paused = False
    coop = False
    held_keys = set()
    held_mouse = set()
    last_pen_x = 0.5
    last_pen_y = 0.5
    macro_task = None

    def release_everything():
        for vk in list(held_keys):
            press_key(vk, False)
        for b in list(held_mouse):
            mouse_button(b, False)
        held_keys.clear()
        held_mouse.clear()
        pen_injector.release(last_pen_x, last_pen_y)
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

    try:
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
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

                if paused:
                    continue

                if coop and t in ("m", "mb", "w", "key", "combo", "txt", "pen", "k"):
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
                    type_text(str(data.get("s", ""))[:2000])

                elif t == "k":  # legacy
                    if data.get("k") == "ESC":
                        press_key(VK_ESCAPE, False)
                        press_key(VK_ESCAPE, True)
                        press_key(VK_ESCAPE, False)
            except Exception as e:  # never let one bad message drop the connection
                print(f"[!] bad message ignored: {e!r}")
    finally:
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


def make_app():
    app = web.Application()
    app.router.add_get("/", index_handler)
    app.router.add_get("/index.html", index_handler)
    app.router.add_get("/manifest.json", manifest_handler)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/qr.png", qr_handler)
    app.router.add_get("/qr", qr_page_handler)
    app.router.add_get("/jsqr.min.js", jsqr_handler)
    app.router.add_get("/api/signal", api_signal_handler)
    app.router.add_post("/api/signal", api_signal_handler)
    app.router.add_delete("/api/signal", api_signal_handler)
    app.router.add_get("/service-worker.js", service_worker_handler)
    icons = os.path.join(RESOURCE_DIR, "icons")
    if os.path.isdir(icons):
        app.router.add_static("/icons/", icons)

    async def _on_startup(app):
        global _WEBRTC_HTTP
        _WEBRTC_HTTP = aiohttp.ClientSession()
        _WEBRTC_TASKS.append(asyncio.ensure_future(_signal_sweep()))
        if _WEBRTC_SIGNAL_URL and HAVE_AIOORTC:
            _WEBRTC_TASKS.append(asyncio.ensure_future(_webrtc_remote_poller()))
        # The PIN was registered once by start_background()/main(); no timer
        # refreshes it. It stays valid until the app sends its shutdown DELETE.
        print("[webrtc] room:", _WEBRTC_ROOM, flush=True)
        if _WEBRTC_SIGNAL_URL:
            print("[webrtc] signaling:", _WEBRTC_SIGNAL_URL, "phone link:", _WEBRTC_SIGNAL_URL.rstrip("/") + "/#room=" + _WEBRTC_ROOM, flush=True)
        else:
            print("[webrtc] local link: https://<pc-ip>:8000/?room=" + _WEBRTC_ROOM, flush=True)

    async def _on_cleanup(app):
        global _WEBRTC_HTTP
        for task in _WEBRTC_TASKS:
            task.cancel()
        _WEBRTC_TASKS.clear()
        if _WEBRTC_HTTP is not None:
            try:
                await _WEBRTC_HTTP.close()
            except Exception:
                pass
            _WEBRTC_HTTP = None

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app


def _save_qr(qr, path):
    """Write a QR image atomically so a phone never fetches a half-written file."""
    tmp = path + ".tmp"
    qr.make_image(fill_color="black", back_color="white").save(tmp)
    os.replace(tmp, path)


def build_pairing(pairing_pin):
    """Build URL/QR data for a PIN and save the QR images to DATA_DIR."""
    ip = get_local_ip()
    local_ok = _usable_lan_ip(ip)
    url = f"https://{ip}:8000"
    pair_url = f"{url}/?pin={pairing_pin}"

    # Optional remote (Tailscale) address, works outside the local network
    ts_ip = get_tailscale_ip()
    remote_url = f"https://{ts_ip}:8000" if ts_ip else None
    remote_pair_url = f"{remote_url}/?pin={pairing_pin}" if remote_url else None
    remote_status = "online" if ts_ip else ("offline" if _tailscale_exe() else "missing")

    signal_base = _WEBRTC_SIGNAL_URL or url
    signal_link = (signal_base.rstrip("/") + "/#room=" + _WEBRTC_ROOM) if _WEBRTC_SIGNAL_URL else None

    # QR code images for easy sharing (includes PIN for one-scan pairing)
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(pair_url)
    qr.make(fit=True)
    qr_path = os.path.join(DATA_DIR, "qr.png")
    _save_qr(qr, qr_path)

    # Vercel PWA room QR: the primary scan target whenever signaling is configured.
    qr_signal = None
    qr_signal_path = None
    if signal_link:
        qr_signal = qrcode.QRCode(version=1, box_size=10, border=4)
        qr_signal.add_data(signal_link)
        qr_signal.make(fit=True)
        qr_signal_path = os.path.join(DATA_DIR, "qr_signal.png")
        _save_qr(qr_signal, qr_signal_path)
    elif os.path.exists(os.path.join(DATA_DIR, "qr_signal.png")):
        try:
            os.remove(os.path.join(DATA_DIR, "qr_signal.png"))
        except OSError:
            pass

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
        "local_ok": local_ok,
        "url": url,
        "pair_url": pair_url,
        "remote_url": remote_url,
        "remote_pair_url": remote_pair_url,
        "remote_status": remote_status,
        "webrtc_room": _WEBRTC_ROOM,
        "signal_url": signal_base,
        "signal_link": signal_link,
        "qr_path": qr_path,
        "qr_signal_path": qr_signal_path,
        "qr_remote_path": qr_remote_path,
        "qr": qr,
        "qr_signal": qr_signal,
        "qr_remote": qr_remote,
    }


def print_pairing_info(pairing_pin):
    """Print local + remote (Tailscale) URLs and QR codes to the console."""
    info = build_pairing(pairing_pin)
    qr = info["qr"]
    qr_remote = info["qr_remote"]
    url = info["url"]
    remote_url = info["remote_url"]

    print("\n==========================================")
    if not info["local_ok"]:
        print(" [!] No Wi-Fi / LAN address found - connect this PC to the same")
        print("     Wi-Fi as your phone, then press New PIN in the app.")
    print(f" Open on phone (local Wi-Fi): {url}")
    print(f" Pairing PIN: {pairing_pin}")
    if info.get("signal_link"):
        print(f" WebRTC room link (Vercel PWA): {info['signal_link']}")
    elif info.get("local_ok"):
        print(f" WebRTC room link (local Wi-Fi): https://{info['ip']}:8000/?room={_WEBRTC_ROOM}  (accept the self-signed cert once)")
    print("\n [ LOCAL Wi-Fi QR ]  scan for instant pairing")
    qr.print_ascii()
    if remote_url:
        print(f"\n Open on phone (remote/Tailscale): {remote_url}")
        print(" [ REMOTE / TAILSCALE QR ]  same PIN, works from anywhere")
        qr_remote.print_ascii()
    else:
        print("\n Remote/Tailscale: not detected (install Tailscale and log in")
        print(" to also get a remote QR code here).")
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


async def _serve_forever(ssl_ctx, ready):
    global _SERVER_STOP_EVENT
    app = make_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", 8000, ssl_context=ssl_ctx)
    _SERVER_STOP_EVENT = asyncio.Event()
    await site.start()
    ready.set()
    try:
        await _SERVER_STOP_EVENT.wait()
    finally:
        await runner.cleanup()


def start_background(pairing_pin=None):
    """Start the HTTPS server on a background thread. Returns after it is listening."""
    global _SERVER_THREAD, _SERVER_LOOP, _SERVER_ERROR
    if _SERVER_THREAD is not None and _SERVER_THREAD.is_alive():
        return True
    if pairing_pin is not None:
        set_pairing_pin(pairing_pin)

    _install_shutdown_hooks()
    register_pairing_pin()

    cert_file, key_file = ensure_ssl_cert()
    ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ssl_ctx.load_cert_chain(cert_file, key_file)

    ready = threading.Event()
    _SERVER_ERROR = None

    def run():
        global _SERVER_LOOP
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _SERVER_LOOP = loop
        try:
            loop.run_until_complete(_serve_forever(ssl_ctx, ready))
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


def main():
    global PAIRING_PIN
    _install_shutdown_hooks()
    cert_file, key_file = ensure_ssl_cert()
    ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ssl_ctx.load_cert_chain(cert_file, key_file)

    PAIRING_PIN = new_pin()
    register_pairing_pin(PAIRING_PIN)
    print_pairing_info(PAIRING_PIN)
    web.run_app(make_app(), host="0.0.0.0", port=8000, ssl_context=ssl_ctx, print=None)


if __name__ == "__main__":
    main()
