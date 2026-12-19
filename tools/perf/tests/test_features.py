"""Focused tests for the M2 feature-plane foundation.

Four things are checked here:

  * dispatch - a registered action runs, on the feature executor, and only
    for a frame that really is a feature frame;
  * message isolation - a feature frame never reaches the injection layer,
    and an input frame never reaches a feature;
  * pump cleanup - a disconnecting phone leaves no queue and no task behind;
  * service shutdown - stopping is clean, bounded and reversible.

Nothing here is a user-visible feature: the registry is filled by the test
itself and emptied again afterwards.
"""

import asyncio
import json
import threading
import time
import unittest

import aiohttp

import server
from features import CAP_MONITOR, MESSAGE_TYPE, FeatureService
from tools.perf import local, probe, stub as stub_mod

STUB = None

# The capability the tests' actions need. Default-deny means every action
# has to declare one AND every device has to be granted it, so the tests
# grant it explicitly - that is the point of M2.5.
TEST_CAP = CAP_MONITOR
# A device is a fingerprint of its token, never the token itself.
TEST_DEVICE = "0123456789abcdef"

# The injection counters that must stay still when only a feature frame is
# sent. `pad.update` is not in this list: a slot reset touches the pad.
INJECTION_COUNTERS = (
    "move_mouse_raw",
    "move_mouse_abs",
    "mouse_button",
    "mouse_wheel",
    "press_key",
    "type_text",
    "pen.send",
)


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


def _pump_tasks():
    """The per-connection feature pump tasks that are alive right now."""
    return [
        task
        for task in asyncio.all_tasks()
        if getattr(task.get_coro(), "__qualname__", "").endswith("_feature_pump")
    ]


class DispatchTest(unittest.IsolatedAsyncioTestCase):
    """The registry and the dispatcher, on their own."""

    async def asyncSetUp(self):
        self.service = FeatureService()
        self.service.start()
        # Default-deny: the device has to be granted the capability
        # before any action may run.
        self.service.grant_capability(TEST_DEVICE, TEST_CAP)
        self.calls = []
        self.addAsyncCleanup(self.service.stop)

    async def _dispatch(self, payload):
        return await self.service.dispatch(payload, device_id=TEST_DEVICE)

    async def test_registered_action_runs(self):
        self.service.register(
            "test.echo",
            lambda args: self.calls.append(args),
            cap=TEST_CAP,
            args={"x": (int, 0, 100)},
        )
        routed = await self._dispatch(
            {"t": MESSAGE_TYPE, "id": "test.echo", "args": {"x": 1}}
        )
        self.assertTrue(routed["ok"], routed)
        self.assertTrue(await _wait_for(lambda: self.calls))
        self.assertEqual(self.calls, [{"x": 1}])

    async def test_action_with_no_capability_runs_without_a_grant(self):
        """An action registered with cap=None is always allowed.

        The worker-side authorization re-check must skip the capability
        check for these actions, not treat their None capability as an
        ungranted one.
        """
        seen = []
        self.service.register("test.free", lambda args: seen.append(args))
        routed = await self._dispatch(
            {"t": MESSAGE_TYPE, "id": "test.free", "args": {}}
        )
        self.assertTrue(routed["ok"], routed)
        self.assertTrue(
            await _wait_for(lambda: bool(seen)),
            "handler for a cap=None action never ran",
        )
        self.assertEqual(seen, [{}])

    async def test_unknown_action_is_refused(self):
        """M2.5: an unregistered id is refused and audited, never ignored."""
        routed = await self._dispatch({"t": MESSAGE_TYPE, "id": "test.nope"})
        self.assertFalse(routed["ok"])
        self.assertEqual(routed["e"], "unknown_action")
        await asyncio.sleep(0.05)
        self.assertEqual(self.service.stats()["dispatched"], 0)

    async def test_non_feature_frames_are_ignored(self):
        """An input frame never reaches a feature, however it is shaped."""
        self.service.register(
            "test.echo", lambda args: self.calls.append(args), cap=TEST_CAP
        )
        for payload in (
            {"t": "m", "dx": 1, "dy": 1},
            {"t": "ping"},
            {"t": "sys"},
            {},
            [],
            "not a dict",
            None,
        ):
            self.assertIsNone(await self._dispatch(payload), payload)
        # A malformed *feature* frame is refused, but it still never
        # reaches a handler.
        for payload in (
            {"t": MESSAGE_TYPE},
            {"t": MESSAGE_TYPE, "id": 42},
            {"t": MESSAGE_TYPE, "id": ""},
        ):
            routed = await self._dispatch(payload)
            self.assertFalse(routed["ok"], payload)
            self.assertEqual(routed["e"], "bad_frame", payload)
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.service.stats()["dispatched"], 0)

    async def test_duplicate_registration_is_refused(self):
        self.assertTrue(
            self.service.register("test.one", lambda args: None, cap=TEST_CAP)
        )
        self.assertFalse(
            self.service.register("test.one", lambda args: None, cap=TEST_CAP)
        )
        self.assertEqual(self.service.action_ids(), ["test.one"])
        self.assertTrue(self.service.unregister("test.one"))
        self.assertFalse(self.service.unregister("test.one"))

    async def test_handler_failure_does_not_kill_the_executor(self):
        def boom(_args):
            raise RuntimeError("feature exploded")

        self.service.register("test.boom", boom, cap=TEST_CAP)
        self.service.register(
            "test.after", lambda args: self.calls.append(args), cap=TEST_CAP
        )
        await self._dispatch({"t": MESSAGE_TYPE, "id": "test.boom"})
        self.assertTrue(await _wait_for(lambda: self.service.stats()["failed"] == 1))
        await self._dispatch({"t": MESSAGE_TYPE, "id": "test.after"})
        self.assertTrue(await _wait_for(lambda: self.calls))
        self.assertEqual(self.service.stats()["failures"], 1)

    async def test_handler_runs_on_the_dedicated_executor(self):
        """Not on the event loop, and not on the default executor."""
        names = []
        self.service.register(
            "test.who",
            lambda args: names.append(threading.current_thread().name),
            cap=TEST_CAP,
        )
        await self._dispatch({"t": MESSAGE_TYPE, "id": "test.who"})
        self.assertTrue(await _wait_for(lambda: names))
        self.assertTrue(names[0].startswith("zynk-feat-"), names)
        self.assertFalse(names[0].startswith("ThreadPoolExecutor"), names)

    async def test_dispatch_does_not_run_the_handler_inline(self):
        """The handler must not run on the caller's thread."""
        names = []
        self.service.register(
            "test.who",
            lambda args: names.append(threading.current_thread().name),
            cap=TEST_CAP,
        )
        await self._dispatch({"t": MESSAGE_TYPE, "id": "test.who"})
        self.assertEqual(names, [], "the handler ran on the dispatching thread")
        self.assertTrue(await _wait_for(lambda: names))


class ShutdownTest(unittest.TestCase):
    """The service must stop cleanly, quickly and reversibly."""

    @staticmethod
    def _dispatch(service, payload):
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(
                service.dispatch(payload, device_id=TEST_DEVICE)
            )
        finally:
            loop.close()

    @staticmethod
    def _service(**kwargs):
        """A started service with the test capability granted."""
        service = FeatureService(**kwargs)
        service.start()
        service.grant_capability(TEST_DEVICE, TEST_CAP)
        return service

    def test_start_and_stop_are_idempotent(self):
        service = FeatureService()
        self.assertTrue(service.start())
        self.assertFalse(service.start(), "a second start must be refused")
        self.assertTrue(service.running)
        self.assertTrue(service.stop())
        self.assertFalse(service.stop(), "a second stop must be refused")
        self.assertFalse(service.running)

    def test_stop_never_waits_for_a_hung_feature(self):
        service = self._service(workers=1)
        started = threading.Event()
        release = threading.Event()

        def hang(_args):
            started.set()
            release.wait(30)

        service.register("test.hang", hang, cap=TEST_CAP)
        try:
            self._dispatch(service, {"t": MESSAGE_TYPE, "id": "test.hang"})
            self.assertTrue(started.wait(5))
            began = time.monotonic()
            service.stop()
            elapsed = time.monotonic() - began
        finally:
            release.set()
        self.assertLess(elapsed, 1.0, "stop() must not wait for a hung feature")

    def test_stop_drops_work_that_never_started(self):
        service = self._service(workers=1, max_queue=8)
        started = threading.Event()
        release = threading.Event()
        ran = []

        def blocker(_args):
            started.set()
            release.wait(30)
            ran.append("blocker")

        def later(_args):
            ran.append("later")

        service.register("test.block", blocker, cap=TEST_CAP)
        service.register("test.later", later, cap=TEST_CAP)
        try:
            self._dispatch(service, {"t": MESSAGE_TYPE, "id": "test.block"})
            self.assertTrue(started.wait(5))
            for _ in range(3):
                self._dispatch(service, {"t": MESSAGE_TYPE, "id": "test.later"})
            service.stop()
            release.set()
            time.sleep(0.3)
        finally:
            release.set()
            service.stop()
        self.assertNotIn("later", ran, "queued work must not start during shutdown")

    def test_worker_threads_are_daemons(self):
        """A hung feature must not be able to keep the process alive."""
        service = self._service()
        service.register("test.noop", lambda _args: None, cap=TEST_CAP)
        try:
            self._dispatch(service, {"t": MESSAGE_TYPE, "id": "test.noop"})
            deadline = time.monotonic() + 5
            threads = []
            while time.monotonic() < deadline:
                threads = [
                    t for t in threading.enumerate() if t.name.startswith("zynk-feat-")
                ]
                if threads:
                    break
                time.sleep(0.01)
            self.assertTrue(threads, "the feature executor did not start")
            for thread in threads:
                self.assertTrue(thread.daemon, thread.name)
        finally:
            service.stop()

    @staticmethod
    def _feature_threads():
        return [t for t in threading.enumerate() if t.name.startswith("zynk-feat-")]

    def test_an_empty_service_costs_no_threads(self):
        """M2 budget: with no features enabled the plane costs no threads."""
        service = FeatureService()
        before = self._feature_threads()
        service.start()
        try:
            self.assertEqual(service.stats()["threads"], 0)
            self.assertEqual(self._feature_threads(), before)
        finally:
            service.stop()

    def test_the_service_can_be_restarted(self):
        service = FeatureService()
        service.register("test.echo", lambda _args: None, cap=TEST_CAP)
        service.start()
        service.grant_capability(TEST_DEVICE, TEST_CAP)
        self.assertTrue(
            self._dispatch(service, {"t": MESSAGE_TYPE, "id": "test.echo"})["ok"]
        )
        service.stop()
        service.start()
        self.assertTrue(service.running)
        self.assertTrue(
            self._dispatch(service, {"t": MESSAGE_TYPE, "id": "test.echo"})["ok"]
        )
        service.stop()


class FeaturePlaneTest(unittest.IsolatedAsyncioTestCase):
    """The server-side hooks: the dispatch tail and the feature pump."""

    async def asyncSetUp(self):
        self.started = await local.start_app(server, pin="135791")
        self.url = f"ws://127.0.0.1:{self.started['port']}/ws"
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20, connect=5)
        )
        self.service = server.FEATURES
        self.calls = []
        # The fingerprint of the phone that connects. A phone is only
        # identified by the hash of its token, so the test learns it from
        # the token the handshake handed out.
        self.device = None

    async def asyncTearDown(self):
        await self.session.close()
        await self.started["runner"].cleanup()

    def _register(self, action_id, handler, cap=TEST_CAP, grant=True, schema=None):
        """Register an action and grant the capability to the phone."""
        self.service.register(action_id, handler, cap=cap, args=schema)
        self.addCleanup(self.service.unregister, action_id)
        if grant and self.device:
            self.service.grant_capability(self.device, cap)
            self.addCleanup(self.service.revoke_capability, self.device, cap)

    async def _connect(self):
        ws, info = await probe._connect(
            self.session, probe._ws_url(self.url, pin="135791")
        )
        self.addAsyncCleanup(self._close, ws)
        token = info.get("token")
        if token:
            self.device = server.FEATURES.device_id(token)
        return ws, info

    @staticmethod
    async def _close(ws):
        try:
            await ws.close()
        except Exception:
            pass

    async def _await_frame(self, ws, predicate, timeout=5.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            msg = await asyncio.wait_for(ws.receive(), timeout)
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            if predicate(data):
                return data
        self.fail("no matching frame arrived")

    async def test_feature_frame_reaches_the_registry(self):
        ws, _ = await self._connect()
        self._register(
            "test.echo",
            lambda args: self.calls.append(args),
            schema={"v": (int, 0, 100)},
        )
        await ws.send_str(
            json.dumps({"t": MESSAGE_TYPE, "id": "test.echo", "args": {"v": 7}})
        )
        self.assertTrue(await _wait_for(lambda: self.calls))
        self.assertEqual(self.calls, [{"v": 7}])

    async def test_feature_frame_never_reaches_the_input_layer(self):
        """Message isolation: the feature plane and the input path are apart."""
        ws, _ = await self._connect()
        self._register("test.echo", lambda args: self.calls.append(args))
        await asyncio.sleep(0.05)          # let the connection settle
        before = {name: STUB.calls[name] for name in INJECTION_COUNTERS}
        await ws.send_str(
            json.dumps({"t": MESSAGE_TYPE, "id": "test.echo", "args": {}})
        )
        self.assertTrue(await _wait_for(lambda: self.calls))
        for name, count in before.items():
            self.assertEqual(STUB.calls[name], count, f"{name} moved")
        # The connection is untouched: it still injects input afterwards.
        await ws.send_str('{"t":"m","dx":9,"dy":-4}')
        self.assertTrue(
            await _wait_for(
                lambda: STUB.calls["move_mouse_raw"] > before["move_mouse_raw"]
            )
        )

    async def test_input_frame_never_reaches_a_feature(self):
        ws, _ = await self._connect()
        self._register("test.echo", lambda args: self.calls.append(args))
        await ws.send_str('{"t":"m","dx":9,"dy":-4}')
        await ws.send_str('{"t":"k","k":"ESC"}')
        self.assertTrue(
            await _wait_for(lambda: STUB.calls["move_mouse_raw"] > 0)
        )
        await asyncio.sleep(0.1)
        self.assertEqual(self.calls, [])

    async def test_unknown_frames_are_still_ignored(self):
        """The dispatch tail must not change how unknown frames behave."""
        ws, _ = await self._connect()
        await ws.send_str('{"t":"not_a_real_message"}')
        await ws.send_str("not json at all")
        ts = 4242.5
        await ws.send_str(json.dumps({"t": "ping", "ts": ts}))
        pong = await self._await_frame(ws, lambda d: d.get("t") == "pong")
        self.assertEqual(pong["ts"], ts)

    async def test_no_known_input_type_reaches_the_dispatcher(self):
        """The existing input protocol is untouched: every known type is
        still consumed by the input chain, so the dispatch tail never sees
        it."""
        seen = []
        original = self.service.dispatch

        async def spy(payload, *args, **kwargs):
            seen.append(payload.get("t"))
            return await original(payload, *args, **kwargs)

        self.service.dispatch = spy
        self.addCleanup(setattr, self.service, "dispatch", original)

        ws, _ = await self._connect()
        known = [
            {"t": "m", "dx": 1, "dy": 1},
            {"t": "s", "x": 0.1, "y": 0.1},
            {"t": "rs", "x": 0.1, "y": 0.1},
            {"t": "b", "b": "A", "d": True},
            {"t": "ax", "a": "throttle", "v": 0.5},
            {"t": "mb", "b": "left", "d": True},
            {"t": "mouse_down", "b": "left"},
            {"t": "mouse_up", "b": "left"},
            {"t": "double_click", "b": "left"},
            {"t": "pen", "x": 0.5, "y": 0.5},
            {"t": "w", "dx": 0, "dy": 1},
            {"t": "key", "vk": 65, "d": True},
            {"t": "combo", "vks": [65]},
            {"t": "txt", "s": "hello"},
            {"t": "clip", "s": "hello"},
            {"t": "k", "k": "ESC"},
        ]
        for frame in known:
            await ws.send_str(json.dumps(frame))
        await asyncio.sleep(0.2)
        self.assertEqual(seen, [], "a known input type reached the dispatcher")

        # An unknown type does reach it - and is still ignored there.
        await ws.send_str('{"t":"not_a_real_message"}')
        self.assertTrue(await _wait_for(lambda: seen == ["not_a_real_message"]))

    async def test_feature_pump_delivers_outbound_frames(self):
        """A published snapshot reaches the phone on its own queue."""
        ws, _ = await self._connect()
        self.assertTrue(await _wait_for(lambda: _pump_tasks()))
        self.service.publish("test.channel", {"hello": "world"})
        frame = await self._await_frame(ws, lambda d: d.get("t") == "feat")
        self.assertEqual(frame["k"], "test.channel")
        self.assertEqual(frame["v"], {"hello": "world"})
        self.assertGreaterEqual(frame["n"], 1)

    async def test_pump_cleanup_on_disconnect(self):
        """A disconnecting phone leaves no queue and no task behind."""
        ws, _ = await self._connect()
        self.assertTrue(await _wait_for(lambda: _pump_tasks()))
        self.assertGreaterEqual(self.service.stats()["clients"], 1)
        await ws.close()
        self.assertTrue(await _wait_for(lambda: not _pump_tasks()))
        self.assertEqual(self.service.stats()["clients"], 0)

    async def test_two_phones_get_their_own_pumps(self):
        """Each connection has its own queue, like the media bridge."""
        await self._connect()
        await self._connect()
        self.assertTrue(await _wait_for(lambda: len(_pump_tasks()) >= 2))
        self.assertGreaterEqual(self.service.stats()["clients"], 2)

    async def test_a_flood_of_failing_features_leaves_the_input_path_alone(self):
        """M2 acceptance: a feature raising 1000x/s does not affect input."""
        def boom(_args):
            raise RuntimeError("feature exploded")

        ws, _ = await self._connect()
        self._register("test.boom", boom)
        await asyncio.sleep(0.05)
        before = {name: STUB.calls[name] for name in INJECTION_COUNTERS}
        for _ in range(1000):
            await ws.send_str(json.dumps({"t": MESSAGE_TYPE, "id": "test.boom"}))
        # Input still works while the feature plane is on fire.
        await ws.send_str('{"t":"m","dx":9,"dy":-4}')
        self.assertTrue(
            await _wait_for(
                lambda: STUB.calls["move_mouse_raw"] > before["move_mouse_raw"]
            )
        )
        self.assertTrue(await _wait_for(lambda: self.service.stats()["failed"] > 0))

    async def test_a_dead_service_leaves_the_input_path_working(self):
        """M2 acceptance: a dead feature plane must not take the input with it."""
        ws, _ = await self._connect()
        await asyncio.sleep(0.05)
        before = STUB.calls["move_mouse_raw"]
        self.service.stop()
        await ws.send_str('{"t":"m","dx":9,"dy":-4}')
        self.assertTrue(
            await _wait_for(lambda: STUB.calls["move_mouse_raw"] > before)
        )


class ServiceLifecycleTest(unittest.IsolatedAsyncioTestCase):
    """The service follows the app's lifetime."""

    async def test_service_runs_while_the_app_runs(self):
        started = await local.start_app(server, pin="135792")
        try:
            self.assertTrue(server.FEATURES.running)
        finally:
            await started["runner"].cleanup()
        self.assertFalse(server.FEATURES.running)
        self.assertEqual(server.FEATURES.stats()["clients"], 0)
        self.assertEqual(server.FEATURES.stats()["threads"], 0)


if __name__ == "__main__":
    unittest.main()
