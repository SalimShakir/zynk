"""OpenCode, read-only, as a source of developer activity events (M5-P1).

OpenCode is an agentic coding tool. When it runs, it opens sessions in
projects, works, asks the user for permission, and finishes. Zynk can
watch that and tell the owner's phone about it - without the phone
having to sit next to the machine.

How it is reached
-----------------

OpenCode runs a local HTTP service and registers it in a file:

    $XDG_STATE_HOME/opencode/service.json      (or ~/.local/state/...)

That file is the whole discovery contract. It names the service's URL,
its version, its process id and its password. Zynk reads it, uses the
URL, and hands the password straight to the HTTP client. **The password
is never logged, never written to Zynk's data directory and never put
in an event.**

The service only ever listens on the loopback interface, and Zynk
checks that itself: a URL that names any other host is refused, so a
tampered registration file cannot point Zynk at somebody else's
machine. Zynk never listens, never binds a port and never proxies the
OpenCode API - it is a client of a local service, nothing more.

What it watches
---------------

One server-sent-events stream, `GET /api/event`, filtered to a fixed
allowlist of the event types that describe *activity*. The stream is
otherwise a firehose: every reasoning delta and every text delta of
every model reply goes through it, and none of that is activity.

The allowlist covers what a developer wants to know:

    session start       session.created, session.execution.started
    project             project.updated
    progress            session.status, session.idle
    completion          session.execution.succeeded / failed / interrupted
    errors              session.step.failed, session.tool.failed
    waiting on you      permission.asked, form.created (and the replies)

Everything else the service sends - including the `server.connected`
frame it sends even for a filtered stream - is ignored.

What it publishes
-----------------

A small, bounded, dull event:

    {"source": "opencode", "kind": "...", "at": 1700000000000,
     "session": "ses_...", "project": "Zynk", "detail": "..."}

`kind` is from a closed set. The project is a *basename*, never a
path. There is no session title, no prompt, no message, no provider
response and no raw event body: those are content, and content is
exactly what the `devactivity` grant is about. The events go out under
the `devactivity` capability, so only a phone the owner granted it to
ever sees them.

When it runs
------------

Only while a connected phone holds `devactivity`. The service tells the
source when a phone connects, disconnects or gains or loses a grant, so
the source never has to ask "is anybody listening?" on a timer. With
nobody waiting there is no thread and no connection; the worker is
created when the first waiting phone appears and shut down when the
last one goes away.

The worker holds one SSE connection and reconnects with a bounded
exponential backoff when it breaks. It never polls: the events arrive
because the service pushed them.

Read-only, on purpose
---------------------

This module can see that OpenCode is *asking* for permission. It cannot
answer. Sending a prompt, approving a permission or touching a session
would put Zynk in the agent's control loop, and that is a decision for
its own milestone, not for a notification source.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import os
import threading
import time
from urllib.parse import urlsplit

import aiohttp

from ..capabilities import CAP_DEVACTIVITY

# The channel the events travel on.
CHANNEL = "dev.activity"

# The event types Zynk asks OpenCode for. A fixed allowlist: the stream
# carries every token of every model reply otherwise, and none of that
# is activity.
EVENT_TYPES = (
    "project.updated",
    "session.created",
    "session.status",
    "session.idle",
    "session.execution.started",
    "session.execution.succeeded",
    "session.execution.failed",
    "session.execution.interrupted",
    "session.step.failed",
    "session.tool.failed",
    "permission.asked",
    "permission.replied",
    "form.created",
    "form.replied",
    "form.cancelled",
)

# How one OpenCode event type becomes one internal kind. `session.status`
# is not in here: its kind depends on the status it carries.
_KIND_BY_EVENT = {
    "project.updated": "project",
    "session.created": "running",
    "session.status": None,
    "session.idle": "waiting",
    "session.execution.started": "running",
    "session.execution.succeeded": "done",
    "session.execution.failed": "error",
    "session.execution.interrupted": "interrupted",
    "session.step.failed": "error",
    "session.tool.failed": "error",
    "permission.asked": "waiting",
    "permission.replied": "running",
    "form.created": "waiting",
    "form.replied": "running",
    "form.cancelled": "running",
}

# The kinds a normalized event may carry. A closed set: the phone
# renders a fixed vocabulary, so an unknown kind is a bug, not a feature.
KINDS = frozenset({
    "running", "waiting", "error", "done", "interrupted", "project",
})

# How a session status becomes a kind.
_KIND_BY_STATUS = {
    "busy": "running",
    "idle": "waiting",
    "retry": "running",
}

# How long a string from OpenCode may be before it is truncated. Every
# published string goes through this, so one event can never be large.
MAX_TOKEN = 64

# How many bytes one published event may take on the wire.
MAX_EVENT_BYTES = 512

# How many `data:` lines one SSE frame may have. A frame that never
# ends is not a frame.
MAX_DATA_LINES = 64

# The reconnection backoff. Bounded and exponential: a service that is
# not running must not be hammered, and a service that comes back must
# not wait long.
RECONNECT_BASE = 1.0
RECONNECT_MAX = 30.0

# A connection that lasted this long counts as a good one, and the
# backoff starts again from the beginning.
RESET_AFTER = 30.0

# The socket timeouts. `sock_read` is long because the stream is idle
# between events; OpenCode sends heartbeats to keep it alive.
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 120.0

# How long a shutdown waits for the worker to finish.
STOP_TIMEOUT = 5.0


def registration_path():
    """The OpenCode service registration file.

    OpenCode keeps it in the XDG state directory: `$XDG_STATE_HOME`, or
    `~/.local/state` when that is not set. On Windows that is
    `%USERPROFILE%\\.local\\state\\opencode\\service.json`.
    """
    state = os.environ.get("XDG_STATE_HOME")
    if not state:
        state = os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "opencode", "service.json")


def is_loopback(host):
    """True when a host names this machine.

    The service is local. A registration file that names any other host
    is refused rather than followed: the file is writable by the user,
    and a service that answered on another host would be somebody
    else's service, holding somebody else's data.
    """
    if not host:
        return False
    name = str(host).strip().lower().rstrip(".")
    if name in ("localhost", "::1", "[::1]"):
        return True
    if name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def read_registration(path=None):
    """Read the registration file. Returns `(base_url, password)` or None.

    The password is the service's own credential. It is handed straight
    to the HTTP client and is never stored, logged, written to disk or
    put into an event.
    """
    target = path or registration_path()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    url = data.get("url")
    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    if parts.username or parts.password:
        # Credentials in the URL would end up in a log line somewhere.
        return None
    if not is_loopback(parts.hostname):
        return None
    password = data.get("password")
    if not isinstance(password, str):
        password = ""
    return url.rstrip("/"), password


def auth_headers(password):
    """The Basic authentication header for the local service."""
    if not password:
        return {}
    token = base64.b64encode(
        f"opencode:{password}".encode("utf-8")
    ).decode("ascii")
    return {"Authorization": "Basic " + token}


def safe_token(value, limit=MAX_TOKEN):
    """A short, sanitised token from an untrusted string.

    Only ASCII letters, digits, dot, dash and underscore survive, and
    the result is truncated. Everything else is dropped, so a value that
    carries content cannot leak through by accident.
    """
    if not isinstance(value, str):
        return ""
    kept = []
    for char in value:
        if (char.isascii() and char.isalnum()) or char in "._-":
            kept.append(char)
        if len(kept) >= limit:
            break
    return "".join(kept)


def safe_basename(path):
    """The last component of a path, sanitised.

    The full path is never published and never logged: a project path
    names the user's directories, and only the project itself is what a
    phone needs to show.
    """
    if not isinstance(path, str) or not path:
        return ""
    text = path.replace("\\", "/").rstrip("/")
    return safe_token(text.rsplit("/", 1)[-1])


def event_size(event):
    """How many bytes one event takes on the wire."""
    try:
        return len(
            json.dumps(event, separators=(",", ":"), ensure_ascii=False)
            .encode("utf-8")
        )
    except Exception:
        return 0


def normalize(event_type, frame):
    """Map one OpenCode event to the small internal format.

    Returns None when the event carries nothing usable.

    The result is deliberately small and deliberately dull: an id, a
    project name, a kind and a timestamp. No title, no prompt, no
    message, no provider response - those are content, and content is
    what the capability grant is about.
    """
    data = frame.get("data")
    if not isinstance(data, dict):
        data = {}
    kind = _KIND_BY_EVENT.get(event_type)
    if kind is None and event_type == "session.status":
        status = data.get("status")
        if isinstance(status, dict):
            kind = _KIND_BY_STATUS.get(status.get("type"))
    if kind not in KINDS:
        return None

    session = safe_token(data.get("sessionID"))

    # The project name comes from the event's location, or from the
    # session's own location.
    project = ""
    location = frame.get("location")
    if isinstance(location, dict):
        project = safe_basename(location.get("directory"))
    if not project:
        inner = data.get("location")
        if isinstance(inner, dict):
            project = safe_basename(inner.get("directory"))
    if not project and event_type == "project.updated":
        project = safe_basename(data.get("canonical"))

    detail = ""
    if kind == "error":
        # Only the error's *category*. Its message and its provider
        # response body are content and are never read.
        error = data.get("error")
        if isinstance(error, dict):
            detail = safe_token(error.get("type"))
    elif event_type == "permission.asked":
        detail = "permission"
    elif event_type == "form.created":
        detail = "form"

    created = frame.get("created")
    at = created if isinstance(created, int) and created > 0 else int(
        time.time() * 1000
    )

    # An event that identifies nothing says nothing a phone could show.
    # That usually means the schema moved under us, so it is dropped
    # rather than guessed at. A permission or a form request is the
    # exception: "OpenCode is waiting for you" is worth sending even
    # when the session id is missing.
    if not session and not project and detail not in ("permission", "form"):
        return None

    event = {
        "source": "opencode",
        "kind": kind,
        "at": at,
    }
    if session:
        event["session"] = session
    if project:
        event["project"] = project
    if detail:
        event["detail"] = detail
    return event


class OpenCodeSource:
    """OpenCode as a read-only source of developer activity events.

    The source owns at most one daemon thread and at most one SSE
    connection, and owns neither until a connected phone holds the
    capability that asks for its events.
    """

    def __init__(self, service, capability=CAP_DEVACTIVITY, path=None):
        self._service = service
        self._capability = capability
        self._path = path
        self._lock = threading.Lock()
        self._thread = None
        self._loop = None
        self._stop_async = None
        # Set when the worker should finish; cleared when it should run.
        self._stop = threading.Event()
        # Set while somebody wants events. The two are separate so a
        # phone that comes back while the worker is shutting down still
        # gets a worker.
        self._want = threading.Event()
        self._armed = False
        self._stats = {
            "frames": 0,
            "published": 0,
            "ignored": 0,
            "malformed": 0,
            "oversized": 0,
            "heartbeats": 0,
            "connects": 0,
            "failures": 0,
        }

    # -- lifecycle --------------------------------------------------------
    def start(self):
        """Arm the source.

        Arming starts nothing: no thread, no connection, no timer. The
        worker is created the first time a connected phone holds the
        capability, and it is shut down again when the last one goes
        away.
        """
        with self._lock:
            if self._armed:
                return False
            self._armed = True
        self._service.add_listener(self._on_change)
        self._on_change()
        return True

    def stop(self):
        """Disarm the source and shut the worker down.

        The join is bounded and the worker is a daemon thread, so a
        source that will not stop can never keep the server alive.
        """
        with self._lock:
            self._armed = False
        self._service.remove_listener(self._on_change)
        self._want.clear()
        self._signal_stop()
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=STOP_TIMEOUT)
        return True

    @property
    def armed(self):
        return self._armed

    def stats(self):
        """A snapshot of the source's counters."""
        with self._lock:
            data = dict(self._stats)
        data["armed"] = self._armed
        data["running"] = self._thread is not None and self._thread.is_alive()
        try:
            data["interested"] = len(
                self._service.interested_devices(self._capability)
            )
        except Exception:
            data["interested"] = 0
        return data

    # -- the service tells us when the conditions change --------------------
    def _on_change(self):
        """The delivery conditions changed.

        Called by the service when a phone connects, disconnects or
        gains or loses a grant. It is cheap: it only decides whether
        the worker should exist.
        """
        if not self._armed:
            return
        try:
            interested = bool(
                self._service.interested_devices(self._capability)
            )
        except Exception:
            return
        if interested:
            # A phone is waiting. Cancel a stop that was already
            # signalled: the worker may be on its way out.
            self._want.set()
            self._stop.clear()
            self._ensure_running()
        else:
            self._want.clear()
            self._signal_stop()

    def _ensure_running(self):
        """Create the worker if there is not one already.

        The check, the creation and the start all happen under one
        lock: two callers racing here must not end up with two
        workers and two SSE connections.
        """
        with self._lock:
            if not self._armed:
                return False
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            thread = threading.Thread(
                target=self._run, name="zynk-opencode", daemon=True
            )
            self._thread = thread
            # Started under the lock. `start()` returns as soon as the
            # thread is alive; the thread itself waits for this lock
            # before it touches any shared state.
            thread.start()
        return True

    def _signal_stop(self):
        """Ask the worker to finish."""
        self._stop.set()
        with self._lock:
            loop = self._loop
            stop_async = self._stop_async
        if loop is None or stop_async is None:
            # The worker has not registered its loop yet. It checks
            # the stop flag itself when it starts, so the request is
            # not lost.
            return
        try:
            loop.call_soon_threadsafe(stop_async.set)
        except RuntimeError:
            pass           # the loop is already closed

    # -- the worker -------------------------------------------------------
    def _run(self):
        """The worker: one asyncio loop, one SSE connection at a time."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        stop_async = asyncio.Event()
        with self._lock:
            self._loop = loop
            self._stop_async = stop_async
            # A stop may have been signalled before the worker got
            # this far. Honour it now, so the request is not lost.
            if self._stop.is_set():
                stop_async.set()
        try:
            loop.run_until_complete(self._watch(stop_async))
        except asyncio.CancelledError:
            pass
        except Exception:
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
            # A phone may have asked for events again while this worker
            # was on its way out. Start a fresh one.
            if self._want.is_set() and not self._stop.is_set():
                self._ensure_running()

    async def _watch(self, stop_async):
        """Hold the SSE connection, reconnecting when it breaks."""
        attempt = 0
        while not stop_async.is_set():
            registration = read_registration(self._path)
            if registration is None:
                # OpenCode is not running, or its registration is not
                # readable. Wait for it on the same bounded backoff the
                # reconnection uses.
                if await self._sleep(stop_async, self._backoff(attempt)):
                    return
                attempt = min(attempt + 1, 32)
                continue
            base_url, password = registration
            started = time.monotonic()
            failed = False
            try:
                await self._consume(base_url, password, stop_async)
            except asyncio.CancelledError:
                raise
            except Exception:
                failed = True
            if stop_async.is_set():
                return
            if not failed and time.monotonic() - started >= RESET_AFTER:
                # The connection was good. Start the backoff again.
                attempt = 0
            else:
                failed = True
            if failed:
                self._count("failures")
                delay = self._backoff(attempt)
                attempt = min(attempt + 1, 32)
            else:
                delay = self._backoff(0)
            if await self._sleep(stop_async, delay):
                return

    def _backoff(self, attempt):
        """A bounded exponential delay."""
        delay = RECONNECT_BASE * (2 ** min(attempt, 16))
        return min(delay, RECONNECT_MAX)

    async def _sleep(self, stop_async, delay):
        """Wait for `delay` seconds, or until the source is stopped.

        Returns True when the wait was cut short by the stop.
        """
        try:
            await asyncio.wait_for(stop_async.wait(), timeout=delay)
        except asyncio.TimeoutError:
            return False
        return True

    async def _consume(self, base_url, password, stop_async):
        """One SSE connection, until it ends or the source is stopped.

        The request runs as its own task, so a stop interrupts it even
        while it is still connecting. A shutdown must not wait for a
        socket timeout.
        """
        timeout = aiohttp.ClientTimeout(
            total=None,
            sock_connect=CONNECT_TIMEOUT,
            sock_read=READ_TIMEOUT,
        )
        params = [("types", name) for name in EVENT_TYPES]
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                reader = asyncio.ensure_future(
                    self._session(session, base_url, password, params)
                )
                stopper = asyncio.ensure_future(stop_async.wait())
                try:
                    done, _pending = await asyncio.wait(
                        {reader, stopper},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for task in (reader, stopper):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(
                        reader, stopper, return_exceptions=True
                    )
                if reader in done and not reader.cancelled():
                    error = reader.exception()
                    if error is not None:
                        return False
                return not stop_async.is_set()
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def _session(self, session, base_url, password, params):
        """Open the stream and read it until it ends."""
        async with session.get(
            base_url + "/api/event",
            params=params,
            headers=auth_headers(password),
        ) as resp:
            if resp.status != 200:
                return False
            self._count("connects")
            await self._read_stream(resp)
            return True

    async def _read_stream(self, resp):
        """Read the SSE frames off one response."""
        data_lines = []
        async for raw in resp.content:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if not line:
                if data_lines:
                    payload = "\n".join(data_lines)
                    data_lines = []
                    self._on_frame(payload)
                continue
            if line.startswith(":"):
                # A comment. OpenCode sends these as heartbeats; they
                # keep the connection alive and carry nothing else.
                self._count("heartbeats")
                continue
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
                if len(data_lines) > MAX_DATA_LINES:
                    # A frame that never ends is not a frame.
                    data_lines = []
                    break
        if data_lines:
            self._on_frame("\n".join(data_lines))

    # -- publishing --------------------------------------------------------
    def _on_frame(self, payload):
        """One SSE frame. Publish it, or ignore it."""
        self._count("frames")
        try:
            frame = json.loads(payload)
        except Exception:
            self._count("malformed")
            return
        if not isinstance(frame, dict):
            self._count("malformed")
            return
        event_type = frame.get("type")
        if not isinstance(event_type, str):
            self._count("malformed")
            return
        if event_type not in EVENT_TYPES:
            # An event type we do not map. The service always sends
            # `server.connected` even for a filtered stream, and a
            # future version may send more. Ignore it.
            self._count("ignored")
            return
        event = normalize(event_type, frame)
        if event is None:
            self._count("ignored")
            return
        if event_size(event) > MAX_EVENT_BYTES:
            event.pop("detail", None)
            if event_size(event) > MAX_EVENT_BYTES:
                self._count("oversized")
                return
        try:
            self._service.publish(
                CHANNEL, event, capability=self._capability
            )
        except Exception:
            return
        self._count("published")

    def _count(self, name, amount=1):
        with self._lock:
            self._stats[name] = self._stats.get(name, 0) + amount
