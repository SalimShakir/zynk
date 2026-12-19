"""Audio controls for the feature plane (M4).

Actions:

    audio.volume_get   current master volume 0..100 + mute
    audio.volume_set   absolute master volume 0..100
    audio.mute_set     master mute on/off
    audio.apps_list    per-app audio sessions (pid, name, volume, muted)
    audio.app_volume_set set one app's volume 0..100
    media.transport    play / pause / next / prev / stop

Volume, mute and per-app volume work by default (no capability grant).
Nothing runs on the event loop: blocking COM calls go through
`_Apartment()` on the feature executor, initializing/cleaning COM on the
pooled thread for every call.

The phone never names a program, a path or a command line. Per-app targets
are opaque server-issued ids, re-validated before every operation, exactly
like the window ids in `features/windows.py`.
"""

from __future__ import annotations

import ctypes
import secrets
import sys
import threading
import time

if sys.platform == "win32":
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_ulong),
            ("Data2", ctypes.c_ushort),
            ("Data3", ctypes.c_ushort),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    def _make_guid(text):
        ole32 = ctypes.windll.ole32
        ole32.CLSIDFromString.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(_GUID)]
        ole32.CLSIDFromString.restype = ctypes.c_long
        value = _GUID()
        hr = ole32.CLSIDFromString(str(text), ctypes.byref(value))
        if hr != 0:
            raise OSError(f"CLSIDFromString({text!r}) hr={hr & 0xFFFFFFFF:#x}")
        return value

    _COINIT_APARTMENTTHREADED = 0x0
    _RPC_E_CHANGED_MODE = 0x80010106

    class _Apartment:
        """Per-call COM init for the pooled feature executor threads.

        Every COM entry point pairs CoInitializeEx with CoUninitialize;
        a thread that someone else already put in another apartment is
        tolerated and left alone (mirrors server.py's _Apartment).
        """

        def __enter__(self):
            ole32 = ctypes.windll.ole32
            ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            ole32.CoInitializeEx.restype = ctypes.c_long
            hr = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED) & 0xFFFFFFFF
            self._uninit = hr in (0, 1)          # S_OK / S_FALSE
            if not self._uninit and hr != _RPC_E_CHANGED_MODE:
                raise OSError(f"CoInitializeEx hr={hr:#x}")
            if self._uninit:
                ole32.CoUninitialize.argtypes = []
                ole32.CoUninitialize.restype = None
            return self

        def __exit__(self, *exc):
            if getattr(self, "_uninit", False):
                try:
                    ctypes.windll.ole32.CoUninitialize()
                except Exception:
                    pass
            return False

from .errors import ERR_REFUSED, ERR_STALE_TARGET, ERR_UNAVAILABLE, FeatureError

DEFAULT_ID_TTL = 120.0
DEFAULT_MAX_IDS = 256

ACTION_VOLUME_GET = "audio.volume_get"
ACTION_VOLUME_SET = "audio.volume_set"
ACTION_MUTE_SET = "audio.mute_set"
ACTION_APPS_LIST = "audio.apps_list"
ACTION_APP_VOLUME_SET = "audio.app_volume_set"
ACTION_MEDIA_TRANSPORT = "media.transport"

ACTION_IDS = (
    ACTION_VOLUME_GET,
    ACTION_VOLUME_SET,
    ACTION_MUTE_SET,
    ACTION_APPS_LIST,
    ACTION_APP_VOLUME_SET,
    ACTION_MEDIA_TRANSPORT,
)

VOLUME_ARG = {"level": (int, 0, 100)}
MUTE_ARG = {"muted": bool}
TRANSPORT_ARG = {"cmd": (str, 1, 16)}

MEDIA_CMDS = ("play", "pause", "next", "prev", "stop")

# Legacy media key virtual keys (already used by the input path).
VK_MEDIA_NEXT = 0xB0
VK_MEDIA_PREV = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB2
VK_MEDIA_STOP = 0xB3


class AudioTarget:
    """What the server remembers about one issued app id."""

    __slots__ = ("pid", "proc", "issued_at")

    def __init__(self, pid, proc, issued_at):
        self.pid = int(pid)
        self.proc = str(proc or "")
        self.issued_at = float(issued_at)


class AudioTable:
    """Server-side table behind opaque app ids.

    An id is issued once and never reused; the counter only ever goes up,
    so an id means exactly one session for the life of the table even if
    the OS recycles the process underneath it.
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
        self._entries = {}   # id -> AudioTarget
        self._counter = 0

    def issue(self, pid, proc):
        """The id for one app session, minting a new one when needed."""
        with self._lock:
            now = self._clock()
            self._prune(now)
            existing = self._find(pid, proc)
            if existing is not None:
                target = self._entries[existing]
                target.issued_at = now
                return existing
            if len(self._entries) >= self._max:
                self._evict_oldest()
            self._counter += 1
            app_id = "a%s%d" % (self._prefix, self._counter)
            self._entries[app_id] = AudioTarget(pid, proc, now)
            return app_id

    def resolve(self, app_id):
        """The target behind an id, or None when unknown or old."""
        if not isinstance(app_id, str) or not app_id:
            return None
        with self._lock:
            now = self._clock()
            target = self._entries.get(app_id)
            if target is None:
                return None
            if now - target.issued_at >= self._ttl:
                self._entries.pop(app_id, None)
                return None
            return target

    @property
    def count(self):
        with self._lock:
            return len(self._entries)

    def _find(self, pid, proc):
        for app_id, target in self._entries.items():
            if target.pid == int(pid) and target.proc == str(proc or ""):
                return app_id
        return None

    def _prune(self, now):
        stale = [
            app_id
            for app_id, target in self._entries.items()
            if now - target.issued_at >= self._ttl
        ]
        for app_id in stale:
            self._entries.pop(app_id, None)

    def _evict_oldest(self):
        if not self._entries:
            return
        oldest = min(
            self._entries.items(), key=lambda item: item[1].issued_at
        )[0]
        self._entries.pop(oldest, None)


def _clamp_pct(value):
    """Clamp an incoming volume percent to 0..100, or None when invalid."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return max(0, min(100, n))


class AudioService:
    """The audio actions: master volume, mute, per-app sessions, media.

    The backend is injectable; on Windows it is the real Win32 COM API,
    everywhere else every action reports `unavailable`.
    """

    def __init__(self, backend=None, table=None):
        self._backend = _default_backend() if backend is None else backend
        self._table = table if table is not None else AudioTable()

    @property
    def backend(self):
        return self._backend

    @property
    def table(self):
        return self._table

    # -- queries ---------------------------------------------------------
    def handle_volume_get(self, args):
        backend = self._require_backend()
        level, muted = backend.master_volume()
        return {"level": level, "muted": bool(muted)}

    def handle_volume_set(self, args):
        backend = self._require_backend()
        level = _clamp_pct(args["level"])
        if level is None:
            raise FeatureError("bad volume level", ERR_REFUSED)
        ok = backend.set_master_volume(level)
        if not ok:
            raise FeatureError("audio refused the volume set", ERR_REFUSED)
        return {"level": level}

    def handle_mute_set(self, args):
        backend = self._require_backend()
        muted = bool(args["muted"])
        ok = backend.set_master_mute(muted)
        if not ok:
            raise FeatureError("audio refused the mute set", ERR_REFUSED)
        return {"muted": muted}

    def handle_apps_list(self, args):
        backend = self._require_backend()
        sessions = backend.apps()
        entries = []
        for pid, proc, level, muted in sessions:
            app_id = self._table.issue(pid, proc)
            entries.append({
                "id": app_id,
                "proc": proc[:48],
                "level": level,
                "muted": bool(muted),
            })
        return {"apps": entries, "count": len(entries)}

    def handle_app_volume_set(self, args):
        backend = self._require_backend()
        target = self._target(args)
        level = _clamp_pct(args["level"])
        if level is None:
            raise FeatureError("bad volume level", ERR_REFUSED)
        ok = backend.set_app_volume(target.pid, level)
        if not ok:
            raise FeatureError("audio refused the app volume set", ERR_REFUSED)
        return {"id": args["id"], "level": level}

    def handle_media_transport(self, args):
        backend = self._require_backend()
        cmd = str(args["cmd"]).lower()
        if cmd not in MEDIA_CMDS:
            raise FeatureError("unknown media command", ERR_REFUSED)
        ok = backend.media_key(cmd)
        if not ok:
            raise FeatureError("audio refused the media key", ERR_REFUSED)
        return {"cmd": cmd}

    # -- internals -------------------------------------------------------
    def _require_backend(self):
        if self._backend is None:
            raise FeatureError(
                "audio control is not available here", ERR_UNAVAILABLE
            )
        return self._backend

    def _target(self, args):
        app_id = args.get("id")
        target = self._table.resolve(app_id)
        if target is None:
            raise FeatureError(
                "the app id is unknown or has expired", ERR_STALE_TARGET
            )
        backend = self._require_backend()
        if not backend.session_exists(target.pid):
            raise FeatureError("the app session is gone", ERR_STALE_TARGET)
        return target


class Win32AudioBackend:
    """Real Windows audio through COM: IAudioEndpointVolume and
    IAudioSessionManager2. Nothing else, no dependencies."""

    def __init__(self):
        self._wintypes = wintypes
        ole32 = ctypes.windll.ole32
        self._ole32 = ole32
        ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.c_uint,
            ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
        ]
        ole32.CoCreateInstance.restype = ctypes.c_long

        self._CLSID_MMDeviceEnumerator = _make_guid(
            "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
        )
        self._IID_IMMDeviceEnumerator = _make_guid(
            "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
        )
        self._IID_IMMDevice = _make_guid(
            "{D666063F-1587-4E43-81F1-B948E807363F}"
        )
        self._IID_IAudioEndpointVolume = _make_guid(
            "{5CDF2C82-841E-4546-9722-0CF74078229A}"
        )
        self._IID_IAudioSessionManager2 = _make_guid(
            "{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}"
        )
        self._IID_IAudioSessionEnumerator = _make_guid(
            "{E2F5BB11-0570-40CA-ACDD-3AA01277DEE8}"
        )
        self._IID_IAudioSessionControl2 = _make_guid(
            "{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}"
        )
        self._IID_ISimpleAudioVolume = _make_guid(
            "{87CE5498-68D6-44E5-9215-6DA47EF883D8}"
        )

    # -- COM helpers ------------------------------------------------------
    def _vt(self, p, slot, argtypes=(), *args):
        iface = p.value if isinstance(p, ctypes.c_void_p) else int(p or 0)
        if not iface:
            raise OSError("null interface pointer")
        vtbl = ctypes.cast(ctypes.c_void_p(iface), ctypes.POINTER(ctypes.c_void_p))[0]
        fn = ctypes.cast(ctypes.c_void_p(vtbl), ctypes.POINTER(ctypes.c_void_p))[slot]
        if not fn:
            raise OSError(f"null vtable slot {slot}")
        hr = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(fn)(iface, *args)
        if hr < 0:            # FAILED(hr): only negative is an error
            raise OSError(f"COM slot {slot} hr={hr & 0xFFFFFFFF:#x}")
        return hr & 0xFFFFFFFF

    def _qi(self, p, iid):
        """QueryInterface(p, iid) -> new interface pointer, or None.

        QI is always vtable slot 0 on any COM interface. Failure (hr != 0)
        is reported as None rather than raised: callers skip that session.
        """
        iface = p.value if isinstance(p, ctypes.c_void_p) else int(p or 0)
        if not iface:
            return None
        vtbl = ctypes.cast(ctypes.c_void_p(iface), ctypes.POINTER(ctypes.c_void_p))[0]
        fn = ctypes.cast(ctypes.c_void_p(vtbl), ctypes.POINTER(ctypes.c_void_p))[0]
        if not fn:
            return None
        out = ctypes.c_void_p()
        hr = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p,
            ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
        )(fn)(iface, ctypes.byref(iid), ctypes.byref(out))
        if hr != 0 or not out.value:
            return None
        return out

    def _rel(self, p):
        if p is not None and p.value:
            try:
                self._vt(p, 2)
            except Exception:
                pass

    # -- master volume -----------------------------------------------------
    def master_volume(self):
        with _Apartment():
            return self._master_volume()

    def set_master_volume(self, pct):
        with _Apartment():
            return self._set_master_volume(pct)

    def set_master_mute(self, muted):
        with _Apartment():
            return self._set_master_mute(muted)

    def _master_volume(self):
        """Return (level 0..100, muted) for the default render endpoint."""
        try:
            ep = self._default_endpoint()
            if ep is None:
                return None, None
            vol = self._endpoint_volume(ep)
            if vol is None:
                return None, None
            try:
                level = ctypes.c_float()
                # IAudioEndpointVolume::GetMasterVolumeLevelScalar = slot 9
                self._vt(vol, 9, (ctypes.POINTER(ctypes.c_float),), ctypes.byref(level))
                muted = ctypes.c_int()
                # IAudioEndpointVolume::GetMute = slot 15
                self._vt(vol, 15, (ctypes.POINTER(ctypes.c_int),), ctypes.byref(muted))
                return max(0, min(100, int(round(level.value * 100)))), bool(muted.value)
            finally:
                self._rel(vol)
        finally:
            self._rel(ep)

    def _set_master_volume(self, pct):
        try:
            ep = self._default_endpoint()
            if ep is None:
                return False
            vol = self._endpoint_volume(ep)
            if vol is None:
                return False
            try:
                value = ctypes.c_float(max(0.0, min(1.0, pct / 100.0)))
                # IAudioEndpointVolume::SetMasterVolumeLevelScalar = slot 7
                self._vt(vol, 7, (ctypes.c_float, ctypes.c_void_p), value, None)
                return True
            finally:
                self._rel(vol)
        finally:
            self._rel(ep)

    def _set_master_mute(self, muted):
        try:
            ep = self._default_endpoint()
            if ep is None:
                return False
            vol = self._endpoint_volume(ep)
            if vol is None:
                return False
            try:
                # IAudioEndpointVolume::SetMute = slot 14
                self._vt(vol, 14, (ctypes.c_int, ctypes.c_void_p), 1 if muted else 0, None)
                return True
            finally:
                self._rel(vol)
        finally:
            self._rel(ep)

    # -- per-app sessions --------------------------------------------------
    def apps(self):
        with _Apartment():
            return self._apps()

    def _apps(self):
        """List of (pid, proc_name, level 0..100, muted)."""
        try:
            ep = self._default_endpoint()
            if ep is None:
                return []
            mgr = self._session_manager(ep)
            if mgr is None:
                return []
            try:
                enum = self._session_enumerator(mgr)
                if enum is None:
                    return []
                try:
                    count = ctypes.c_int()
                    self._vt(enum, 3, (ctypes.POINTER(ctypes.c_int),), ctypes.byref(count))
                    out = []
                    for index in range(count.value):
                        session = ctypes.c_void_p()
                        self._vt(enum, 4, (ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)),
                                 index, ctypes.byref(session))
                        if not session.value:
                            continue
                        try:
                            ctrl2 = self._session_control2(session)
                            if ctrl2 is None:
                                continue
                            try:
                                pid = ctypes.c_uint()
                                # IAudioSessionControl2::GetProcessId = slot 14
                                hr = self._vt(ctrl2, 14, (ctypes.POINTER(ctypes.c_uint),),
                                              ctypes.byref(pid))
                                if hr != 0:
                                    continue  # positive success: no single pid
                                proc = self._proc_name(pid.value)
                                vol = self._simple_volume(session)
                                if vol is None:
                                    continue
                                try:
                                    lvl = ctypes.c_float()
                                    mute = ctypes.c_int()
                                    # ISimpleAudioVolume::GetMasterVolume = slot 4
                                    self._vt(vol, 4, (ctypes.POINTER(ctypes.c_float),),
                                             ctypes.byref(lvl))
                                    # ISimpleAudioVolume::GetMute = slot 6
                                    self._vt(vol, 6, (ctypes.POINTER(ctypes.c_int),),
                                             ctypes.byref(mute))
                                    out.append((
                                        pid.value,
                                        proc,
                                        max(0, min(100, int(round(lvl.value * 100)))),
                                        bool(mute.value),
                                    ))
                                finally:
                                    self._rel(vol)
                            finally:
                                self._rel(ctrl2)
                        finally:
                            self._rel(session)
                    return out
                finally:
                    self._rel(enum)
            finally:
                self._rel(mgr)
        finally:
            self._rel(ep)

    def session_exists(self, pid):
        with _Apartment():
            return any(s[0] == pid for s in self._apps())

    def set_app_volume(self, pid, pct):
        """Set one app session's volume. Returns True on success."""
        with _Apartment():
            return self._set_app_volume(pid, pct)

    def _set_app_volume(self, pid, pct):
        try:
            ep = self._default_endpoint()
            if ep is None:
                return False
            mgr = self._session_manager(ep)
            if mgr is None:
                return False
            try:
                enum = self._session_enumerator(mgr)
                if enum is None:
                    return False
                try:
                    count = ctypes.c_int()
                    self._vt(enum, 3, (ctypes.POINTER(ctypes.c_int),), ctypes.byref(count))
                    value = ctypes.c_float(max(0.0, min(1.0, pct / 100.0)))
                    for index in range(count.value):
                        session = ctypes.c_void_p()
                        self._vt(enum, 4, (ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)),
                                 index, ctypes.byref(session))
                        if not session.value:
                            continue
                        try:
                            ctrl2 = self._session_control2(session)
                            if ctrl2 is None:
                                continue
                            try:
                                spid = ctypes.c_uint()
                                # IAudioSessionControl2::GetProcessId = slot 14
                                hr = self._vt(ctrl2, 14, (ctypes.POINTER(ctypes.c_uint),),
                                              ctypes.byref(spid))
                                if hr != 0 or spid.value != pid:
                                    continue
                                vol = self._simple_volume(session)
                                if vol is None:
                                    continue
                                try:
                                    # ISimpleAudioVolume::SetMasterVolume = slot 3
                                    self._vt(vol, 3, (ctypes.c_float, ctypes.c_void_p),
                                             value, None)
                                    return True
                                finally:
                                    self._rel(vol)
                            finally:
                                self._rel(ctrl2)
                        finally:
                            self._rel(session)
                    return False
                finally:
                    self._rel(enum)
            finally:
                self._rel(mgr)
        finally:
            self._rel(ep)

    # -- media transport --------------------------------------------------
    def media_key(self, cmd):
        """Send a legacy media key: play/pause/next/prev/stop."""
        vk = {
            "play": VK_MEDIA_PLAY_PAUSE,
            "pause": VK_MEDIA_PLAY_PAUSE,
            "next": VK_MEDIA_NEXT,
            "prev": VK_MEDIA_PREV,
            "stop": VK_MEDIA_STOP,
        }.get(cmd)
        if vk is None:
            return False
        user32 = ctypes.windll.user32
        try:
            # key down
            user32.keybd_event(vk, 0, 0, 0)
            user32.keybd_event(vk, 0, 0x0002, 0)  # KEYEVENTF_KEYUP
            return True
        except Exception:
            return False

    # -- internals --------------------------------------------------------
    def _default_endpoint(self):
        enumerator = ctypes.c_void_p()
        hr = self._ole32.CoCreateInstance(
            ctypes.byref(self._CLSID_MMDeviceEnumerator), None, 1,
            ctypes.byref(self._IID_IMMDeviceEnumerator),
            ctypes.byref(enumerator),
        )
        if hr != 0 or not enumerator.value:
            return None
        try:
            ep = ctypes.c_void_p()
            # IMMDeviceEnumerator::GetDefaultAudioEndpoint = slot 4
            self._vt(enumerator, 4,
                     (ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)),
                     0, 1, ctypes.byref(ep))  # eRender, eConsole
            return ep if ep.value else None
        finally:
            self._rel(enumerator)

    def _activate(self, ep, iid):
        out = ctypes.c_void_p()
        # IMMDevice::Activate = slot 3
        self._vt(ep, 3,
                 (ctypes.POINTER(_GUID), ctypes.c_uint, ctypes.c_void_p,
                  ctypes.POINTER(ctypes.c_void_p)),
                 ctypes.byref(iid), 1, None, ctypes.byref(out))
        return out if out.value else None

    def _endpoint_volume(self, ep):
        return self._activate(ep, self._IID_IAudioEndpointVolume)

    def _session_manager(self, ep):
        return self._activate(ep, self._IID_IAudioSessionManager2)

    def _session_enumerator(self, mgr):
        enum = ctypes.c_void_p()
        # IAudioSessionManager2::GetSessionEnumerator = slot 5
        self._vt(mgr, 5, (ctypes.POINTER(ctypes.c_void_p),), ctypes.byref(enum))
        return enum if enum.value else None

    def _session_control2(self, session):
        # IAudioSessionControl::QueryInterface = slot 0
        return self._qi(session, self._IID_IAudioSessionControl2)

    def _simple_volume(self, session):
        # IAudioSessionControl::QueryInterface = slot 0
        return self._qi(session, self._IID_ISimpleAudioVolume)

    def _proc_name(self, pid):
        if not pid:
            return ""
        kernel32 = ctypes.windll.kernel32
        try:
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED
        except Exception:
            return ""
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(260)
            buffer = ctypes.create_unicode_buffer(260)
            ok = kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size))
            if not ok:
                return ""
            import os
            return os.path.basename(buffer.value)
        except Exception:
            return ""
        finally:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass


def _default_backend():
    """The real backend on Windows, None everywhere else."""
    if sys.platform != "win32":
        return None
    try:
        return Win32AudioBackend()
    except Exception as exc:
        print(f"[!] audio control is unavailable: {exc!r}")
        return None


def register(service, backend=None, table=None):
    """Register the audio actions on `service`.

    Returns the `AudioService` behind them. Registration fills the
    registry and starts nothing: no thread, no timer, no COM call until a
    phone asks.
    """
    audio = AudioService(backend=backend, table=table)
    for action_id in ACTION_IDS:
        service.unregister(action_id)
    service.register(ACTION_VOLUME_GET, audio.handle_volume_get)
    service.register(ACTION_VOLUME_SET, audio.handle_volume_set,
                     args=VOLUME_ARG)
    service.register(ACTION_MUTE_SET, audio.handle_mute_set,
                     args=MUTE_ARG)
    service.register(ACTION_APPS_LIST, audio.handle_apps_list)
    service.register(ACTION_APP_VOLUME_SET, audio.handle_app_volume_set,
                     args={"id": (str, 1, 32), "level": (int, 0, 100)})
    service.register(ACTION_MEDIA_TRANSPORT, audio.handle_media_transport,
                     args=TRANSPORT_ARG)
    return audio
