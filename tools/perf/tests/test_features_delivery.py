"""Focused tests for M5-P0 - secure capability-filtered event delivery.

What is checked here:

  * **Device-aware connections** - a connection knows which authenticated
    device it belongs to, and the bus can tell them apart.
  * **Capability-filtered publish** - an event reaches only the devices
    that hold the grant it was published under. A device without the
    grant learns nothing at all: not the event, not the fact that it
    happened.
  * **Cached data isolation** - the cached value for a gated channel is
    only readable by a device that holds the grant, and a revoked grant
    takes the cached value away too.
  * **Revocation and disconnects** - a revoked device stops receiving
    events on the very next publish, and a disconnected connection is
    gone from the bus with nothing left behind.
  * **Nothing else changed** - the ungated publish still reaches every
    client, the direct answer to a feature request still reaches the
    phone that asked, and the existing snapshot behaviour is untouched.

The real-time input path is deliberately outside all of this: a phone
that has no grants at all can still send input exactly as before.
"""

import asyncio
import json
import os
import shutil
import tempfile
import threading
import unittest

import aiohttp

import server
from features import (
    ACK_TYPE,
    CAP_DEVACTIVITY,
    CAP_MONITOR,
    CAP_NOTIFY,
    MESSAGE_TYPE,
    FeatureService,
)
from features.bus import FeatureBus
from tools.perf import local, probe, stub as stub_mod

STUB = None

# A device is a fingerprint of its token, never the token itself.
DEV1 = "0123456789abcdef"
DEV2 = "fedcba9876543210"

# The channel the gated events travel on.
CHANNEL = "dev.activity"


def setUpModule():
    global STUB
    STUB = stub_mod.install(server, require_env=False)


async def _wait_for(predicate, timeout=5.0):
    """Wait for a condition that another thread will satisfy."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


class DeliveryTestCase(unittest.IsolatedAsyncioTestCase):
    """A service with two attached connections, on the real event loop."""

    async def asyncSetUp(self):
        self.service = FeatureService()
        self.service.start()
        self.addAsyncCleanup(self.service.stop)

        self.q1 = asyncio.Queue(maxsize=32)
        self.q2 = asyncio.Queue(maxsize=32)
        self.q3 = asyncio.Queue(maxsize=32)
        self.conn1 = self.service.attach(self.q1, device_id=DEV1)
        self.conn2 = self.service.attach(self.q2, device_id=DEV2)
        # A third connection with no device: a phone that has not
        # authenticated. It may still receive the ungated frames.
        self.conn3 = self.service.attach(self.q3)

    async def asyncTearDown(self):
        for conn in (self.conn1, self.conn2, self.conn3):
            self.service.detach(conn)

    def grant(self, device, capability=CAP_DEVACTIVITY):
        self.service.grant_capability(device, capability)
        self.addCleanup(self.service.revoke_capability, device, capability)

    @staticmethod
    def _frames(queue):
        """Every frame waiting in a queue, oldest first."""
        out = []
        while True:
            try:
                out.append(json.loads(queue.get_nowait()))
            except asyncio.QueueEmpty:
                return out
            except Exception:
                return out


class CapabilityTest(unittest.TestCase):
    """The `devactivity` capability itself."""

    def test_it_exists_and_is_default_off(self):
        from features import CAPABILITIES

        self.assertIn(CAP_DEVACTIVITY, CAPABILITIES)
        self.assertEqual(CAP_DEVACTIVITY, "devactivity")
        # Default-deny: a device holds nothing until the owner says so.
        store = FeatureService()._capabilities
        self.assertFalse(store.has(DEV1, CAP_DEVACTIVITY))
        self.assertEqual(store.grants(DEV1), set())

    def test_it_is_separate_from_notify(self):
        """`notify` mirrors OS notifications; this one carries developer
        content. A phone trusted with one is not trusted with the other."""
        from features import CAPABILITIES

        self.assertNotEqual(CAP_DEVACTIVITY, CAP_NOTIFY)
        self.assertIn(CAP_NOTIFY, CAPABILITIES)

    def test_it_can_be_granted_and_revoked(self):
        service = FeatureService()
        self.assertTrue(service.grant_capability(DEV1, CAP_DEVACTIVITY))
        self.assertTrue(service.has_capability(DEV1, CAP_DEVACTIVITY))
        self.assertFalse(service.has_capability(DEV2, CAP_DEVACTIVITY))
        self.assertTrue(service.revoke_capability(DEV1, CAP_DEVACTIVITY))
        self.assertFalse(service.has_capability(DEV1, CAP_DEVACTIVITY))

    def test_it_appears_in_the_owner_side_capability_list(self):
        """The desktop grants card is data-driven, so the new capability
        shows up without any UI change."""
        from features import CAPABILITIES, CAPABILITY_LABELS

        self.assertIn(CAP_DEVACTIVITY, CAPABILITY_LABELS)
        self.assertTrue(CAPABILITY_LABELS[CAP_DEVACTIVITY])
        self.assertTrue(CAPABILITIES[CAP_DEVACTIVITY])


class FilteredPublishTest(DeliveryTestCase):
    """A gated publish reaches only the devices that hold the grant."""

    async def test_only_the_granted_device_receives_the_event(self):
        self.grant(DEV1)
        self.service.publish(CHANNEL, {"kind": "running"}, capability=CAP_DEVACTIVITY)
        self.assertTrue(await _wait_for(lambda: not self.q1.empty()))
        await asyncio.sleep(0.05)
        frames1 = self._frames(self.q1)
        frames2 = self._frames(self.q2)
        self.assertEqual(len(frames1), 1)
        self.assertEqual(frames1[0]["t"], "feat")
        self.assertEqual(frames1[0]["k"], CHANNEL)
        self.assertEqual(frames1[0]["v"], {"kind": "running"})
        # The device without the grant learned nothing at all.
        self.assertEqual(frames2, [])

    async def test_a_device_with_no_id_never_receives_a_gated_event(self):
        self.grant(DEV1)
        self.service.publish(CHANNEL, {"kind": "running"}, capability=CAP_DEVACTIVITY)
        self.assertTrue(await _wait_for(lambda: not self.q1.empty()))
        await asyncio.sleep(0.05)
        self.assertEqual(self._frames(self.q3), [])

    async def test_an_ungated_publish_still_reaches_everybody(self):
        """The existing behaviour is untouched."""
        self.service.publish("test.channel", {"hello": "world"})
        self.assertTrue(await _wait_for(lambda: not self.q1.empty()))
        await asyncio.sleep(0.05)
        for queue in (self.q1, self.q2, self.q3):
            frames = self._frames(queue)
            self.assertEqual(len(frames), 1)
            self.assertEqual(frames[0]["k"], "test.channel")
            self.assertEqual(frames[0]["v"], {"hello": "world"})

    async def test_nobody_holds_the_grant_so_nobody_receives_it(self):
        self.service.publish(CHANNEL, {"kind": "running"}, capability=CAP_DEVACTIVITY)
        await asyncio.sleep(0.05)
        self.assertEqual(self._frames(self.q1), [])
        self.assertEqual(self._frames(self.q2), [])
        self.assertEqual(self._frames(self.q3), [])

    async def test_a_revoked_grant_stops_the_next_event(self):
        self.grant(DEV1)
        self.service.publish(CHANNEL, {"n": 1}, capability=CAP_DEVACTIVITY)
        self.assertTrue(await _wait_for(lambda: not self.q1.empty()))
        self.assertEqual(len(self._frames(self.q1)), 1)

        # The owner withdraws the grant.
        self.service.revoke_capability(DEV1, CAP_DEVACTIVITY)

        self.service.publish(CHANNEL, {"n": 2}, capability=CAP_DEVACTIVITY)
        await asyncio.sleep(0.05)
        # The device that lost the grant is not told about the new event.
        self.assertEqual(self._frames(self.q1), [])

    async def test_a_grant_to_one_device_does_not_reach_the_other(self):
        self.grant(DEV2)
        self.service.publish(CHANNEL, {"n": 1}, capability=CAP_DEVACTIVITY)
        self.assertTrue(await _wait_for(lambda: not self.q2.empty()))
        await asyncio.sleep(0.05)
        self.assertEqual(len(self._frames(self.q2)), 1)
        self.assertEqual(self._frames(self.q1), [])

    async def test_a_publish_from_another_thread_is_delivered(self):
        """Publishing must stay usable from a worker thread."""
        self.grant(DEV1)
        done = threading.Event()

        def worker():
            self.service.publish(
                CHANNEL, {"kind": "done"}, capability=CAP_DEVACTIVITY
            )
            done.set()

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        self.assertTrue(await _wait_for(done.is_set))
        self.assertTrue(await _wait_for(lambda: not self.q1.empty()))
        frames = self._frames(self.q1)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["v"], {"kind": "done"})
        # The device without the grant still learned nothing.
        self.assertEqual(self._frames(self.q2), [])

    async def test_publishing_is_bounded_and_drops_the_oldest_frame(self):
        """A slow phone loses the oldest frame instead of growing."""
        self.grant(DEV1)
        for index in range(64):
            self.service.publish(
                CHANNEL, {"n": index}, capability=CAP_DEVACTIVITY
            )
        await asyncio.sleep(0.05)
        frames = self._frames(self.q1)
        self.assertLessEqual(len(frames), 32)
        # The newest frame is the one that survived.
        self.assertEqual(frames[-1]["v"], {"n": 63})


class CachedDataTest(DeliveryTestCase):
    """The cached value of a gated channel is not a back door."""

    async def test_only_the_granted_device_can_read_the_cached_value(self):
        self.grant(DEV1)
        self.service.publish(CHANNEL, {"kind": "running"}, capability=CAP_DEVACTIVITY)
        self.assertTrue(await _wait_for(lambda: not self.q1.empty()))

        granted = self.service.snapshot(CHANNEL, device_id=DEV1)
        self.assertIsNotNone(granted)
        self.assertEqual(granted[1], {"kind": "running"})

        # The device without the grant gets nothing - not the value, not
        # the version.
        self.assertIsNone(self.service.snapshot(CHANNEL, device_id=DEV2))
        # And neither does a caller that names no device at all.
        self.assertIsNone(self.service.snapshot(CHANNEL))

    async def test_a_revoked_grant_takes_the_cached_value_away(self):
        self.grant(DEV1)
        self.service.publish(CHANNEL, {"kind": "running"}, capability=CAP_DEVACTIVITY)
        self.assertTrue(await _wait_for(lambda: not self.q1.empty()))
        self.assertIsNotNone(self.service.snapshot(CHANNEL, device_id=DEV1))

        self.service.revoke_capability(DEV1, CAP_DEVACTIVITY)
        self.assertIsNone(self.service.snapshot(CHANNEL, device_id=DEV1))

    async def test_an_ungated_channel_is_readable_exactly_as_before(self):
        """The existing snapshot behaviour must not change."""
        self.service.publish("test.channel", {"hello": "world"})
        entry = self.service.snapshot("test.channel")
        self.assertIsNotNone(entry)
        self.assertEqual(entry[1], {"hello": "world"})
        self.assertGreaterEqual(entry[0], 1)
        # And it stays readable when a device id is named.
        self.assertEqual(
            self.service.snapshot("test.channel", device_id=DEV2)[1],
            {"hello": "world"},
        )

    async def test_an_unknown_channel_has_no_snapshot(self):
        self.assertIsNone(self.service.snapshot("no.such.channel"))

    async def test_two_channels_keep_separate_cached_values(self):
        self.grant(DEV1)
        self.service.publish(CHANNEL, {"kind": "running"}, capability=CAP_DEVACTIVITY)
        self.service.publish("other.channel", {"kind": "idle"})
        self.assertEqual(
            self.service.snapshot(CHANNEL, device_id=DEV1)[1], {"kind": "running"}
        )
        self.assertEqual(
            self.service.snapshot("other.channel")[1], {"kind": "idle"}
        )
        # The gated one is still gated; the other one never was.
        self.assertIsNone(self.service.snapshot(CHANNEL, device_id=DEV2))
        self.assertIsNotNone(self.service.snapshot("other.channel", device_id=DEV2))


class ConnectionLifecycleTest(DeliveryTestCase):
    """Disconnects and re-attachments keep the bus honest."""

    async def test_a_disconnected_connection_receives_nothing_more(self):
        self.grant(DEV1)
        self.grant(DEV2)
        self.service.detach(self.conn1)
        self.assertEqual(self.service.stats()["clients"], 2)

        self.service.publish(CHANNEL, {"kind": "running"}, capability=CAP_DEVACTIVITY)
        await asyncio.sleep(0.05)
        self.assertEqual(self._frames(self.q1), [])
        # The other connection is untouched: it still gets the event.
        self.assertEqual(len(self._frames(self.q2)), 1)

    async def test_a_disconnect_leaves_no_trace_on_the_bus(self):
        self.service.detach(self.conn1)
        devices = self.service._bus.connection_devices()
        self.assertNotIn(self.conn1, devices)
        self.assertIn(self.conn2, devices)
        self.assertIsNone(devices[self.conn3])

    async def test_the_bus_knows_which_device_is_which_connection(self):
        devices = self.service._bus.connection_devices()
        self.assertEqual(devices[self.conn1], DEV1)
        self.assertEqual(devices[self.conn2], DEV2)
        self.assertIsNone(devices[self.conn3])

    async def test_a_revoked_grant_does_not_disturb_the_other_device(self):
        self.grant(DEV1)
        self.grant(DEV2)
        self.service.revoke_capability(DEV1, CAP_DEVACTIVITY)
        self.service.publish(CHANNEL, {"n": 1}, capability=CAP_DEVACTIVITY)
        await asyncio.sleep(0.05)
        self.assertEqual(self._frames(self.q1), [])
        self.assertEqual(len(self._frames(self.q2)), 1)


class DirectMessageTest(DeliveryTestCase):
    """The direct answer to a request is untouched by the filtering."""

    async def test_a_direct_frame_reaches_only_its_own_connection(self):
        self.service._bus.send(self.conn1, '{"t":"act_ack","id":"x","ok":true}')
        await asyncio.sleep(0.05)
        frames = self._frames(self.q1)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0]["t"], ACK_TYPE)
        self.assertEqual(self._frames(self.q2), [])
        self.assertEqual(self._frames(self.q3), [])

    async def test_a_direct_frame_reaches_a_device_without_the_grant(self):
        """The answer goes to the phone that asked. It asked, so it is
        already authorized - the gate does not apply to it."""
        self.service._bus.send(self.conn2, '{"t":"act_ack","id":"x","ok":true}')
        await asyncio.sleep(0.05)
        self.assertEqual(len(self._frames(self.q2)), 1)

    async def test_the_ack_of_a_request_still_reaches_the_phone(self):
        """End to end through the dispatcher, with the grant in place."""
        self.service.register(
            "test.ping",
            lambda args: {"pong": True},
            cap=CAP_MONITOR,
        )
        self.addCleanup(self.service.unregister, "test.ping")
        self.service.grant_capability(DEV1, CAP_MONITOR)
        self.addCleanup(self.service.revoke_capability, DEV1, CAP_MONITOR)

        await self.service.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.ping", "args": {}},
            device_id=DEV1,
            connection_id=self.conn1,
        )
        self.assertTrue(await _wait_for(lambda: not self.q1.empty()))
        kinds = [frame.get("t") for frame in self._frames(self.q1)]
        self.assertIn(ACK_TYPE, kinds)


class FailClosedTest(unittest.IsolatedAsyncioTestCase):
    """A bus with no authorizer must not deliver gated content."""

    async def asyncSetUp(self):
        self.bus = FeatureBus()          # no authorizer
        self.q = asyncio.Queue(maxsize=8)
        self.bus.attach(1, self.q, asyncio.get_running_loop(), DEV1)

    async def test_a_gated_publish_reaches_nobody(self):
        self.assertTrue(self.bus.publish(CHANNEL, {"x": 1}, capability=CAP_DEVACTIVITY))
        await asyncio.sleep(0.05)
        self.assertTrue(self.q.empty())

    async def test_an_ungated_publish_still_works(self):
        self.assertTrue(self.bus.publish("test.channel", {"x": 1}))
        await asyncio.sleep(0.05)
        self.assertFalse(self.q.empty())

    async def test_the_gated_value_is_not_readable_either(self):
        self.bus.publish(CHANNEL, {"x": 1}, capability=CAP_DEVACTIVITY)
        self.assertIsNone(self.bus.snapshot(CHANNEL, device_id=DEV1))
        self.assertIsNone(self.bus.snapshot(CHANNEL))


class ServerDeliveryTest(unittest.IsolatedAsyncioTestCase):
    """The same rules, over the real socket and the real server path.

    Two phones pair separately, so they are two devices. The server
    attaches each connection with the fingerprint of its own token, and
    a gated publish must reach only the phone the owner granted.
    """

    async def asyncSetUp(self):
        self.started = await local.start_app(server, pin="246813")
        self.url = f"ws://127.0.0.1:{self.started['port']}/ws"
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20, connect=5)
        )
        self.service = server.FEATURES
        self.phones = []

    async def asyncTearDown(self):
        for ws in self.phones:
            try:
                await ws.close()
            except Exception:
                pass
        await self.session.close()
        await self.started["runner"].cleanup()

    async def _connect(self):
        ws, info = await probe._connect(
            self.session, probe._ws_url(self.url, pin="246813")
        )
        self.phones.append(ws)
        device = self.service.device_id(info["token"])
        return ws, device

    async def _collect_until(self, ws, predicate, timeout=5.0):
        """Read frames until one matches, and return every frame seen.

        A phone is sent a `media` frame when it connects, so the frames
        that arrive are not only the ones this test published.
        """
        frames = []
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return frames
            try:
                msg = await asyncio.wait_for(ws.receive(), remaining)
            except asyncio.TimeoutError:
                return frames
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            frame = json.loads(msg.data)
            frames.append(frame)
            if predicate(frame):
                return frames

    async def test_only_the_granted_phone_gets_the_event(self):
        granted_ws, granted = await self._connect()
        denied_ws, denied = await self._connect()
        self.assertNotEqual(granted, denied)
        self.assertTrue(
            await _wait_for(lambda: self.service.stats()["clients"] >= 2)
        )

        self.service.grant_capability(granted, CAP_DEVACTIVITY)
        self.addCleanup(
            self.service.revoke_capability, granted, CAP_DEVACTIVITY
        )

        # The gated event, then an ungated sentinel. Both phones get the
        # sentinel; only the granted one may get the event.
        self.service.publish(
            CHANNEL, {"kind": "running"}, capability=CAP_DEVACTIVITY
        )
        self.service.publish("test.sentinel", {"n": 1})

        granted_frames = await self._collect_until(
            granted_ws, lambda f: f.get("k") == CHANNEL
        )
        denied_frames = await self._collect_until(
            denied_ws, lambda f: f.get("k") == "test.sentinel"
        )

        gated = [
            f for f in granted_frames
            if f.get("t") == "feat" and f.get("k") == CHANNEL
        ]
        self.assertEqual(len(gated), 1, granted_frames)
        self.assertEqual(gated[0]["v"], {"kind": "running"})

        # The denied phone saw the sentinel and nothing else.
        self.assertTrue(
            any(f.get("k") == "test.sentinel" for f in denied_frames),
            denied_frames,
        )
        self.assertEqual(
            [f for f in denied_frames if f.get("k") == CHANNEL], []
        )

    async def test_a_revoked_phone_stops_getting_events(self):
        granted_ws, granted = await self._connect()
        self.assertTrue(
            await _wait_for(lambda: self.service.stats()["clients"] >= 1)
        )
        self.service.grant_capability(granted, CAP_DEVACTIVITY)
        self.addCleanup(
            self.service.revoke_capability, granted, CAP_DEVACTIVITY
        )

        self.service.publish(
            CHANNEL, {"n": 1}, capability=CAP_DEVACTIVITY
        )
        frames = await self._collect_until(
            granted_ws, lambda f: f.get("k") == CHANNEL
        )
        self.assertEqual(len([f for f in frames if f.get("k") == CHANNEL]), 1)

        self.service.revoke_capability(granted, CAP_DEVACTIVITY)
        self.service.publish(
            CHANNEL, {"n": 2}, capability=CAP_DEVACTIVITY
        )
        self.service.publish("test.sentinel", {"n": 1})
        after = await self._collect_until(
            granted_ws, lambda f: f.get("k") == "test.sentinel"
        )
        # Only the sentinel: the event was withheld.
        self.assertEqual(
            [f for f in after if f.get("k") == CHANNEL], [], after
        )

    async def test_the_input_path_is_untouched(self):
        """A phone with no grants still sends input exactly as before."""
        ws, _device = await self._connect()
        await asyncio.sleep(0.05)
        before = STUB.calls["move_mouse_raw"]
        await ws.send_str('{"t":"m","dx":9,"dy":-4}')
        self.assertTrue(
            await _wait_for(
                lambda: STUB.calls["move_mouse_raw"] > before
            )
        )


if __name__ == "__main__":
    unittest.main()
