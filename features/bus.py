"""The feature bus: cached snapshots and bounded per-client queues.

The shape is copied from the Now Playing bridge in server.py. The server
loop only ever puts one frame on a bounded queue; a slow phone loses the
oldest frame instead of stalling the loop or growing memory without bound.

`publish` may be called from any thread - the feature executor does - so the
handoff onto an asyncio.Queue goes through `loop.call_soon_threadsafe`.

Clients are keyed by a **connection id**, not by the queue object. The
id is what the authorization layer binds approvals to, so the bus has to
agree with it: a queue object is not something a nonce can be bound to,
and a queue can be reused where an id cannot.

Every client also carries the **device id** it belongs to - the
fingerprint of the phone's token, never the token itself. That is what
makes a capability-filtered publish possible: the bus asks the
authorizer whether *this* device holds the grant before it hands the
frame over, so an event never reaches a phone the owner did not trust
with it.

The authorizer is a callable `(device, capability) -> bool`, supplied by
the service that owns the capability store. When there is none, a gated
publish reaches **nobody**: the bus fails closed, because a frame that may
carry content must never be delivered on the strength of a check that did
not happen.
"""

from __future__ import annotations

import asyncio
import json
import threading

# The outbound frame type. Deliberately distinct from every existing
# server->phone message, so a feature frame can never be mistaken for an
# input acknowledgement.
FRAME_TYPE = "feat"


def encode(channel, value, version):
    """Build one feature frame."""
    return json.dumps(
        {"t": FRAME_TYPE, "k": channel, "v": value, "n": version},
        separators=(",", ":"),
    )


class FeatureBus:
    """Cached snapshots plus one bounded outbound queue per connection.

    A connection is a (queue, serving loop, device id) triple. The device
    id is optional: a connection with no device may still receive the
    ungated frames, and never a gated one.
    """

    def __init__(self, authorizer=None):
        self._lock = threading.Lock()
        self._clients = {}       # connection id -> (queue, serving loop, device id)
        self._snapshots = {}     # channel -> (version, value, capabilities)
        self._authorizer = authorizer

    # -- clients ---------------------------------------------------------
    def attach(self, connection_id, q, loop=None, device_id=None):
        """Subscribe a connection's outbound queue.

        The device id identifies the phone behind the connection. It is
        the fingerprint of the phone's token, never the token itself.
        """
        with self._lock:
            self._clients[connection_id] = (q, loop, device_id or None)

    def detach(self, connection_id):
        """Unsubscribe a connection's outbound queue."""
        with self._lock:
            self._clients.pop(connection_id, None)

    def clear(self):
        """Drop every client and every cached snapshot."""
        with self._lock:
            self._clients.clear()
            self._snapshots.clear()

    @property
    def client_count(self):
        """How many connections are currently subscribed."""
        with self._lock:
            return len(self._clients)

    def connection_ids(self):
        """Every connected connection id, sorted."""
        with self._lock:
            return sorted(self._clients)

    def connection_devices(self):
        """The device id behind every attached connection.

        A connection with no device id maps to None: it is a phone that
        has not authenticated, and it may not be given gated content.
        """
        with self._lock:
            return {
                connection_id: entry[2]
                for connection_id, entry in self._clients.items()
            }

    # -- snapshots -------------------------------------------------------
    def set_snapshot(self, channel, value):
        """Replace a channel's cached snapshot and bump its version.

        Readers never see a partial update: the whole snapshot is replaced
        in one assignment, so a phone can tell "changed" from "same" by
        comparing versions.
        """
        version, _ = self._store(channel, value, None)
        return version

    def _store(self, channel, value, capability):
        """Store a snapshot. Reports the version and the channel's gates.

        A channel's gates are the set of capabilities it has ever been
        published under. They accumulate, so once a channel carries gated
        content its cached value stays gated: mixing capabilities on one
        channel can only ever make the check stricter, never looser.
        """
        with self._lock:
            version, _, capabilities = self._snapshots.get(
                channel, (0, None, frozenset())
            )
            version += 1
            if capability is not None:
                capabilities = capabilities | {capability}
            self._snapshots[channel] = (version, value, capabilities)
            return version, capabilities

    def snapshot(self, channel, device_id=None):
        """The cached snapshot for a channel, as (version, value).

        A channel that carries gated content is only handed to a device
        that holds the grant it was published under. For anyone else -
        including a caller that names no device - the answer is None, so
        a cached event never leaks to a phone that may not see it.
        """
        with self._lock:
            entry = self._snapshots.get(channel)
        if entry is None:
            return None
        version, value, capabilities = entry
        if capabilities and not self._allowed(device_id, capabilities):
            return None
        return (version, value)

    def channel_capabilities(self, channel):
        """The capabilities a channel's cached value is gated on."""
        with self._lock:
            entry = self._snapshots.get(channel)
        return frozenset() if entry is None else entry[2]

    # -- delivery --------------------------------------------------------
    def publish(self, channel, value, capability=None):
        """Push a value to the clients that may see it.

        Without a `capability` every attached client receives the frame,
        which is what the feature plane has always done.

        With a `capability` the frame reaches only the connections whose
        device holds that grant. A connection with no device, a device
        without the grant and a device whose grant was revoked all skip
        it: they never learn that the event happened.

        The check happens here, at the moment of delivery, so a grant the
        owner revokes takes effect on the very next event.

        Safe to call from any thread. Never blocks and never raises.
        """
        version, capabilities = self._store(channel, value, capability)
        try:
            frame = encode(channel, value, version)
        except Exception:
            return False        # a value that cannot be encoded is dropped
        with self._lock:
            targets = list(self._clients.values())
        for q, loop, device in targets:
            if not self._allowed(device, capabilities):
                continue
            if loop is None:
                continue
            try:
                loop.call_soon_threadsafe(self._deliver, q, frame)
            except RuntimeError:
                pass               # the serving loop is already closed
        return True

    def _allowed(self, device, capabilities):
        """May this device see a frame gated on `capabilities`?

        Fails closed: a connection with no device id, and a bus with no
        authorizer, are both refused.
        """
        if not capabilities:
            return True
        if not device:
            return False
        authorizer = self._authorizer
        if authorizer is None:
            return False
        for capability in capabilities:
            try:
                if not authorizer(device, capability):
                    return False
            except Exception:
                return False
        return True

    def send(self, connection_id, payload):
        """Deliver one payload to exactly one connection.

        This is the direct path: the reply to a feature request goes to
        the phone that asked, and to nobody else. The payload is a
        ready-made string, because the reply carries a refusal code that
        the bus has no business interpreting.

        It is not capability-filtered, and does not need to be: it is the
        answer to a request this very connection made, and the request
        was already authorized before it was accepted.

        Returns False when the connection is gone or the queue refused
        the frame.
        """
        with self._lock:
            entry = self._clients.get(connection_id)
        if entry is None:
            return False
        q, loop = entry[0], entry[1]
        if loop is None:
            return False
        try:
            loop.call_soon_threadsafe(self._deliver, q, payload)
        except RuntimeError:
            return False
        return True

    @staticmethod
    def _deliver(q, frame):
        """Put one frame on a client's queue, dropping the oldest if full."""
        try:
            q.put_nowait(frame)
            return
        except asyncio.QueueFull:
            pass
        except Exception:
            return
        try:
            q.get_nowait()
        except Exception:
            pass
        try:
            q.put_nowait(frame)
        except Exception:
            pass
