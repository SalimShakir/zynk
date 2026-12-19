"""Display controls for the feature plane (M4).

Actions:

    display.brightness_get   current internal-panel brightness 0..100
    display.brightness_set   set internal-panel brightness 0..100

Brightness works by default (no capability grant). On Windows they use
the existing WMI `WmiMonitorBrightness` / `WmiSetBrightness` calls;
everywhere else they report `unavailable`.

External monitors (DDC/CI) are deliberately deferred: many monitors and
KVM docks ignore VCP 0x10, and there is no acknowledgement guarantee.
Internal panels only.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time

from .errors import ERR_REFUSED, ERR_UNAVAILABLE, FeatureError

DEFAULT_ID_TTL = 120.0
DEFAULT_MAX_IDS = 256

ACTION_BRIGHTNESS_GET = "display.brightness_get"
ACTION_BRIGHTNESS_SET = "display.brightness_set"

ACTION_IDS = (
    ACTION_BRIGHTNESS_GET,
    ACTION_BRIGHTNESS_SET,
)

PCT_ARG = {"pct": (int, 0, 100)}


class DisplayTable:
    """Placeholder table kept for symmetry with windows.py / audio.py.

    Brightness is machine-level, not per-object, so the table is not
    actually used. It exists so the service shape matches the other
    control areas and the unused field never leaks into the wire.
    """

    def __init__(self, *args, **kwargs):
        self._lock = threading.RLock()
        self._count = 0

    @property
    def count(self):
        with self._lock:
            return self._count


class DisplayService:
    """The display actions: internal-panel brightness."""

    def __init__(self, backend=None, table=None):
        self._backend = _default_backend() if backend is None else backend
        self._table = table if table is not None else DisplayTable()

    @property
    def backend(self):
        return self._backend

    @property
    def table(self):
        return self._table

    def handle_brightness_get(self, args):
        backend = self._require_backend()
        pct = backend.brightness_state()
        if pct is None:
            raise FeatureError("no backlight on this machine", ERR_UNAVAILABLE)
        return {"pct": pct}

    def handle_brightness_set(self, args):
        backend = self._require_backend()
        pct = int(args["pct"])
        ok = backend.set_brightness(pct)
        if not ok:
            raise FeatureError("display refused the brightness set", ERR_REFUSED)
        return {"pct": pct}

    def _require_backend(self):
        if self._backend is None:
            raise FeatureError(
                "display control is not available here", ERR_UNAVAILABLE
            )
        return self._backend


if sys.platform == "win32":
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
        HRESULT raises OSError, so a broken call surfaces cleanly."""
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
            # IEnumWbemClassObject: Reset(3), Next(4)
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
            # IWbemClassObject vtable (wbemcli.h): Get is slot 4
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

    def _win32_brightness_state():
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

    def _win32_set_brightness(pct):
        with _Apartment():
            loc, svc = _wmi_services()
            try:
                obj = _wmi_first(svc, "SELECT * FROM WmiMonitorBrightnessMethods")
                if obj is None:
                    return False
                try:
                    # GetMethod() is only legal on a CLASS object, so fetch
                    # WmiMonitorBrightnessMethods via IWbemServices::GetObject.
                    cls = ctypes.c_void_p()
                    clspath = _bstr("WmiMonitorBrightnessMethods")
                    try:
                        _vt(svc, 6, (ctypes.c_void_p, ctypes.c_long, ctypes.c_void_p,
                                     ctypes.POINTER(ctypes.c_void_p),
                                     ctypes.POINTER(ctypes.c_void_p)),
                            clspath, 0, None, ctypes.byref(cls), None)
                    finally:
                        _oleaut.SysFreeString(clspath)
                    try:
                        incls = ctypes.c_void_p()
                        # IWbemClassObject::GetMethod - slot 19
                        _vt(cls, 19, (ctypes.c_wchar_p, ctypes.c_long,
                                      ctypes.POINTER(ctypes.c_void_p),
                                      ctypes.POINTER(ctypes.c_void_p)),
                            "WmiSetBrightness", 0, ctypes.byref(incls), None)
                        try:
                            inst = ctypes.c_void_p()
                            # SpawnInstance - slot 15
                            _vt(incls, 15, (ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)),
                                0, ctypes.byref(inst))
                            try:
                                var = _VARIANT()
                                var.vt = 3   # VT_I4
                                # WmiSetBrightness(Timeout, Brightness): both input
                                # parameters must be present or ExecMethod rejects.
                                ctypes.c_long.from_buffer(var, 8).value = 1
                                try:
                                    # IWbemClassObject::Put - slot 5
                                    _vt(inst, 5, (ctypes.c_wchar_p, ctypes.c_long,
                                                  ctypes.POINTER(_VARIANT), ctypes.c_long),
                                        "Timeout", 0, ctypes.byref(var), 0)
                                finally:
                                    _oleaut.VariantClear(ctypes.byref(var))
                                var.vt = 3   # VT_I4 again after the clear
                                ctypes.c_long.from_buffer(var, 8).value = int(pct)
                                try:
                                    _vt(inst, 5, (ctypes.c_wchar_p, ctypes.c_long,
                                                  ctypes.POINTER(_VARIANT), ctypes.c_long),
                                        "Brightness", 0, ctypes.byref(var), 0)
                                finally:
                                    _oleaut.VariantClear(ctypes.byref(var))
                                pathvar = _VARIANT()
                                try:
                                    # The instance's __PATH names the monitor
                                    _vt(obj, 4, (ctypes.c_wchar_p, ctypes.c_long,
                                                 ctypes.POINTER(_VARIANT),
                                                 ctypes.POINTER(ctypes.c_long),
                                                 ctypes.POINTER(ctypes.c_long)),
                                        "__PATH", 0, ctypes.byref(pathvar), None, None)
                                    if pathvar.vt != 8:   # VT_BSTR
                                        return False
                                    path = ctypes.c_void_p.from_buffer(pathvar, 8).value
                                    m = _bstr("WmiSetBrightness")
                                    try:
                                        # IWbemServices::ExecMethod - slot 24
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
                        finally:
                            _rel(incls)
                    finally:
                        _rel(cls)
                    return True
                finally:
                    _rel(obj)
            finally:
                _rel(svc)
                _rel(loc)


class Win32DisplayBackend:
    r"""Real Windows brightness through root\wmi WmiMonitorBrightness."""

    def brightness_state(self):
        """Current internal-panel brightness 0..100, or None."""
        if sys.platform != "win32":
            return None
        try:
            return _win32_brightness_state()
        except Exception:
            return None

    def set_brightness(self, pct):
        """WmiSetBrightness on the first monitor; returns True/False."""
        if sys.platform != "win32":
            return False
        try:
            return bool(_win32_set_brightness(pct))
        except Exception:
            return False

def _default_backend():
    """The real backend on Windows, None everywhere else."""
    if sys.platform != "win32":
        return None
    try:
        return Win32DisplayBackend()
    except Exception as exc:
        print(f"[!] display control is unavailable: {exc!r}")
        return None


def register(service, backend=None, table=None):
    """Register the display actions on `service`.

    Returns the `DisplayService` behind them. Registration fills the
    registry and starts nothing.
    """
    display = DisplayService(backend=backend, table=table)
    for action_id in ACTION_IDS:
        service.unregister(action_id)
    service.register(ACTION_BRIGHTNESS_GET, display.handle_brightness_get)
    service.register(ACTION_BRIGHTNESS_SET, display.handle_brightness_set,
                     args=PCT_ARG)
    return display
