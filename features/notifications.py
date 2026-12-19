"""PC notification mirroring: recent toasts, in memory only, capability-gated.

The phone sees a small snapshot of the PC's recent Windows notifications
under the existing `notify` capability. Nothing here is stored on disk:
the ring buffer lives in process memory, is bounded in item count and
field size, and is cleared when the user asks or when the PC restarts.
No notification text is ever logged or written to the audit log.

Cost and failure discipline:

  * Arming the source starts no thread and opens no WinRT API. The
    listener is started only while a connected phone actually holds the
    `notify` grant, and is released when the last one goes away.
  * The WinRT listener runs on its own daemon thread with its own tiny
    asyncio loop, so registration, access checks and callback
    normalisation never run on the server's input / aiohttp loop.
  * The WinRT projection is optional. On a machine without one, or on
    an unpackaged build where `UserNotificationListener` is refused,
    the source reports `unavailable` or `denied` instead of failing
    startup or retrying forever.
  * Publishing goes through the feature bus under the `notify`
    capability, so only a device the owner granted `notify` receives a
    notification frame.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import os
import sys
import threading
import time

from .capabilities import CAP_NOTIFY

# The bus channel. The phone's feature-frame handler routes by `m.k`.
CHANNEL = "pc.notifications"

MAX_ITEMS = 50
MAX_APP = 64
MAX_TITLE = 180
MAX_BODY = 500
MAX_ID = 64

STATUS_STOPPED = "stopped"
STATUS_STARTING = "starting"
STATUS_LISTENING = "listening"
STATUS_DENIED = "denied"
STATUS_UNAVAILABLE = "unavailable"

STATUSES = frozenset({
    STATUS_STOPPED,
    STATUS_STARTING,
    STATUS_LISTENING,
    STATUS_DENIED,
    STATUS_UNAVAILABLE,
})

STOP_TIMEOUT = 1.0


def _clean_text(value, limit):
    """One bounded single-line fragment. Control chars never survive."""
    if value is None:
        return ""
    text = str(value)
    chars = []
    for ch in text:
        code = ord(ch)
        if ch in "\t\r\n":
            chars.append(" ")
        elif code < 32 or code == 127:
            continue
        else:
            chars.append(ch)
        if len(chars) >= limit * 2:
            break
    return " ".join("".join(chars).split())[:limit]


def _safe_id(value):
    """A small, boring notification id (letters, digits, dot, dash, _)."""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if len(text) <= MAX_ID and all(
        ch.isascii() and (ch.isalnum() or ch in "._-") for ch in text
    ):
        return text
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


def _to_ms(value):
    """WinRT datetime / numeric timestamp -> Unix milliseconds."""
    if value is None:
        return int(time.time() * 1000)
    if isinstance(value, (int, float)):
        number = int(value)
        if number <= 0:
            return int(time.time() * 1000)
        if number > 10**12:
            return number
        if number > 10**9:
            return number * 1000
        return int(time.time() * 1000)
    timestamp = getattr(value, "timestamp", None)
    if callable(timestamp):
        try:
            return int(float(timestamp()) * 1000)
        except Exception:
            pass
    return int(time.time() * 1000)


def _winrt_app_name(raw):
    try:
        info = getattr(raw, "app_info", None)
        display = getattr(info, "display_info", None) if info is not None else None
        name = getattr(display, "display_name", "") if display is not None else ""
        if isinstance(name, str):
            return name
    except Exception:
        pass
    try:
        name = getattr(raw, "app", "")
        if isinstance(name, str):
            return name
    except Exception:
        pass
    return ""


def _winrt_texts(raw):
    """Extract the visible text lines from a WinRT UserNotification.

    Projection versions differ in how a toast's binding is reached, so
    this tries the bindings collection first and then a few well-known
    binding names. Every failure is ignored: an unreadable toast is
    simply skipped, never passed through raw.
    """
    texts = []
    try:
        note = getattr(raw, "notification", None)
        visual = getattr(note, "visual", None) if note is not None else None
        if visual is not None:
            bindings = getattr(visual, "bindings", None)
            if bindings is not None:
                for binding in list(bindings)[:4]:
                    elements = getattr(binding, "get_text_elements", None)
                    if not callable(elements):
                        continue
                    try:
                        values = list(elements())[:8]
                    except Exception:
                        continue
                    for element in values:
                        text = getattr(element, "text", None)
                        if isinstance(text, str) and text.strip():
                            texts.append(text.strip())
                    if texts:
                        break
            if not texts:
                get_binding = getattr(visual, "get_binding", None)
                if callable(get_binding):
                    for name in ("ToastGeneric", "ToastText02", "ToastText01"):
                        try:
                            binding = get_binding(name)
                        except Exception:
                            continue
                        elements = getattr(binding, "get_text_elements", None)
                        if not callable(elements):
                            continue
                        try:
                            values = list(elements())[:8]
                        except Exception:
                            continue
                        for element in values:
                            text = getattr(element, "text", None)
                            if isinstance(text, str) and text.strip():
                                texts.append(text.strip())
                        if texts:
                            break
    except Exception:
        pass
    if not texts:
        note = getattr(raw, "notification", None)
        for holder in (raw, note):
            if holder is None:
                continue
            for attr in ("title", "body", "text"):
                try:
                    value = getattr(holder, attr, None)
                except Exception:
                    value = None
                if isinstance(value, str) and value.strip():
                    texts.append(value.strip())
            if texts:
                break
    return texts


def _winrt_app_id(raw):
    """The AppUserModelId of a WinRT notification, or "" - for Open actions."""
    try:
        info = getattr(raw, "app_info", None)
        for attr in ("app_user_model_id", "AppUserModelId", "id"):
            value = getattr(info, attr, None) if info is not None else None
            if isinstance(value, str) and value.strip():
                return value.strip()
    except Exception:
        pass
    return ""


def _winrt_tag_group(raw):
    """(tag, group) of a WinRT notification - for History.Remove calls."""
    tag = group = ""
    for holder in (raw, getattr(raw, "notification", None)):
        if holder is None:
            continue
        for attr in ("tag", "group"):
            try:
                value = getattr(holder, attr, None)
            except Exception:
                value = None
            if isinstance(value, str) and value.strip():
                if attr == "tag" and not tag:
                    tag = value.strip()
                elif attr == "group" and not group:
                    group = value.strip()
    return tag, group


def _launch_app_by_id(app_id):
    """Open a Windows app by AppUserModelId. False anywhere it cannot."""
    if sys.platform != "win32" or not app_id:
        return False
    text = str(app_id).strip()
    if len(text) > 300 or any(ch in text for ch in "\\/<>\"|?*"):
        return False
    try:
        os.startfile("shell:AppsFolder\\" + text)
        return True
    except Exception:
        return False


def normalize_notification(raw, at=None, nid=None):
    """One untrusted / WinRT notification -> a bounded plain dict.

    Returns None when there is nothing usable to show. The result has
    only `id`, `app`, `title`, `body` and `at` (Unix milliseconds);
    everything is truncated and control characters are removed.
    """
    if raw is None:
        return None
    app_id = ""
    tag = ""
    group = ""
    if isinstance(raw, dict):
        app = raw.get("app") or raw.get("app_name") or ""
        title = raw.get("title") or ""
        body = raw.get("body") or raw.get("text") or ""
        ident = raw.get("id", nid)
        app_id = raw.get("app_id") or raw.get("aumid") or ""
        tag = raw.get("tag") or ""
        group = raw.get("group") or ""
        when = raw.get("at")
        if when is None:
            when = raw.get("timestamp")
        if when is None:
            when = at
    else:
        app = _winrt_app_name(raw)
        app_id = _winrt_app_id(raw)
        tag, group = _winrt_tag_group(raw)
        ident = nid if nid is not None else getattr(raw, "id", None)
        texts = _winrt_texts(raw)
        title = texts[0] if texts else ""
        body = " ".join(texts[1:]) if len(texts) > 1 else ""
        when = at
        if when is None:
            try:
                when = getattr(raw, "creation_time", None)
            except Exception:
                when = None
    app = _clean_text(app, MAX_APP) or "PC"
    title = _clean_text(title, MAX_TITLE)
    body = _clean_text(body, MAX_BODY)
    if not title and body:
        title = body
        body = ""
    elif not title and not body:
        return None
    stamp = _to_ms(when)
    key = _safe_id(ident)
    if not key:
        digest = hashlib.sha1(
            f"{app}\x00{title}\x00{body}\x00{stamp}".encode("utf-8", "replace")
        ).hexdigest()[:16]
        key = "n-" + digest
    return {
        "id": key,
        "app": app,
        "app_id": _clean_text(app_id, 200),
        "tag": _clean_text(tag, 64),
        "group": _clean_text(group, 64),
        "title": title,
        "body": body,
        "at": stamp,
    }


class NotificationStore:
    """A bounded, deduplicating, newest-first ring buffer in memory."""

    def __init__(self, limit=MAX_ITEMS):
        self._limit = max(1, int(limit))
        self._lock = threading.Lock()
        self._items = []
        self._seen = {}
        self._seen_order = []

    def add(self, item):
        """Add one normalised item. Returns a copy or None if duplicate."""
        if not isinstance(item, dict):
            return None
        key = item.get("id")
        if not isinstance(key, str) or not key:
            return None
        with self._lock:
            if key in self._seen:
                return None
            stored = dict(item)
            self._items.insert(0, stored)
            if len(self._items) > self._limit:
                del self._items[self._limit:]
            self._seen[key] = True
            self._seen_order.append(key)
            keep = self._limit * 4
            while len(self._seen_order) > keep:
                old = self._seen_order.pop(0)
                if not any(row.get("id") == old for row in self._items):
                    self._seen.pop(old, None)
            return dict(stored)

    def items(self):
        with self._lock:
            return [dict(row) for row in self._items]

    def get(self, nid):
        with self._lock:
            for row in self._items:
                if row.get("id") == nid:
                    return dict(row)
        return None

    def remove(self, nid):
        with self._lock:
            before = len(self._items)
            self._items = [row for row in self._items if row.get("id") != nid]
            return len(self._items) != before

    def clear(self):
        with self._lock:
            self._items = []
            self._seen.clear()
            self._seen_order = []

    def __len__(self):
        with self._lock:
            return len(self._items)


def _load_notification_projection():
    """(management, notifications) WinRT modules, or (None, None).

    Imported lazily on the listener thread so startup never pays for it
    and non-Windows machines never touch WinRT. Both `winsdk` and the
    newer `winrt-*` namespace layouts are tried, mirroring the SMTC
    loader in server.py.
    """
    if sys.platform != "win32":
        return None, None
    for ns in ("winsdk", "winrt"):
        try:
            management = importlib.import_module(
                ns + ".windows.ui.notifications.management"
            )
            notifications = importlib.import_module(
                ns + ".windows.ui.notifications"
            )
            if hasattr(management, "UserNotificationListener"):
                return management, notifications
        except Exception:
            continue
    return None, None


class _ComApartment:
    """STA apartment for the WinRT listener thread, when on Windows."""

    def __init__(self):
        self._uninit = False

    def __enter__(self):
        if sys.platform != "win32":
            return self
        try:
            import ctypes

            ole32 = ctypes.windll.ole32
            ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            ole32.CoInitializeEx.restype = ctypes.c_long
            hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
            if hr in (0, 1):                       # S_OK / S_FALSE
                self._uninit = True
        except Exception:
            pass
        return self

    def __exit__(self, *exc):
        if self._uninit:
            try:
                import ctypes

                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass
        self._uninit = False
        return False


class WinRTNotificationBackend:
    """Optional Windows listener backend with graceful unavailability.

    The thread is lazy: `start()` spawns it once, and `stop()` only
    signals it (never joins on the caller's thread), so a stalled WinRT
    call can never hold the server loop or shutdown.
    """

    def __init__(self, on_notice=None, on_status=None):
        self._on_notice = on_notice or (lambda item: None)
        self._on_status = on_status or (lambda status, reason="": None)
        self._lock = threading.Lock()
        self._thread = None
        self._loop = None
        self._stop_async = None
        self._stop = threading.Event()
        self._listener = None
        self._token = None
        self._status = STATUS_STOPPED

    @property
    def status(self):
        with self._lock:
            return self._status

    def start(self):
        """Start the listener thread once. Returns False if already up."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            self._status = STATUS_STARTING
            thread = threading.Thread(
                target=self._run, name="zynk-notify", daemon=True
            )
            self._thread = thread
            thread.start()
        return True

    def stop(self, timeout=0):
        """Signal the thread to finish. Never joins unless asked."""
        self._stop.set()
        with self._lock:
            loop = self._loop
            stop_async = self._stop_async
            thread = self._thread
            self._status = STATUS_STOPPED
        if loop is not None and stop_async is not None:
            try:
                loop.call_soon_threadsafe(stop_async.set)
            except RuntimeError:
                pass
        if (
            timeout
            and thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=float(timeout))
        return True

    # -- phone-requested actions (best effort) -------------------------------
    # Windows only lets an app dismiss its *own* toasts (ToastNotification
    # History) and the listener exposes no remove call in most projections.
    # Both actions therefore try every reflective shape the installed
    # projection offers and report False when none exists, instead of
    # pretending. They run on this backend's loop/thread, never the
    # caller's, and wait at most `timeout` seconds.
    def _call_on_loop(self, coro, timeout=3.0):
        with self._lock:
            loop = self._loop
        if loop is None or loop.is_closed():
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(coro, loop)
            return bool(future.result(timeout=float(timeout)))
        except Exception:
            return False

    def open_item(self, item, timeout=3.0):
        app_id = str((item or {}).get("app_id") or "")
        if not app_id:
            return False
        return self._call_on_loop(
            self._open_async(app_id), timeout=timeout)

    async def _open_async(self, app_id):
        return _launch_app_by_id(app_id)

    def dismiss_item(self, item, timeout=3.0):
        return self._call_on_loop(self._dismiss_async(item or {}), timeout=timeout)

    async def _dismiss_async(self, item):
        tag = str(item.get("tag") or "")
        group = str(item.get("group") or "")
        app_id = str(item.get("app_id") or "")
        ident = str(item.get("id") or "")
        _, notifications = _load_notification_projection()
        if notifications is not None and tag:
            manager = getattr(notifications, "ToastNotificationManager", None)
            history = None
            for attr in ("history", "get_history"):
                candidate = getattr(manager, attr, None) if manager else None
                try:
                    history = candidate() if callable(candidate) else candidate
                except Exception:
                    history = None
                if history is not None:
                    break
            if history is not None:
                for name in ("remove", "Remove"):
                    fn = getattr(history, name, None)
                    if not callable(fn):
                        continue
                    for args in ((tag,), (tag, app_id)):
                        if args == (tag, app_id) and not app_id:
                            continue
                        try:
                            result = fn(*args)
                            if asyncio.iscoroutine(result):
                                await result
                            return True
                        except Exception:
                            continue
        with self._lock:
            listener = self._listener
        if listener is not None and ident.isdigit():
            for name in ("remove_notification", "remove_notification_async",
                         "RemoveNotification"):
                fn = getattr(listener, name, None)
                if not callable(fn):
                    continue
                try:
                    result = fn(int(ident))
                    if asyncio.iscoroutine(result):
                        await result
                    return True
                except Exception:
                    continue
        if notifications is not None and group:
            manager = getattr(notifications, "ToastNotificationManager", None)
            history = None
            candidate = getattr(manager, "history", None) if manager else None
            try:
                history = candidate() if callable(candidate) else candidate
            except Exception:
                history = None
            fn = None
            if history is not None:
                for name in ("remove_group", "RemoveGroup"):
                    fn = getattr(history, name, None)
                    if callable(fn):
                        break
            if fn is not None:
                try:
                    result = fn(group)
                    if asyncio.iscoroutine(result):
                        await result
                    return True
                except Exception:
                    pass
        return False

    # -- worker -----------------------------------------------------------
    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_async = asyncio.Event()
        with self._lock:
            self._loop = loop
            self._stop_async = stop_async
            if self._stop.is_set():
                stop_async.set()
        try:
            with _ComApartment():
                loop.run_until_complete(self._listen(stop_async))
        except BaseException:
            pass
        finally:
            try:
                loop.close()
            except Exception:
                pass
            with self._lock:
                self._thread = None
                self._loop = None
                self._stop_async = None
                self._listener = None
                self._status = STATUS_STOPPED

    async def _listen(self, stop_async):
        management, notifications = _load_notification_projection()
        if management is None:
            self._emit_status(STATUS_UNAVAILABLE, "winrt_missing")
            return
        if stop_async.is_set():
            return
        listener = None
        try:
            listener = management.UserNotificationListener.current
        except Exception:
            getter = getattr(
                getattr(management, "UserNotificationListener", None),
                "get_current", None,
            )
            if callable(getter):
                try:
                    listener = getter()
                except Exception:
                    listener = None
        if listener is None:
            self._emit_status(STATUS_UNAVAILABLE, "packaged_only")
            return
        if stop_async.is_set():
            return

        # Access is an owner choice in Windows Settings. Requesting it
        # from an unpackaged process usually fails; report a status,
        # never an exception.
        allowed = None
        get_status = getattr(listener, "get_access_status", None)
        access = None
        if callable(get_status):
            try:
                access = get_status()
            except Exception:
                access = None
        if access is not None:
            allowed = self._allowed(access, management)
        if allowed is None:
            request = getattr(listener, "request_access_async", None)
            if not callable(request):
                self._emit_status(STATUS_UNAVAILABLE, "packaged_only")
                return
            try:
                access = await request()
            except Exception:
                self._emit_status(STATUS_UNAVAILABLE, "packaged_only")
                return
            allowed = self._allowed(access, management)
        if allowed is not True:
            self._emit_status(
                STATUS_DENIED if allowed is False else STATUS_UNAVAILABLE,
                "access",
            )
            return
        if stop_async.is_set():
            return

        try:
            add = getattr(listener, "add_notification_changed", None)
            if callable(add):
                self._token = add(self._on_changed)
        except Exception:
            pass
        with self._lock:
            self._listener = listener
        self._emit_status(STATUS_LISTENING, "")

        # Existing recent toasts are loaded once; new ones arrive via
        # the change event above. No polling.
        await self._load_recent(listener, notifications, stop_async)
        if not stop_async.is_set():
            try:
                await stop_async.wait()
            except asyncio.CancelledError:
                pass
        self._unhook(listener)

    @staticmethod
    def _allowed(access, management):
        """True/False for a WinRT access enum, None when unknown."""
        try:
            cls = getattr(
                management, "UserNotificationListenerAccessStatus", None
            )
            if cls is not None:
                allowed = getattr(cls, "allowed", None)
                if allowed is not None:
                    try:
                        if int(access) == int(allowed):
                            return True
                    except Exception:
                        if str(access).lower() == str(allowed).lower():
                            return True
                denied = getattr(cls, "denied", None)
                if denied is not None:
                    try:
                        if int(access) == int(denied):
                            return False
                    except Exception:
                        if str(access).lower() == str(denied).lower():
                            return False
                unspecified = getattr(cls, "unspecified", None)
                if unspecified is not None:
                    try:
                        if int(access) == int(unspecified):
                            return None
                    except Exception:
                        if (
                            str(access).lower()
                            == str(unspecified).lower()
                        ):
                            return None
            text = str(access).lower()
            if "denied" in text:
                return False
            if "allowed" in text:
                return True
            if "unspecified" in text:
                return None
        except Exception:
            pass
        return None

    async def _load_recent(self, listener, notifications, stop_async):
        getter = getattr(listener, "get_notifications_async", None)
        if not callable(getter):
            return
        kinds_cls = getattr(notifications, "NotificationKinds", None)
        kinds = getattr(kinds_cls, "toast", None)
        if kinds is None:
            kinds = getattr(kinds_cls, "Toast", None)
        if kinds is None:
            return
        try:
            result = await getter(kinds)
            if result is None:
                return
            try:
                values = list(result)
            except Exception:
                return
            for raw in values[: MAX_ITEMS * 2]:
                if stop_async.is_set():
                    break
                item = normalize_notification(raw)
                if item is not None:
                    self._emit_notice(item)
        except Exception:
            pass

    def _unhook(self, listener):
        token = self._token
        self._token = None
        if listener is None or token is None:
            return
        try:
            remove = getattr(listener, "remove_notification_changed", None)
            if callable(remove):
                remove(token)
        except Exception:
            pass

    def _on_changed(self, sender, args):
        """WinRT event callback: hand off, do not work on this thread."""
        try:
            loop = self._loop
            if loop is None or loop.is_closed():
                return
            loop.call_soon_threadsafe(self._handle_changed, args)
        except Exception:
            pass

    def _handle_changed(self, args):
        try:
            raw = getattr(args, "user_notification", None)
            if raw is None:
                raw = getattr(args, "notification", None)
            if raw is None:
                return
            item = normalize_notification(raw)
            if item is not None:
                self._emit_notice(item)
        except Exception:
            pass

    def _emit_notice(self, item):
        try:
            self._on_notice(item)
        except Exception:
            pass

    def _emit_status(self, status, reason=""):
        with self._lock:
            self._status = status
        try:
            self._on_status(status, reason)
        except Exception:
            pass


class NotificationService:
    """Ring buffer + lazy listener + capability-filtered bus publishing.

    The phone-facing HTTP route reads `snapshot()`; live updates arrive
    through the feature bus on `CHANNEL` under the `notify` capability.
    """

    def __init__(self, service, capability=CAP_NOTIFY, backend_factory=None,
                 limit=MAX_ITEMS, on_new_item=None):
        self._service = service
        self._capability = capability
        self._on_new_item = on_new_item
        if backend_factory is None:
            def backend_factory(on_notice, on_status):
                return WinRTNotificationBackend(
                    on_notice=on_notice, on_status=on_status
                )
        self._backend_factory = backend_factory
        self._store = NotificationStore(limit)
        self._lock = threading.Lock()
        self._armed = False
        self._wanted = False
        self._backend = None
        self._status = STATUS_STOPPED
        self._reason = ""
        self._stats = {
            "published": 0,
            "received": 0,
            "ignored": 0,
            "removed": 0,
            "status_changes": 0,
        }

    # -- lifecycle --------------------------------------------------------
    def start(self):
        """Arm the source. Costs no thread until a phone holds `notify`."""
        with self._lock:
            if self._armed:
                return False
            self._armed = True
        self._service.add_listener(self._on_change)
        self._on_change()
        return True

    def stop(self):
        """Disarm and signal the listener thread to finish. Non-blocking."""
        with self._lock:
            self._armed = False
            self._wanted = False
            backend = self._backend
            self._backend = None
        try:
            self._service.remove_listener(self._on_change)
        except Exception:
            pass
        if backend is not None:
            try:
                backend.stop()
            except Exception:
                pass
        self._set_status(STATUS_STOPPED, "", publish=False)
        return True

    @property
    def armed(self):
        with self._lock:
            return self._armed

    @property
    def status(self):
        with self._lock:
            return self._status

    def stats(self):
        with self._lock:
            data = dict(self._stats)
            data["armed"] = self._armed
            data["status"] = self._status
            data["reason"] = self._reason
            data["items"] = len(self._store)
            backend = self._backend
        data["running"] = backend is not None
        try:
            data["interested"] = len(
                self._service.interested_devices(self._capability)
            )
        except Exception:
            data["interested"] = 0
        return data

    # -- service listener ---------------------------------------------------
    def _on_change(self):
        with self._lock:
            if not self._armed:
                return
        try:
            interested = bool(
                self._service.interested_devices(self._capability)
            )
        except Exception:
            return
        if interested:
            with self._lock:
                self._wanted = True
                need = self._backend is None
            if not need:
                return
            try:
                backend = self._backend_factory(
                    on_notice=self._on_notice,
                    on_status=self._on_status,
                )
            except Exception:
                self._set_status(STATUS_UNAVAILABLE, "backend")
                return
            with self._lock:
                if (
                    not self._armed
                    or not self._wanted
                    or self._backend is not None
                ):
                    stale = True
                else:
                    self._backend = backend
                    stale = False
            if stale:
                try:
                    backend.stop()
                except Exception:
                    pass
                return
            self._set_status(STATUS_STARTING, "")
            try:
                backend.start()
            except Exception:
                self._set_status(STATUS_UNAVAILABLE, "backend")
        else:
            with self._lock:
                self._wanted = False
                backend = self._backend
                self._backend = None
            if backend is not None:
                try:
                    backend.stop()
                except Exception:
                    pass
                self._set_status(STATUS_STOPPED, "", publish=False)

    # -- ring buffer --------------------------------------------------------
    def add(self, app="", title="", body="", at=None, nid=None,
            app_id="", tag="", group=""):
        """Add one notification directly (used by the backend and tests)."""
        raw = {"app": app, "title": title, "body": body}
        if app_id:
            raw["app_id"] = app_id
        if tag:
            raw["tag"] = tag
        if group:
            raw["group"] = group
        if nid is not None:
            raw["id"] = nid
        if at is not None:
            raw["at"] = at
        return self._on_notice(raw)

    def items(self):
        return self._store.items()

    def clear(self):
        self._store.clear()
        self._publish()
        return True

    def snapshot(self):
        """The bounded state handed to the phone."""
        with self._lock:
            status = self._status
            reason = self._reason
        return {
            "status": status,
            "reason": reason,
            "items": self._store.items(),
        }

    # -- callbacks from the backend ----------------------------------------
    def _on_notice(self, raw):
        with self._lock:
            if not self._armed:
                self._count("ignored")
                return None
        try:
            item = normalize_notification(raw)
        except Exception:
            item = None
        if item is None:
            self._count("ignored")
            return None
        stored = self._store.add(item)
        if stored is None:
            self._count("ignored")
            return None
        self._count("received")
        self._publish()
        if self._on_new_item is not None:
            try:
                self._on_new_item(dict(stored))
            except Exception:
                pass
        return stored

    def act(self, nid, action):
        """Open/dismiss one mirrored notification on the PC.

        Returns "ok", "not_found" or "unavailable". Blocking calls run on
        the backend's own thread; call this from an executor. A dismiss
        that Windows refuses leaves the mirrored item in place and says
        "unavailable" rather than pretending it worked.
        """
        action = str(action or "")
        if action not in ("open", "dismiss"):
            return "bad_action"
        item = self._store.get(str(nid or ""))
        if item is None:
            return "not_found"
        with self._lock:
            backend = self._backend
        if action == "open":
            ok = False
            if backend is not None:
                try:
                    ok = bool(backend.open_item(item))
                except Exception:
                    ok = False
            if not ok:
                ok = _launch_app_by_id(item.get("app_id"))
            return "ok" if ok else "unavailable"
        ok = False
        if backend is not None:
            try:
                ok = bool(backend.dismiss_item(item))
            except Exception:
                ok = False
        if not ok:
            return "unavailable"
        self._store.remove(item.get("id"))
        self._publish()
        return "ok"

    def _on_status(self, status, reason=""):
        if not isinstance(status, str) or status not in STATUSES:
            status = STATUS_UNAVAILABLE
            reason = "backend"
        reason = _clean_text(reason, 40)
        self._set_status(status, reason, publish=True)

    def _set_status(self, status, reason, publish=True):
        changed = False
        with self._lock:
            if self._status != status or self._reason != reason:
                changed = True
                self._status = status
                self._reason = reason
                if changed:
                    self._stats["status_changes"] += 1
        if publish and (changed or status == STATUS_LISTENING):
            self._publish()

    def _publish(self):
        try:
            self._service.publish(
                CHANNEL, self.snapshot(), capability=self._capability
            )
        except Exception:
            return False
        self._count("published")
        return True

    def _count(self, name, amount=1):
        with self._lock:
            self._stats[name] = self._stats.get(name, 0) + amount


# Short aliases for callers/tests.
NotificationCenter = NotificationService
Notifications = NotificationService
