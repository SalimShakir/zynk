"""The feature plane: registry, capabilities, approvals, audit and dispatch.

This module is the whole authorization story for the feature surface, and
the order of the checks in `dispatch` is the security policy:

    1. action lookup      - is this a real, registered action?
    2. capability check   - has the owner granted this device the
                            capability the action needs?
    3. schema validation  - are the arguments well formed and in range?
    4. approval           - does this action carry a valid, single-use
                            nonce for this device and this connection?
    5. submit             - hand the checked arguments to the executor.

Every step before the last one can refuse the request, and **a refused
request never reaches a handler**. The order matters:

  * The capability check comes before the schema check, so a device
    without the grant learns that the action exists and that it lacks the
    permission - and nothing else. It never learns the schema.
  * The schema check comes before the approval check, so a malformed
    request cannot mint a nonce. A nonce is not free to obtain.
  * The approval check comes last, so a nonce is only ever spent on a
    request that was already authorized and well formed.

The real-time input path is deliberately outside all of this. It is not
an action, it has no capability, and it is not affected by grants: it
keeps working exactly as it did.

Other rules this module keeps:

  * Feature work never runs on the event loop. Every handler is handed to
    a dedicated executor, so a feature can never starve the default pool
    that carries brightness, text and the Host-allowlist read.
  * The dispatcher never blocks and never raises. A malformed or unknown
    frame is refused, not propagated.
  * The executor is bounded. A flood of feature frames cannot grow memory
    without limit, and a feature that raises cannot kill the pool.
  * Shutdown never waits. A feature that hangs cannot keep the server from
    stopping.
"""

from __future__ import annotations

import asyncio
import json
import queue
import threading
import time

from .approvals import ApprovalStore
from .audit import AuditLog
from .bus import FRAME_TYPE, FeatureBus
from .capabilities import (
    CAP_AUDIO,
    CAP_AUTOMATION,
    CAP_DEVACTIVITY,
    CAP_DISPLAY,
    CAP_MONITOR,
    CAP_NOTIFY,
    CAP_PC,
    CAP_TRANSFER,
    CAPABILITIES,
    CAPABILITY_LABELS,
    CapabilityStore,
    device_id,
    is_device_id,
)
from .errors import (
    ERR_REFUSED,
    ERR_STALE_TARGET,
    ERR_UNAVAILABLE,
    FailureLog,
    FeatureError,
)
from .registry import Action, Registry, valid_action_id, validate_args
from .results import ERR_BAD_RESULT, MAX_RESULT_BYTES, validate_result

# The wire type for a frame that asks for a feature action. Distinct from
# every input type, so a feature frame can never be mistaken for input.
MESSAGE_TYPE = "act"

# The wire type for the direct answer to a feature request.
ACK_TYPE = "act_ack"

# The wire type for an action's *result* - what the handler produced.
#
# It is deliberately a separate frame type from `act_ack`:
#
#   * `act_ack` says "your request was accepted" and is sent immediately,
#     the moment the request passes the checks. Its shape, timing and
#     fields are unchanged, so a client that only knows `act_ack` keeps
#     working exactly as before.
#   * `act_result` says "the action ran, and here is what it produced".
#     It arrives later, because the handler runs on the feature executor
#     and the dispatcher never waits for it.
#
# Keeping them apart is what lets the acknowledgement stay instant. A
# handler that hangs cannot hold the phone waiting for an answer.
RESULT_TYPE = "act_result"

# Refusal codes. Short, because the phone sees them; the detail behind
# them goes to the audit log and nowhere else.
ERR_BAD_FRAME = "bad_frame"
ERR_UNKNOWN_ACTION = "unknown_action"
ERR_NOT_GRANTED = "not_granted"
ERR_APPROVAL_REQUIRED = "approval_required"
ERR_APPROVAL_UNAVAILABLE = "approval_unavailable"
ERR_BAD_NONCE = "bad_nonce"
ERR_BUSY = "busy"

# The code a result frame carries when the action itself failed.
ERR_FAILED = "failed"

# The failure codes a result frame may carry. A handler may only pick
# from this set: a code that is not on the list is reported as a plain
# `failed`, so a handler cannot invent a vocabulary.
RESULT_ERROR_CODES = frozenset({
    ERR_FAILED,
    ERR_BAD_RESULT,
    ERR_NOT_GRANTED,
    ERR_UNKNOWN_ACTION,
    ERR_STALE_TARGET,
    ERR_UNAVAILABLE,
    ERR_REFUSED,
})

__all__ = [
    "ACK_TYPE",
    "Action",
    "ApprovalStore",
    "AuditLog",
    "CAPABILITIES",
    "CAPABILITY_LABELS",
    "CAP_AUDIO",
    "CAP_AUTOMATION",
    "CAP_DEVACTIVITY",
    "CAP_DISPLAY",
    "CAP_MONITOR",
    "CAP_NOTIFY",
    "CAP_PC",
    "CAP_TRANSFER",
    "CapabilityStore",
    "ERR_BAD_RESULT",
    "ERR_REFUSED",
    "ERR_STALE_TARGET",
    "ERR_UNAVAILABLE",
    "FeatureExecutor",
    "FeatureService",
    "FRAME_TYPE",
    "MAX_RESULT_BYTES",
    "MESSAGE_TYPE",
    "RESULT_ERROR_CODES",
    "RESULT_TYPE",
    "Registry",
    "device_id",
    "is_device_id",
    "validate_args",
    "validate_result",
]


class FeatureExecutor:
    """A small, bounded, dedicated thread pool for feature work.

    Deliberately not `concurrent.futures.ThreadPoolExecutor`:

      * its work queue is unbounded, so a phone could grow it without limit;
      * its worker threads are joined at interpreter exit, so one hung
        feature could keep the process alive.

    This pool has a bounded queue (a full queue drops the newest job rather
    than growing), daemon threads (a hung feature cannot keep the process
    alive) and a `stop()` that never waits.
    """

    def __init__(self, workers=2, max_queue=64, name="zynk-feat"):
        self._name = name
        self._workers = workers
        self._max_queue = max_queue
        self._lock = threading.Lock()
        self._queue = queue.Queue(maxsize=max_queue)
        self._threads = []
        self._running = False
        self._started = False

    def start(self):
        """Accept work. The worker threads are created on first use, so a
        service with no features enabled costs no threads at all."""
        with self._lock:
            if self._running:
                return False
            self._queue = queue.Queue(maxsize=self._max_queue)
            self._threads = []
            self._started = False
            self._running = True
            return True

    def submit(self, func, *args):
        """Hand one job to the pool. Returns False if the pool is full."""
        with self._lock:
            if not self._running:
                return False
            if not self._started:
                self._started = True
                for index in range(self._workers):
                    thread = threading.Thread(
                        target=self._worker,
                        name=f"{self._name}-{index}",
                        daemon=True,
                    )
                    thread.start()
                    self._threads.append(thread)
            try:
                self._queue.put_nowait((func, args))
            except queue.Full:
                return False
            return True

    def _worker(self):
        while True:
            job = self._queue.get()
            if job is None:
                return
            func, args = job
            try:
                func(*args)
            except Exception:
                pass               # handlers isolate their own failures

    def stop(self):
        """Stop accepting work and drop whatever is queued. Never waits."""
        with self._lock:
            if not self._running:
                return False
            self._running = False
            threads = list(self._threads)
            self._threads = []
            self._started = False
        # Work that never started must not start during shutdown.
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        for _ in threads:
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                break
        return True

    @property
    def running(self):
        with self._lock:
            return self._running

    @property
    def thread_count(self):
        """How many worker threads exist right now."""
        with self._lock:
            return len(self._threads)


class FeatureService:
    """The feature plane's single entry point.

    One instance lives in server.py (`FEATURES`). It owns the registry (an
    action id to a handler), the capability store (the owner's grants), the
    approval store (the pending nonces), the audit log (the record of what
    happened), the bus (cached snapshots and the per-connection outbound
    queues) and the executor (feature work, on its own threads).
    """

    def __init__(self, workers=2, max_queue=64, approvals=None, audit=None):
        self._lock = threading.Lock()
        self._registry = Registry()
        self._capabilities = CapabilityStore()
        self._approvals = approvals if approvals is not None else ApprovalStore()
        self._audit = audit if audit is not None else AuditLog()
        # The bus asks the capability store whether a device may see a
        # gated frame. It is handed the store's own `has`, so the check
        # the bus makes is the same check the dispatcher makes.
        self._bus = FeatureBus(authorizer=self._capabilities.has)
        self._executor = FeatureExecutor(workers=workers, max_queue=max_queue)
        self._failures = FailureLog()
        self._running = False
        self._next_connection = 0
        self._dispatched = 0
        self._handled = 0
        self._dropped = 0
        self._failed = 0
        self._refused = 0
        self._revoked = 0
        self._results = 0
        self._listeners = []

    # -- registry --------------------------------------------------------
    def register(
        self,
        action_id,
        handler,
        *,
        cap=None,
        args=None,
        requires_approval=False,
        note="",
        timeout=2.0,
    ):
        """Register one action. Returns False when the id is already taken.

        When `cap` is `None` (the default), the action is always allowed:
        no capability grant is required. When `cap` is set, it must be one
        of `CAPABILITIES`, and the phone must hold that grant.
        """
        return self._registry.register(
            action_id,
            handler,
            cap=cap,
            args=args,
            requires_approval=requires_approval,
            note=note,
            timeout=timeout,
        )

    def unregister(self, action_id):
        """Remove one action. Returns True when it was there."""
        return self._registry.unregister(action_id)

    def action_ids(self):
        """Every registered action id, sorted."""
        return self._registry.ids()

    # -- capabilities ----------------------------------------------------
    @staticmethod
    def device_id(token):
        """The stable, non-secret id of a paired device.

        The token itself is a bearer credential and is never written to
        the capability store or the audit log; this fingerprint is.
        """
        return device_id(token)

    def grant_capability(self, device, capability):
        """Grant one capability to one device. Owner side only."""
        granted = self._capabilities.grant(device, capability)
        if granted:
            self._notify_listeners()
        return granted

    def revoke_capability(self, device, capability):
        """Withdraw one capability from one device. Owner side only."""
        revoked = self._capabilities.revoke(device, capability)
        if revoked:
            # A revoked permission must not leave a usable approval behind.
            self._approvals.revoke_device(device)
            self._notify_listeners()
        return revoked

    def revoke_all_capabilities(self, device):
        """Withdraw every capability from one device. Owner side only."""
        revoked = self._capabilities.revoke_all(device)
        if revoked:
            self._approvals.revoke_device(device)
            self._notify_listeners()
        return revoked

    def capability_grants(self, device):
        """The capabilities one device holds."""
        return self._capabilities.grants(device)

    def granted_devices(self):
        """Every device that holds at least one grant."""
        return self._capabilities.devices()

    def has_capability(self, device, capability):
        """True when the owner granted `capability` to `device`."""
        return self._capabilities.has(device, capability)

    # -- delivery listeners -----------------------------------------------
    def add_listener(self, listener):
        """Register a listener for delivery-condition changes.

        The listener is called with no arguments whenever a phone
        connects, disconnects, gains a grant or loses one - the moments
        when the answer to "who may receive a gated event" can have
        changed. It is how a source learns that it is worth running,
        without polling.

        A listener must not raise and must not block: it is called from
        the event loop when a phone connects.
        """
        with self._lock:
            if listener in self._listeners:
                return False
            self._listeners.append(listener)
        return True

    def remove_listener(self, listener):
        """Unregister a listener. Returns True when it was there."""
        with self._lock:
            if listener not in self._listeners:
                return False
            self._listeners.remove(listener)
        return True

    def _notify_listeners(self):
        """Tell the listeners that the delivery conditions may have changed.

        Never raises and never waits: a listener that is slow must not
        hold the event loop, and a listener that is broken must not
        break the connection that triggered it.
        """
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                pass

    def interested_devices(self, capability):
        """The connected devices that hold a capability.

        A connection with no device id is never interested: it has not
        authenticated, so it cannot hold a grant.
        """
        devices = self._bus.connection_devices()
        return {
            device for device in devices.values()
            if device and self._capabilities.has(device, capability)
        }

    # -- lifecycle -------------------------------------------------------
    def start(self, loop=None, capability_path=None, audit_path=None):
        """Start the service. Idempotent; safe to call again after stop()."""
        # The paths are refreshed even when the service is already running:
        # a restart in a new data directory must not keep reading the old
        # one.
        if capability_path is not None:
            self._capabilities.set_path(capability_path)
        if audit_path is not None:
            self._audit.set_path(audit_path)
        with self._lock:
            if self._running:
                return False
            self._running = True
        self._audit.start()
        self._executor.start()
        self._notify_listeners()
        return True

    def stop(self):
        """Stop the service: drop the clients, cancel the queued work.

        Never blocks and never raises, so a slow or hung feature cannot
        keep the server from shutting down.
        """
        with self._lock:
            if not self._running:
                return False
            self._running = False
        self._bus.clear()
        self._approvals.clear()
        self._executor.stop()
        self._audit.flush(timeout=1.0)
        self._audit.stop()
        return True

    @property
    def running(self):
        with self._lock:
            return self._running

    # -- clients ---------------------------------------------------------
    def attach(self, q, device_id=None):
        """Subscribe a connection's outbound queue. Returns its id.

        The connection id is what an approval nonce is bound to, so it
        has to be stable for the life of the connection and unique across
        connections.

        The device id is the *fingerprint* of the phone's token, never the
        token itself. It is what a capability-filtered publish is checked
        against, so it must be the authenticated device: a connection
        with no device id may still receive the ungated frames, and never
        a gated one.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._lock:
            self._next_connection += 1
            connection_id = self._next_connection
        self._bus.attach(connection_id, q, loop, device_id)
        self._notify_listeners()
        return connection_id

    def detach(self, connection_id):
        """Unsubscribe a connection and kill the approvals it was holding."""
        self._bus.detach(connection_id)
        self._approvals.revoke_connection(connection_id)
        self._notify_listeners()

    def publish(self, channel, value, capability=None):
        """Push a snapshot to the clients that may see it.

        Without a `capability` every attached client receives the frame,
        exactly as the feature plane has always behaved.

        With a `capability` only the connections whose device holds that
        grant receive it. The check is made at delivery time, so a grant
        the owner revokes takes effect on the next event.

        Safe from any thread. Never blocks.
        """
        return self._bus.publish(channel, value, capability=capability)

    def snapshot(self, channel, device_id=None):
        """The cached snapshot for a channel, as (version, value).

        A channel that was published under a capability is only handed out
        to a device that holds that grant; for anyone else the answer is
        None, so the cached value never leaks. Every other channel is
        returned exactly as it always was.
        """
        return self._bus.snapshot(channel, device_id)

    # -- dispatch --------------------------------------------------------
    async def dispatch(self, payload, device_id=None, connection_id=None):
        """Route one client frame to a registered feature.

        The frame is::

            {"t": "act", "id": "<action-id>", "args": {...},
             "nonce": "<optional approval nonce>"}

        The nonce is protocol-level, not a handler argument: it lives
        beside `args` so it can never collide with (or widen) an action's
        schema.

        Called from the input loop, so it must never block and must never
        raise: a malformed or unknown frame is refused, not propagated.
        The handler itself is handed to the feature executor and never
        runs here.

        Returns a result dict `{"ok": bool, "e": code, "action": id}`, or
        None when the frame was not a feature frame at all.
        """
        started = time.monotonic()
        try:
            if not isinstance(payload, dict):
                return None        # not a frame at all: not our business
            if payload.get("t") != MESSAGE_TYPE:
                return None        # not a feature frame: not our business
            action_id = payload.get("id")
            if not valid_action_id(action_id):
                # The action id is bounded and filtered before it is
                # echoed or audited: a phone must not be able to make the
                # server write an arbitrary string (a token, say) into
                # the audit log through this field.
                return self._refuse(
                    "", ERR_BAD_FRAME, device_id, connection_id, started,
                    "missing or invalid action id",
                )

            # 1. Is this a real action?
            action = self._registry.get(action_id)
            if action is None:
                # The requested id is echoed back to the phone that sent
                # it - it already knows the string - but it is NOT
                # written to the audit log. The audit only ever records
                # action ids the server itself chose, so a phone cannot
                # put a credential (or any other text) on disk through
                # this field.
                return self._refuse(
                    action_id, ERR_UNKNOWN_ACTION, device_id, connection_id,
                    started, "no such action", audit_id="",
                )

            # 2. Has the owner granted this device the capability? The
            #    check happens BEFORE the schema check so an ungranted
            #    device never learns what the action expects. When cap is
            #    None the action is always allowed.
            if action.cap is not None and not self._capabilities.has(
                device_id, action.cap
            ):
                return self._refuse(
                    action_id, ERR_NOT_GRANTED, device_id, connection_id,
                    started, f"capability {action.cap!r} not granted",
                )

            # 3. Are the arguments well formed?
            raw_args = payload.get("args")
            if raw_args is None:
                raw_args = {}
            values, error, detail = validate_args(action.args, raw_args)
            if error is not None:
                return self._refuse(
                    action_id, error, device_id, connection_id, started, detail,
                )

            # 4. Does this action need an owner approval?
            #
            #    The owner's grant of the capability is the standing
            #    approval. For an action that needs a per-request
            #    confirmation the phone has to come back with a nonce:
            #    the first request is answered with one, the second
            #    spends it.
            if action.requires_approval:
                nonce = payload.get("nonce")
                if "nonce" not in payload:
                    issued = self._approvals.issue(
                        action_id, device_id, connection_id
                    )
                    if issued is None:
                        return self._refuse(
                            action_id, ERR_APPROVAL_UNAVAILABLE, device_id,
                            connection_id, started, "too many pending approvals",
                        )
                    return self._refuse(
                        action_id, ERR_APPROVAL_REQUIRED, device_id,
                        connection_id, started, "approval requested",
                        nonce=issued,
                    )
                if not isinstance(nonce, str) or not nonce:
                    # A nonce that was sent but is not a nonce is a bad
                    # request, not a request for approval: it must not
                    # mint a fresh one.
                    return self._refuse(
                        action_id, ERR_BAD_NONCE, device_id, connection_id,
                        started, "malformed nonce",
                    )
                if not self._approvals.consume(
                    nonce, action_id, device_id, connection_id
                ):
                    return self._refuse(
                        action_id, ERR_BAD_NONCE, device_id, connection_id,
                        started, "invalid, expired or replayed nonce",
                    )

            # 5. Hand it to the executor.
            with self._lock:
                self._dispatched += 1
            # The handler may not start before the acknowledgement has
            # been scheduled, so the phone always sees the ack first and
            # the result second. The gate is a per-request object: no
            # thread, no timer, nothing that outlives the request.
            gate = threading.Event()
            try:
                accepted = self._executor.submit(
                    self._run, action, values, device_id, connection_id,
                    started, gate,
                )
            except Exception:
                gate.set()          # never leave a worker waiting
                raise
            if not accepted:
                gate.set()
                with self._lock:
                    self._dropped += 1
                return self._refuse(
                    action_id, ERR_BUSY, device_id, connection_id, started,
                    "feature executor is full",
                )
            try:
                self._ack(connection_id, action_id, True, None)
            finally:
                gate.set()
            return {"ok": True, "e": None, "action": action_id}
        except Exception as exc:       # the dispatcher never raises
            # Only the exception's type is recorded. Its message may
            # quote whatever was in the frame, and the audit log must not
            # carry content.
            return self._refuse(
                "", ERR_BAD_FRAME, device_id, connection_id, started,
                type(exc).__name__,
            )

    # -- the executor side -----------------------------------------------
    def _run(self, action, args, device, connection, started, gate=None):
        """Run one action on the feature executor.

        The authorization is re-checked here, at the moment the handler
        would actually run. Between the check on the event loop and this
        point the request sat in the executor's queue, and the owner may
        have revoked the grant or unregistered the action in the
        meantime. A request that is no longer authorised must not run.

        The semantics are the usual ones for a capability system:
        revocation takes effect for every request that has not started
        yet, and a handler that is already running is not interrupted
        (Python cannot preempt a thread). The gap between this final
        check and the call itself is a few instructions wide.

        A handler may return a JSON object; that object is the action's
        result and it is sent to the phone as an `act_result` frame once
        the handler is done. A handler that returns nothing sends no
        result frame at all - the acknowledgement the phone already has
        is then the whole answer.
        """
        outcome = "ok"
        reason = None
        ran = False
        payload = None
        has_result = False
        result_error = None
        handler_started = time.monotonic()
        try:
            if gate is not None:
                # Wait until the dispatcher has scheduled the ack, so the
                # phone always sees the ack before the result.
                gate.wait()
            if action.cap is not None and not self._capabilities.has(
                device, action.cap
            ):
                outcome = "refused"
                reason = "capability was revoked before the action ran"
                result_error = ERR_NOT_GRANTED
            elif self._registry.get(action.id) is not action:
                outcome = "refused"
                reason = "action was unregistered before it ran"
                result_error = ERR_UNKNOWN_ACTION
            else:
                value = action.handler(args)
                ran = True
                if value is None:
                    # The handler has nothing to report. The ack the
                    # phone already has is the whole answer, and no
                    # result frame is sent at all.
                    has_result = False
                else:
                    payload, error, detail = validate_result(value)
                    if error is not None:
                        # The action ran, but what it returned cannot be
                        # sent. The handler still had its effect; only
                        # the answer is missing.
                        outcome = "failed"
                        reason = detail
                        result_error = ERR_BAD_RESULT
                        with self._lock:
                            self._failed += 1
                    else:
                        has_result = payload is not None
        except Exception as exc:
            outcome = "failed"
            # A handler may report *why* it failed with a `FeatureError`
            # and a code from the closed list. Anything else is a plain
            # failure. Only the exception's type (and the code, which is
            # one of ours) is recorded: the message may quote whatever
            # the handler was working on, and the audit log must not
            # carry content.
            result_error = self._result_error(exc)
            reason = self._failure_reason(exc)
            if result_error == ERR_REFUSED:
                # The operating system said no. That is a refusal, not a
                # fault of the handler, and the audit says so.
                outcome = "refused"
            with self._lock:
                self._failed += 1
            self._failures.record(action.id, exc)
        finally:
            handler_ms = (time.monotonic() - handler_started) * 1000.0
            if outcome == "ok" and handler_ms > action.timeout * 1000.0:
                # The request is abandoned even though Python cannot
                # preempt the thread it is running on.
                outcome = "timeout"
                reason = f"handler exceeded {action.timeout:.1f}s"
            total_ms = (time.monotonic() - started) * 1000.0
            with self._lock:
                if ran:
                    self._handled += 1
                else:
                    self._revoked += 1
            self._audit.record(device, action.id, outcome, total_ms, reason)
            # The result goes out after the audit record, so the record
            # is queued first. It is sent from this worker thread; the
            # bus hands it to the event loop, which is what keeps the
            # dispatcher free of any waiting.
            if has_result or result_error is not None:
                self._result(
                    connection, action.id, has_result, payload, result_error
                )

    # -- refusals and replies --------------------------------------------
    @staticmethod
    def _result_error(exc):
        """The failure code a result frame carries for this exception.

        A `FeatureError` may name one of the known codes; anything else
        - an unknown code, a different exception type - is reported as a
        plain `failed`, so the wire vocabulary stays closed.
        """
        if isinstance(exc, FeatureError):
            code = getattr(exc, "code", None)
            if isinstance(code, str) and code in RESULT_ERROR_CODES:
                return code
        return ERR_FAILED

    @staticmethod
    def _failure_reason(exc):
        """The audit reason: a fixed, server-written phrase."""
        if isinstance(exc, FeatureError):
            code = getattr(exc, "code", None)
            if isinstance(code, str) and code in RESULT_ERROR_CODES:
                return f"FeatureError:{code}"
        return type(exc).__name__

    def _refuse(self, action_id, code, device, connection, started, detail,
                nonce=None, audit_id=None):
        """Record and answer a refused request. Never raises.

        `audit_id` is what the audit log records. It defaults to the
        action id, but a caller may pass "" for an id that came from the
        phone and must not reach the disk.
        """
        with self._lock:
            self._refused += 1
        recorded = action_id if audit_id is None else audit_id
        self._audit_refusal(device, recorded, code, started, detail)
        self._ack(connection, action_id, False, code, nonce=nonce)
        result = {"ok": False, "e": code, "action": action_id}
        if nonce:
            result["nonce"] = nonce
        return result

    def _audit_refusal(self, device, action_id, code, started, detail):
        """Write one refusal to the audit log. Never raises."""
        duration_ms = (time.monotonic() - started) * 1000.0
        try:
            self._audit.record(device, action_id, "refused", duration_ms, detail)
        except Exception:
            pass

    def _ack(self, connection, action_id, ok, code, nonce=None):
        """Send the direct answer to the phone that asked. Never raises."""
        if connection is None:
            return False
        frame = {"t": ACK_TYPE, "id": action_id, "ok": bool(ok)}
        if code:
            frame["e"] = code
        if nonce:
            frame["n"] = nonce
        try:
            payload = json.dumps(frame, separators=(",", ":"))
            return self._bus.send(connection, payload)
        except Exception:
            return False

    def _result(self, connection, action_id, ok, payload, code):
        """Send the action's result to the phone that asked. Never raises.

        This runs on the feature executor, not on the event loop: the
        bus hands the frame to the loop, which is what keeps the
        dispatcher free of any waiting.
        """
        if connection is None:
            return False
        frame = {"t": RESULT_TYPE, "id": action_id, "ok": bool(ok)}
        if code:
            frame["e"] = code
        if payload is not None:
            frame["v"] = payload
        try:
            body = json.dumps(frame, separators=(",", ":"), ensure_ascii=False)
            sent = self._bus.send(connection, body)
        except Exception:
            return False
        if sent:
            with self._lock:
                self._results += 1
        return sent

    # -- introspection ----------------------------------------------------
    def stats(self):
        """A snapshot of the service's counters. Used by the tests."""
        with self._lock:
            return {
                "running": self._running,
                "actions": sorted(self._registry.ids()),
                "clients": self._bus.client_count,
                "dispatched": self._dispatched,
                "handled": self._handled,
                "dropped": self._dropped,
                "failed": self._failed,
                "refused": self._refused,
                "revoked": self._revoked,
                "results": self._results,
                "failures": self._failures.count,
                "threads": self._executor.thread_count,
                "pending_approvals": self._approvals.pending_count(),
                "granted_devices": self._capabilities.devices(),
                "audit": self._audit.stats,
            }
