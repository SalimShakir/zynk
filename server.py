import asyncio
import ctypes
import datetime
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
from aiohttp import web

try:
    import vgamepad as vg
except Exception:  # macOS has no vgamepad build; Linux may miss uinput
    vg = None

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
    """Writable per-user folder for the TLS cert and generated QR images."""
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    elif IS_MACOS:
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "Zynk")


# When frozen into a single .exe, bundled files live in a read-only temp folder.
# Keep generated files (TLS cert, QR images) in a writable per-user folder.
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
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return False
    have_ips = {str(addr) for addr in san.get_values_for_type(x509.IPAddress)}
    have_dns = {name.lower() for name in san.get_values_for_type(x509.DNSName)}
    required_dns = {"mc-gyro.local", "localhost", get_local_hostname()}
    if not (required_dns <= have_dns and "127.0.0.1" in have_ips):
        return False
    # The LAN/Tailscale IPs are deliberately NOT required here: a changed IP must
    # not regenerate the cert (that would re-trigger the browser warning on every
    # phone). Phones that use the stable .local name keep working.
    return True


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
    local_host = get_local_hostname()
    dns_names = ["mc-gyro.local", "localhost", local_host, host]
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
        .not_valid_after(now + datetime.timedelta(days=3650))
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
    hostname = get_local_hostname()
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
        f"<div class='pin'>{PAIRING_PIN}</div>"
        f"<div class='url'>https://{hostname}:8000</div>"
        f"<div class='fallback'>Fallback IP: https://{ip}:8000</div>"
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
    slot.reset()


# If a phone sends nothing at all (not even its 1 s keep-alive ping) for this
# long, the link is dead: release every held input so nothing can stay stuck.
WATCHDOG_TIMEOUT = 5.0


async def ws_handler(request):
    pin = request.rel_url.query.get("pin")
    if not secrets.compare_digest(str(pin or ""), str(PAIRING_PIN or "")):
        return web.Response(status=403, text="Invalid pairing PIN")
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    try:
        sock = request.transport.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except Exception:
        pass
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
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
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

                if coop and t in ("m", "mb", "mouse_down", "mouse_up", "double_click", "w", "key", "combo", "txt", "pen", "k"):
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

                elif t == "k":  # legacy
                    if data.get("k") == "ESC":
                        press_key(VK_ESCAPE, False)
                        press_key(VK_ESCAPE, True)
                        press_key(VK_ESCAPE, False)
            except Exception as e:  # never let one bad message drop the connection
                print(f"[!] bad message ignored: {e!r}")
    finally:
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


def make_app():
    app = web.Application()
    app.router.add_get("/", index_handler)
    app.router.add_get("/index.html", index_handler)
    app.router.add_get("/manifest.json", manifest_handler)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/qr.png", qr_handler)
    app.router.add_get("/qr", qr_page_handler)
    app.router.add_get("/jsqr.min.js", jsqr_handler)
    icons = os.path.join(RESOURCE_DIR, "icons")
    if os.path.isdir(icons):
        app.router.add_static("/icons/", icons)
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
    hostname = get_local_hostname()
    url = f"https://{hostname}:8000"
    pair_url = f"{url}/?pin={pairing_pin}"
    fallback_url = f"https://{ip}:8000"
    fallback_pair_url = f"{fallback_url}/?pin={pairing_pin}"

    # Optional remote (Tailscale) address, works outside the local network
    ts_ip = get_tailscale_ip()
    remote_url = f"https://{ts_ip}:8000" if ts_ip else None
    remote_pair_url = f"{remote_url}/?pin={pairing_pin}" if remote_url else None
    remote_status = "online" if ts_ip else ("offline" if _tailscale_exe() else "missing")

    # QR code images for easy sharing (includes PIN for one-scan pairing)
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(pair_url)
    qr.make(fit=True)
    qr_path = os.path.join(DATA_DIR, "qr.png")
    _save_qr(qr, qr_path)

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
    """Print local + remote (Tailscale) URLs and QR codes to the console."""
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
    cert_file, key_file = ensure_ssl_cert()
    ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ssl_ctx.load_cert_chain(cert_file, key_file)

    PAIRING_PIN = new_pin()
    print_pairing_info(PAIRING_PIN)
    web.run_app(make_app(), host="0.0.0.0", port=8000, ssl_context=ssl_ctx, print=None)


if __name__ == "__main__":
    main()
