"""Backend window management for the feature plane (M4.2).

Seven actions, and nothing else:

    windows.list      normal app windows, with opaque ids
    windows.active    the window that is in the foreground right now
    windows.minimize  minimise one window
    windows.restore   restore one window
    windows.focus     bring one window to the foreground
    windows.close     ask one window to close
    windows.maximize  maximise one window

Every one of them needs the `pc` capability, and every one of them runs on
the feature executor - never on the event loop, never on the input path.

The hard rules this module is built around:

  * **The phone never names an HWND.** A window handle is a recycled kernel
    value: the window that owned it an hour ago may be gone, and the OS may
    have handed the same value to an unrelated window. A phone that cached
    a handle and sent it back later could close somebody else's window.
    So the server hands out an opaque id (`w7`), keeps the handle in its own
    table, and re-validates it before every single operation.
  * **The id is short-lived and the table is bounded.** An id expires after
    two minutes and the table never holds more than a few hundred entries.
  * **Nothing is forced.** Closing a window is a `WM_CLOSE` *request*: the
    application decides whether to comply, and gets to ask about unsaved
    work. The server never terminates a process and never elevates.
  * **Windows may say no.** A window owned by an elevated process cannot be
    messaged (UIPI), and a background process may not steal the foreground
    (the foreground lock). Both are reported as a refusal, never worked
    around by synthesising input: the input path is outside the capability
    model, so using it here would route around the very grant that
    authorises the action.

Everything here is a plain Win32 call through `ctypes`. There is no
dependency to install, no helper process, no polling and no background
thread: the only work happens when a phone asks for something.
"""

from __future__ import annotations

import ctypes
import json
import os
import secrets
import sys
import threading
import time

from .capabilities import CAP_PC
from .errors import (
    ERR_REFUSED,
    ERR_STALE_TARGET,
    ERR_UNAVAILABLE,
    FeatureError,
)

# How long an opaque id stays valid. Two minutes is long enough for a
# phone to list the windows and tap one, and short enough that a stale
# id cannot outlive the session it was issued in.
DEFAULT_ID_TTL = 120.0

# How many ids may be outstanding at once. The table is a cache, not a
# database: a phone that lists repeatedly must not make it grow forever.
DEFAULT_MAX_IDS = 256

# How many top-level windows the backend may look at in one scan.
MAX_SCAN_WINDOWS = 200

# How many windows one list may contain.
MAX_LIST_WINDOWS = 60

# The byte budget for one list payload. The M4.1 validator refuses
# anything over 4096 bytes; this budget leaves room for the wrapper and
# keeps the answer small whatever the titles happen to be.
MAX_LIST_BYTES = 3000

# The longest title and the longest process name in one entry.
MAX_TITLE_CHARS = 96
MAX_PROC_CHARS = 48

# The action ids. They are fixed strings: the phone picks one and sends
# the opaque id as an argument.
ACTION_LIST = "windows.list"
ACTION_ACTIVE = "windows.active"
ACTION_MINIMIZE = "windows.minimize"
ACTION_RESTORE = "windows.restore"
ACTION_FOCUS = "windows.focus"
ACTION_CLOSE = "windows.close"
ACTION_MAXIMIZE = "windows.maximize"

ACTION_IDS = (
    ACTION_LIST,
    ACTION_ACTIVE,
    ACTION_MINIMIZE,
    ACTION_RESTORE,
    ACTION_FOCUS,
    ACTION_CLOSE,
    ACTION_MAXIMIZE,
)

# The ShowWindow commands.
SW_MAXIMIZE = 3
SW_MINIMIZE = 6
SW_RESTORE = 9

# Background shell/helper windows that are not apps a person manages from
# the phone. They are only hidden from the list; no process is touched.
NOISE_PROCESSES = frozenset({
    "textinputhost.exe",
    "searchhost.exe",
    "searchapp.exe",
    "searchui.exe",
    "startmenuexperiencehost.exe",
    "shellexperiencehost.exe",
    "shellhost.exe",
    "lockapp.exe",
    "settings.exe",
    "systemsettings.exe",
    "widgets.exe",
    "widgetservice.exe",
    "sihost.exe",
    "dwm.exe",
    "taskhostw.exe",
})
NOISE_CLASSES = frozenset({
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "ForegroundStaging",
    "Windows.UI.Core.CoreWindow",
    "IME",
    "MSCTFIME UI",
})
NOISE_TITLES = frozenset({
    "program manager",
    "windows input experience",
    "default ime",
    "msctfime ui",
    "settings",
})

# The window message used to ask an application to close.
WM_CLOSE = 0x0010

# The extended window style bit that marks a tool window (a palette, a
# tooltip, a helper popup). Those are not windows a person would want to
# manage from a phone.
WS_EX_TOOLWINDOW = 0x00000080

# The access right needed to read a process's image name. It is granted
# to a normal user for their own processes and for most others; when it
# is not, the name is simply left out.
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# The longest path buffer for QueryFullProcessImageNameW.
MAX_PATH_CHARS = 260

# The id argument schema. The value is an opaque id the server issued -
# never a handle, never a process id, never a path.
_ID_ARG = {"id": (str, 1, 32)}

# The marker for "use the platform's own backend". It is a sentinel and
# not None, because None means something else: no backend at all, which
# is how the unavailable path is exercised.
DEFAULT_BACKEND = object()


class WindowInfo:
    """One window, as the backend sees it.

    The handle is server-side only. It never leaves this module.
    """

    __slots__ = ("hwnd", "pid", "tid", "class_name", "title", "proc",
                 "minimized")

    def __init__(self, hwnd, pid, tid, class_name, title="", proc="",
                 minimized=False):
        self.hwnd = int(hwnd)
        self.pid = int(pid)
        self.tid = int(tid)
        self.class_name = str(class_name or "")
        self.title = str(title or "")
        self.proc = str(proc or "")
        self.minimized = bool(minimized)

    def __repr__(self):
        return f"<WindowInfo pid={self.pid} class={self.class_name!r}>"


class WindowTarget:
    """What the server remembers about one issued id."""

    __slots__ = ("hwnd", "pid", "tid", "class_name", "issued_at")

    def __init__(self, hwnd, pid, tid, class_name, issued_at):
        self.hwnd = int(hwnd)
        self.pid = int(pid)
        self.tid = int(tid)
        self.class_name = str(class_name or "")
        self.issued_at = float(issued_at)


def _clean_text(value, limit):
    """A short, printable string. Control characters are dropped."""
    if not value:
        return ""
    text = "".join(
        char for char in str(value)
        if char >= " " or char in ("\t",)
    ).strip()
    if len(text) > limit:
        text = text[:limit]
    return text


def _encoded_size(value):
    """How many bytes one value takes on the wire."""
    try:
        return len(
            json.dumps(value, separators=(",", ":"), ensure_ascii=False)
            .encode("utf-8")
        )
    except Exception:
        return 0


def _is_noise_window(info):
    """True for shell/helper/background windows not worth listing."""
    title = (info.title or "").strip()
    if not title:
        return True
    proc = os.path.basename(str(info.proc or "")).strip().lower()
    if proc in NOISE_PROCESSES:
        return True
    if str(info.class_name or "") in NOISE_CLASSES:
        return True
    if title.casefold() in NOISE_TITLES:
        return True
    return False


class Win32Backend:
    """The real window API, through ctypes. Windows only.

    The class is only ever constructed on Windows; everywhere else the
    service reports the actions as unavailable.
    """

    def __init__(self):
        from ctypes import wintypes

        self._wintypes = wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._user32 = user32
        self._kernel32 = kernel32

        # An HWND is a pointer. Without an explicit restype, ctypes
        # truncates the returned handle to 32 bits, which mangles every
        # window whose handle does not fit in the low half of the address
        # space of a 64-bit process.
        for name in (
            "GetForegroundWindow",
            "GetAncestor",
            "BringWindowToTop",
            "SetActiveWindow",
        ):
            function = getattr(user32, name, None)
            if function is not None:
                function.restype = wintypes.HWND

        hwnd = wintypes.HWND
        user32.EnumWindows.argtypes = [
            ctypes.WINFUNCTYPE(wintypes.BOOL, hwnd, wintypes.LPARAM),
            wintypes.LPARAM,
        ]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindow.argtypes = [hwnd]
        user32.IsWindowVisible.argtypes = [hwnd]
        user32.GetWindowTextLengthW.argtypes = [hwnd]
        user32.GetWindowTextW.argtypes = [hwnd, wintypes.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.argtypes = [hwnd, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowThreadProcessId.argtypes = [
            hwnd, ctypes.POINTER(wintypes.DWORD),
        ]
        user32.IsIconic.argtypes = [hwnd]
        user32.ShowWindow.argtypes = [hwnd, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [hwnd]
        user32.BringWindowToTop.argtypes = [hwnd]
        user32.SetActiveWindow.argtypes = [hwnd]
        user32.AttachThreadInput.argtypes = [
            wintypes.DWORD, wintypes.DWORD, wintypes.BOOL,
        ]
        user32.PostMessageW.argtypes = [
            hwnd, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
        ]

        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        # The extended style is read with GetWindowLongPtrW on 64-bit
        # Windows and GetWindowLongW on 32-bit Windows.
        self._get_ex_style = getattr(user32, "GetWindowLongPtrW", None)
        if self._get_ex_style is None:
            self._get_ex_style = getattr(user32, "GetWindowLongW", None)
        if self._get_ex_style is not None:
            self._get_ex_style.argtypes = [hwnd, ctypes.c_int]
            self._get_ex_style.restype = ctypes.c_ssize_t

        self._enum_proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL, hwnd, wintypes.LPARAM
        )

        user32.IsZoomed.argtypes = [hwnd]
        user32.IsZoomed.restype = wintypes.BOOL

        # DWM cloaking marks UWP/Settings/helper windows that exist in the
        # window tree but are not on the desktop. Best effort: no DWM, no
        # filter.
        self._dwm_get_attr = None
        try:
            dwmapi = ctypes.windll.dwmapi
            fn = dwmapi.DwmGetWindowAttribute
            fn.argtypes = [
                hwnd, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ]
            fn.restype = ctypes.c_long
            self._dwm_get_attr = fn
        except Exception:
            self._dwm_get_attr = None

    # -- reading ---------------------------------------------------------
    def enumerate(self, limit=MAX_SCAN_WINDOWS):
        """The open, usable top-level windows."""
        found = []

        def _collect(window, _lparam):
            # A callback must never raise: ctypes would print the
            # exception and abort the whole enumeration.
            try:
                info = self._describe(window)
            except Exception:
                return True
            if info is not None and not _is_noise_window(info):
                found.append(info)
                if len(found) >= limit:
                    return False
            return True

        callback = self._enum_proc(_collect)
        try:
            self._user32.EnumWindows(callback, 0)
        except Exception:
            return found
        return found

    def foreground(self):
        """The window that has the foreground, or None."""
        try:
            window = self._user32.GetForegroundWindow()
        except Exception:
            return None
        if not window:
            return None
        try:
            info = self._describe(window)
        except Exception:
            return None
        if info is None or _is_noise_window(info):
            return None
        return info

    def describe(self, window):
        """What the OS says about one window right now, or None."""
        return self._describe(window)

    def is_minimized(self, window):
        """True when the window is currently minimised."""
        try:
            return bool(self._user32.IsIconic(window))
        except Exception:
            return False

    def is_maximized(self, window):
        """True when the window is currently maximised."""
        try:
            return bool(self._user32.IsZoomed(window))
        except Exception:
            return False

    def is_window(self, window):
        """True when the handle still refers to a window."""
        try:
            return bool(self._user32.IsWindow(window))
        except Exception:
            return False

    # -- acting ----------------------------------------------------------
    def show(self, window, command):
        """Minimise or restore a window."""
        try:
            self._user32.ShowWindow(window, int(command))
        except Exception:
            return False
        return True

    def set_foreground(self, window):
        """Try to bring a window to the foreground.

        The foreground lock refuses a background process, so the usual
        workaround is used: attach this thread's input queue to the
        foreground window's queue, ask for the foreground, detach again.
        It needs no elevation. When it still fails the answer is no.
        """
        user32 = self._user32
        try:
            if user32.SetForegroundWindow(window):
                return True
            current = user32.GetForegroundWindow()
            if not current:
                return False
            target_tid = user32.GetWindowThreadProcessId(current, None)
            own_tid = kernel32.GetCurrentThreadId()
            if not target_tid or target_tid == own_tid:
                return False
            attached = bool(user32.AttachThreadInput(own_tid, target_tid, True))
            try:
                user32.BringWindowToTop(window)
                user32.SetForegroundWindow(window)
                user32.SetActiveWindow(window)
            finally:
                if attached:
                    user32.AttachThreadInput(own_tid, target_tid, False)
            return user32.GetForegroundWindow() == window
        except Exception:
            return False

    def post_close(self, window):
        """Ask a window to close.

        `WM_CLOSE` is a request: the application may show a "save your
        work?" prompt and refuse. Nothing is forced and no process is
        ever terminated. The call fails when Windows blocks the message,
        which is what happens for a window owned by an elevated process.
        """
        try:
            return bool(self._user32.PostMessageW(window, WM_CLOSE, 0, 0))
        except Exception:
            return False

    # -- internals -------------------------------------------------------
    def _describe(self, window):
        """One window's details, or None when it is not a usable window."""
        if not window:
            return None
        user32 = self._user32
        try:
            if not user32.IsWindowVisible(window):
                return None
            if self._is_tool_window(window):
                return None
            if self._is_cloaked(window):
                return None
            pid = ctypes.c_ulong(0)
            tid = user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
            if not tid:
                return None
            class_buffer = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(window, class_buffer, 256)
            title = self._title(window)
            proc = self._process_name(int(pid.value))
            minimized = bool(user32.IsIconic(window))
        except Exception:
            return None
        return WindowInfo(
            int(window),
            int(pid.value),
            int(tid),
            class_buffer.value,
            title,
            proc,
            minimized,
        )

    def _is_cloaked(self, window):
        """True for DWM-cloaked UWP/background windows."""
        getter = self._dwm_get_attr
        if getter is None:
            return False
        try:
            cloaked = ctypes.c_int(0)
            hr = getter(
                window, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked),
            )
            return hr == 0 and cloaked.value != 0
        except Exception:
            return False

    def _is_tool_window(self, window):
        """True for the small helper windows apps keep around."""
        getter = self._get_ex_style
        if getter is None:
            return False
        try:
            style = int(getter(window, -20))     # GWL_EXSTYLE
        except Exception:
            return False
        return bool(style & WS_EX_TOOLWINDOW)

    def _title(self, window):
        """The window's caption, or an empty string."""
        try:
            length = int(self._user32.GetWindowTextLengthW(window))
        except Exception:
            return ""
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        try:
            written = int(
                self._user32.GetWindowTextW(window, buffer, length + 1)
            )
        except Exception:
            return ""
        if written <= 0:
            return ""
        return buffer.value

    def _process_name(self, pid):
        """The executable name behind a process id, or an empty string.

        Best effort: a process this user may not query simply has no
        name in the answer.
        """
        if not pid:
            return ""
        try:
            handle = self._kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
        except Exception:
            return ""
        if not handle:
            return ""
        try:
            size = self._wintypes.DWORD(MAX_PATH_CHARS)
            buffer = ctypes.create_unicode_buffer(MAX_PATH_CHARS)
            ok = self._kernel32.QueryFullProcessImageNameW(
                handle, 0, buffer, ctypes.byref(size)
            )
            if not ok:
                return ""
            return os.path.basename(buffer.value)
        except Exception:
            return ""
        finally:
            try:
                self._kernel32.CloseHandle(handle)
            except Exception:
                pass


class WindowTable:
    """The server-side table behind the opaque window ids.

    An id is issued once and never reused: the counter only ever goes up,
    so an id means exactly one window for the life of the table, even if
    the operating system recycles the handle underneath it.

    The ids also carry a random prefix, so an id from a previous run of
    the server can never name a window in this one. Without it, a phone
    that still held an old id from before a restart could hit a different
    window that happened to get the same number.
    """

    def __init__(self, ttl=DEFAULT_ID_TTL, max_entries=DEFAULT_MAX_IDS,
                 clock=time.monotonic, prefix=None):
        self._lock = threading.RLock()
        self._ttl = float(ttl)
        self._max = int(max_entries)
        self._clock = clock
        self._prefix = (
            secrets.token_hex(2) if prefix is None else str(prefix)
        )
        self._entries = {}          # id -> WindowTarget
        self._counter = 0

    def issue(self, hwnd, pid, tid, class_name):
        """The id for one window, minting a new one when needed."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            existing = self._find(hwnd, pid, tid, class_name)
            if existing is not None:
                # The same window keeps the id it already has: a second
                # list must not invalidate the id a phone is holding.
                target = self._entries[existing]
                target.issued_at = now
                return existing
            if len(self._entries) >= self._max:
                self._evict_oldest()
            self._counter += 1
            window_id = "w%s%d" % (self._prefix, self._counter)
            self._entries[window_id] = WindowTarget(
                hwnd, pid, tid, class_name, now
            )
            return window_id

    def resolve(self, window_id):
        """The target behind an id, or None when it is unknown or old."""
        if not isinstance(window_id, str) or not window_id:
            return None
        with self._lock:
            now = self._clock()
            target = self._entries.get(window_id)
            if target is None:
                return None
            if now - target.issued_at >= self._ttl:
                self._entries.pop(window_id, None)
                return None
            return target

    def forget(self, window_id):
        """Drop one id."""
        with self._lock:
            return self._entries.pop(window_id, None) is not None

    @property
    def count(self):
        """How many ids are outstanding."""
        with self._lock:
            return len(self._entries)

    # -- internals -------------------------------------------------------
    def _find(self, hwnd, pid, tid, class_name):
        """The id of a window we already know, or None."""
        for window_id, target in self._entries.items():
            if (
                target.hwnd == int(hwnd)
                and target.pid == int(pid)
                and target.tid == int(tid)
                and target.class_name == str(class_name or "")
            ):
                return window_id
        return None

    def _prune(self, now):
        """Drop the expired ids. The caller holds the lock."""
        stale = [
            window_id
            for window_id, target in self._entries.items()
            if now - target.issued_at >= self._ttl
        ]
        for window_id in stale:
            self._entries.pop(window_id, None)

    def _evict_oldest(self):
        """Make room for one more id. The caller holds the lock."""
        if not self._entries:
            return
        oldest = min(
            self._entries.items(), key=lambda item: item[1].issued_at
        )[0]
        self._entries.pop(oldest, None)


class WindowService:
    """The window actions.

    The backend is injectable so the actions can be tested without a
    desktop; the real one is the Win32 API.
    """

    def __init__(self, backend=DEFAULT_BACKEND, table=None):
        self._backend = (
            _default_backend() if backend is DEFAULT_BACKEND else backend
        )
        self._table = table if table is not None else WindowTable()

    @property
    def backend(self):
        """The backend in use (None when the platform has none)."""
        return self._backend

    @property
    def table(self):
        """The opaque id table."""
        return self._table

    # -- queries ---------------------------------------------------------
    def handle_list(self, args):
        """The open, usable windows, with an opaque id for each."""
        backend = self._require_backend()
        entries = []
        truncated = False
        # The wrapper costs a little room of its own. It is measured with
        # the widest count and the longest flag it can ever carry, so the
        # budget below is an upper bound on the encoded answer.
        used = _encoded_size({
            "windows": [],
            "count": MAX_LIST_WINDOWS,
            "truncated": False,
        })
        scanned = backend.enumerate(MAX_SCAN_WINDOWS)
        active_hwnd = None
        try:
            foreground = backend.foreground()
        except Exception:
            foreground = None
        if foreground is not None:
            active_hwnd = foreground.hwnd
        if len(scanned) >= MAX_SCAN_WINDOWS:
            truncated = True
        for info in scanned:
            if _is_noise_window(info):
                continue
            if len(entries) >= MAX_LIST_WINDOWS:
                truncated = True
                break
            entry = self._entry(info, active=info.hwnd == active_hwnd)
            size = _encoded_size(entry) + 1
            if used + size > MAX_LIST_BYTES:
                truncated = True
                break
            used += size
            entries.append(entry)
        return {
            "windows": entries,
            "count": len(entries),
            "truncated": truncated,
        }

    def handle_active(self, args):
        """The window in the foreground, or null when there is none."""
        backend = self._require_backend()
        info = backend.foreground()
        if info is None or _is_noise_window(info):
            return {"window": None}
        return {"window": self._entry(info, active=True)}

    # -- actions ---------------------------------------------------------
    def handle_minimize(self, args):
        """Minimise one window."""
        backend = self._require_backend()
        target = self._target(args)
        backend.show(target.hwnd, SW_MINIMIZE)
        if not backend.is_minimized(target.hwnd):
            raise FeatureError(
                "the window did not minimise", ERR_REFUSED
            )
        return {"id": args["id"], "minimized": True}

    def handle_restore(self, args):
        """Restore one window."""
        backend = self._require_backend()
        target = self._target(args)
        backend.show(target.hwnd, SW_RESTORE)
        if backend.is_minimized(target.hwnd):
            raise FeatureError(
                "the window did not restore", ERR_REFUSED
            )
        return {"id": args["id"], "minimized": False}

    def handle_focus(self, args):
        """Bring one window to the foreground."""
        backend = self._require_backend()
        target = self._target(args)
        if backend.is_minimized(target.hwnd):
            backend.show(target.hwnd, SW_RESTORE)
        if not backend.set_foreground(target.hwnd):
            # The foreground lock said no. There is no workaround that
            # does not mean synthesising input, and the input path is not
            # part of the capability model.
            raise FeatureError(
                "windows refused the focus request", ERR_REFUSED
            )
        return {"id": args["id"], "focused": True}

    def handle_close(self, args):
        """Ask one window to close."""
        backend = self._require_backend()
        target = self._target(args)
        if not backend.post_close(target.hwnd):
            # Windows blocked the message: the window belongs to an
            # elevated process, or it is already gone.
            raise FeatureError(
                "windows refused the close request", ERR_REFUSED
            )
        return {"id": args["id"], "close_requested": True}

    def handle_maximize(self, args):
        """Maximise one window."""
        backend = self._require_backend()
        target = self._target(args)
        backend.show(target.hwnd, SW_MAXIMIZE)
        if not backend.is_maximized(target.hwnd):
            raise FeatureError(
                "the window did not maximise", ERR_REFUSED
            )
        return {"id": args["id"], "maximized": True}

    # -- internals -------------------------------------------------------
    def _require_backend(self):
        """The backend, or a refusal when the platform has none."""
        if self._backend is None:
            raise FeatureError(
                "window management is not available here", ERR_UNAVAILABLE
            )
        return self._backend

    def _entry(self, info, active=False):
        """The phone-facing description of one window."""
        window_id = self._table.issue(
            info.hwnd, info.pid, info.tid, info.class_name
        )
        return {
            "id": window_id,
            "title": _clean_text(info.title, MAX_TITLE_CHARS),
            "proc": _clean_text(info.proc, MAX_PROC_CHARS),
            "minimized": bool(info.minimized),
            "active": bool(active),
        }

    def _target(self, args):
        """Resolve an id to a window that is still the same window.

        Every operation goes through here. The handle is checked against
        the operating system again, because a handle is a recycled value:
        the window it named may be gone, and the same value may now
        belong to an unrelated window in another process.
        """
        window_id = args.get("id")
        target = self._table.resolve(window_id)
        if target is None:
            raise FeatureError(
                "the window id is unknown or has expired", ERR_STALE_TARGET
            )
        backend = self._require_backend()
        current = backend.describe(target.hwnd)
        if current is None:
            raise FeatureError(
                "the window is gone", ERR_STALE_TARGET
            )
        if (
            current.pid != target.pid
            or current.tid != target.tid
            or current.class_name != target.class_name
        ):
            raise FeatureError(
                "the window handle now belongs to another window",
                ERR_STALE_TARGET,
            )
        return target


def _default_backend():
    """The real backend on Windows, None everywhere else."""
    if sys.platform != "win32":
        return None
    try:
        return Win32Backend()
    except Exception as exc:
        # The actions then report themselves as unavailable. The reason
        # is printed once, at startup, because a silent "unavailable" is
        # impossible to diagnose.
        print(f"[!] window management is unavailable: {exc!r}")
        return None


def register(service, backend=DEFAULT_BACKEND, table=None):
    """Register the window actions on `service`.

    Returns the `WindowService` behind them. Registration fills the
    registry and nothing else: no thread is started, no timer is armed
    and no window is touched until a phone asks.
    """
    windows = WindowService(backend=backend, table=table)
    # A second registration (a restart in the same process) replaces the
    # first, so the live handlers always belong to the live service.
    for action_id in ACTION_IDS:
        service.unregister(action_id)
    service.register(ACTION_LIST, windows.handle_list, cap=CAP_PC)
    service.register(ACTION_ACTIVE, windows.handle_active, cap=CAP_PC)
    service.register(
        ACTION_MINIMIZE, windows.handle_minimize, cap=CAP_PC,
        args=_ID_ARG,
    )
    service.register(
        ACTION_RESTORE, windows.handle_restore, cap=CAP_PC,
        args=_ID_ARG,
    )
    service.register(
        ACTION_FOCUS, windows.handle_focus, cap=CAP_PC, args=_ID_ARG,
    )
    service.register(
        ACTION_CLOSE, windows.handle_close, cap=CAP_PC, args=_ID_ARG,
    )
    service.register(
        ACTION_MAXIMIZE, windows.handle_maximize, cap=CAP_PC, args=_ID_ARG,
    )
    return windows
