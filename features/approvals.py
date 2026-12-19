"""Short-lived, single-use approval nonces for actions that need a second
step.

An action marked `requires_approval` is not executed on the first request.
Instead the server answers with a nonce, and the phone has to send that
nonce back. The nonce is:

  * **short-lived** - it expires 6 seconds after it was issued;
  * **single-use** - consuming it removes it;
  * **bound** - to the action, the requesting device *and* the requesting
    connection, so a nonce leaked to another phone, or replayed on the
    same phone from a second tab, is refused;
  * **armed late** - it only becomes usable 1.5 seconds after it was
    issued, which stops a double-tap from confirming an action.

What the nonce is *not*: it is not the owner's approval. The owner
approved the action by granting the capability, on the PC. The nonce is
the phone confirming that *this* request, with *these* arguments, is
deliberate - it is what stops one tap from firing the action twice. A
phone without the grant never gets as far as holding a nonce.

The nonce is a bearer credential of exactly one action, for at most six
seconds, so it is generated with `secrets` rather than a predictable
value. It is never written to disk and never written to the audit log.
"""

from __future__ import annotations

import secrets
import threading
import time

# How long a nonce stays valid.
DEFAULT_TTL = 6.0

# How long a nonce must wait before it may be used. This is the arm delay
# that makes a double-tap harmless.
DEFAULT_ARM_DELAY = 1.5

# How many nonces may be outstanding at once. A phone that spams requests
# for approval cannot pile them up.
DEFAULT_MAX_PENDING = 64

# How many random bytes go into a nonce.
NONCE_BYTES = 24


class ApprovalStore:
    """Pending approvals, bound to an action, a device and a connection."""

    def __init__(
        self,
        ttl=DEFAULT_TTL,
        arm_delay=DEFAULT_ARM_DELAY,
        max_pending=DEFAULT_MAX_PENDING,
        clock=time.monotonic,
    ):
        self._lock = threading.RLock()
        self._ttl = float(ttl)
        self._arm_delay = float(arm_delay)
        self._max_pending = int(max_pending)
        self._clock = clock
        # nonce -> (action_id, device_id, connection_id, issued_at)
        self._pending = {}

    # -- issuing ---------------------------------------------------------
    def issue(self, action_id, device_id, connection_id):
        """Issue a nonce for one action, or None when the store is full.

        The nonce is bound to the triple (action, device, connection). A
        confirmation with a different action, a different device or a
        different connection is refused.
        """
        with self._lock:
            now = self._clock()
            self._prune(now)
            if len(self._pending) >= self._max_pending:
                return None
            nonce = secrets.token_urlsafe(NONCE_BYTES)
            self._pending[nonce] = (
                str(action_id),
                str(device_id),
                str(connection_id),
                now,
            )
            return nonce

    # -- consuming -------------------------------------------------------
    def consume(self, nonce, action_id, device_id, connection_id):
        """Try to spend a nonce. True when it was valid and is now gone.

        A nonce that does not exist, has expired, is not armed yet, or
        belongs to another action / device / connection is *not* consumed:
        a wrong guess must not burn a legitimate nonce.
        """
        if not isinstance(nonce, str) or not nonce:
            return False
        with self._lock:
            # The clock is read under the lock: a nonce must not be
            # accepted because the lock was held while it expired.
            now = self._clock()
            entry = self._pending.get(nonce)
            if entry is None:
                return False
            bound_action, bound_device, bound_connection, issued = entry
            if now - issued >= self._ttl:
                self._pending.pop(nonce, None)
                return False
            if now - issued < self._arm_delay:
                return False           # not armed yet
            if (
                bound_action != str(action_id)
                or bound_device != str(device_id)
                or bound_connection != str(connection_id)
            ):
                return False           # wrong binding: leave it alive
            self._pending.pop(nonce, None)
            return True

    # -- housekeeping ----------------------------------------------------
    def revoke_connection(self, connection_id):
        """Drop every nonce issued to one connection.

        Called when a phone disconnects: the approvals it was holding die
        with it, so a reconnecting phone has to ask again.
        """
        target = str(connection_id)
        with self._lock:
            doomed = [
                nonce
                for nonce, entry in self._pending.items()
                if entry[2] == target
            ]
            for nonce in doomed:
                self._pending.pop(nonce, None)
            return len(doomed)

    def revoke_device(self, device_id):
        """Drop every nonce issued to one device."""
        target = str(device_id)
        with self._lock:
            doomed = [
                nonce
                for nonce, entry in self._pending.items()
                if entry[1] == target
            ]
            for nonce in doomed:
                self._pending.pop(nonce, None)
            return len(doomed)

    def pending_count(self):
        """How many nonces are outstanding right now (expired ones pruned)."""
        with self._lock:
            self._prune(self._clock())
            return len(self._pending)

    def clear(self):
        """Forget every pending approval."""
        with self._lock:
            self._pending.clear()

    # -- internals -------------------------------------------------------
    def _prune(self, now):
        """Drop expired nonces. The caller holds the lock."""
        stale = [
            nonce
            for nonce, entry in self._pending.items()
            if now - entry[3] >= self._ttl
        ]
        for nonce in stale:
            self._pending.pop(nonce, None)
