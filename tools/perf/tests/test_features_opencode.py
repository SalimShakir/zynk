"""Focused tests for M5-P1 - the read-only OpenCode source.

What is checked here:

  * **Discovery** - the registration file in the XDG state directory is
    the whole discovery contract, and a missing or broken file simply
    means "OpenCode is not running".
  * **Loopback only** - a registration that names any other host is
    refused, so a tampered file cannot point Zynk somewhere else.
  * **Authentication** - the service is called with the password from
    the registration file, and the password is never stored or logged.
  * **Event mapping** - the OpenCode events become the small internal
    format, and an event type Zynk does not know is ignored.
  * **Redaction** - no title, no full path, no provider body and no raw
    frame ever reaches a phone.
  * **Permission gating** - events reach a granted phone and nobody
    else; a revoked grant stops them.
  * **Reconnection and shutdown** - a dropped connection is retried with
    a bounded backoff, and stopping the source closes everything.
  * **Dormancy** - with no waiting phone there is no thread and no
    connection at all.

Nothing here touches a real OpenCode: the registration file is a
temporary file and the service is a local fake that speaks SSE.
"""

import asyncio
import json
import os
import shutil
import tempfile
import threading
import unittest

from aiohttp import web

from features import CAP_DEVACTIVITY, FeatureService
from features.sources import opencode as oc


async def _wait_for(predicate, timeout=10.0):
    """Wait for a condition that another thread will satisfy."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


class FakeOpenCode:
    """A fake OpenCode service: an SSE endpoint on the loopback.

    It records what the source asked for, and lets the test push raw
    bytes at the client - so malformed frames and heartbeats can be
    tested exactly as they arrive.
    """

    def __init__(self):
        self.app = web.Application()
        self.app.router.add_get("/api/event", self._events)
        self.runner = None
        self.port = None
        self.requests = []          # one entry per connection
        self._clients = []

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    async def start(self):
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self.url

    async def stop(self):
        self.disconnect()
        # Let the open handlers finish and any pending accept land
        # while the server is still listening. Closing the server
        # underneath a half-open connection is noisy and pointless.
        await asyncio.sleep(0.05)
        if self.runner is not None:
            await self.runner.cleanup()

    async def _events(self, request):
        queue = asyncio.Queue()
        self._clients.append(queue)
        self.requests.append({
            "types": request.query.getall("types"),
            "auth": request.headers.get("Authorization"),
        })
        resp = web.StreamResponse(
            status=200,
            headers={"Content-Type": "text/event-stream"},
        )
        await resp.prepare(request)
        try:
            # The real service always sends this, even for a filtered
            # stream, and it is not an event Zynk maps.
            await resp.write(
                b'data: {"id":"evt_0","type":"server.connected","data":{}}\n\n'
            )
            while True:
                item = await queue.get()
                if item is None:
                    break
                await resp.write(item)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return resp

    async def send(self, payload):
        """Push one chunk at every connected client."""
        if isinstance(payload, (dict, list)):
            payload = (
                "data: " + json.dumps(payload) + "\n\n"
            ).encode("utf-8")
        for queue in list(self._clients):
            queue.put_nowait(payload)

    def disconnect(self):
        """Drop every open connection."""
        for queue in list(self._clients):
            queue.put_nowait(None)
        self._clients = []

    @property
    def connections(self):
        return len(self.requests)


def write_registration(directory, url, password="opencode-secret"):
    """Write a registration file into `<directory>/opencode/service.json`."""
    folder = os.path.join(directory, "opencode")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "service.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "id": "fake-service",
                "version": "2.2.7",
                "url": url,
                "pid": 4242,
                "password": password,
            },
            fh,
        )
    return path


class RegistrationTest(unittest.TestCase):
    """The registration file: the whole discovery contract."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zynk-oc-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def test_the_state_path_follows_xdg(self):
        old = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self.dir
        self.addCleanup(self._restore_xdg, old)
        path = oc.registration_path()
        self.assertEqual(
            path, os.path.join(self.dir, "opencode", "service.json")
        )

    def _restore_xdg(self, old):
        if old is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = old

    def test_the_default_state_path_is_the_local_state_directory(self):
        old = os.environ.pop("XDG_STATE_HOME", None)
        self.addCleanup(self._restore_xdg, old)
        path = oc.registration_path()
        self.assertTrue(path.endswith(os.path.join("opencode", "service.json")))
        self.assertIn(".local", path)

    def test_a_good_registration_is_read(self):
        path = write_registration(self.dir, "http://127.0.0.1:28894")
        found = oc.read_registration(path)
        self.assertIsNotNone(found)
        url, password = found
        self.assertEqual(url, "http://127.0.0.1:28894")
        self.assertEqual(password, "opencode-secret")

    def test_a_missing_registration_is_not_an_error(self):
        self.assertIsNone(
            oc.read_registration(os.path.join(self.dir, "nope.json"))
        )

    def test_a_malformed_registration_is_not_an_error(self):
        path = os.path.join(self.dir, "broken.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json at all")
        self.assertIsNone(oc.read_registration(path))

    def test_a_registration_without_a_url_is_refused(self):
        path = os.path.join(self.dir, "nourl.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"password": "x"}, fh)
        self.assertIsNone(oc.read_registration(path))


class LoopbackTest(unittest.TestCase):
    """Only this machine is ever contacted."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="zynk-oc-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _refused(self, url):
        path = write_registration(self.dir, url)
        return oc.read_registration(path)

    def test_a_lan_address_is_refused(self):
        self.assertIsNone(self._refused("http://192.168.1.10:4096"))

    def test_a_public_address_is_refused(self):
        self.assertIsNone(self._refused("http://8.8.8.8:80"))

    def test_a_hostname_is_refused(self):
        self.assertIsNone(self._refused("http://opencode.example.com:4096"))

    def test_a_non_http_scheme_is_refused(self):
        self.assertIsNone(self._refused("file:///etc/passwd"))

    def test_credentials_in_the_url_are_refused(self):
        self.assertIsNone(
            self._refused("http://user:pass@127.0.0.1:4096")
        )

    def test_localhost_is_allowed(self):
        self.assertIsNotNone(self._refused("http://localhost:4096"))

    def test_the_loopback_address_is_allowed(self):
        self.assertIsNotNone(self._refused("http://127.0.0.1:4096"))

    def test_a_whole_loopback_range_is_allowed(self):
        self.assertIsNotNone(self._refused("http://127.0.0.5:4096"))

    def test_ipv6_loopback_is_allowed(self):
        self.assertIsNotNone(self._refused("http://[::1]:4096"))

    def test_a_name_that_only_looks_local_is_refused(self):
        self.assertIsNone(self._refused("http://localhost.evil.com:4096"))


class SourceTestCase(unittest.IsolatedAsyncioTestCase):
    """A source, a fake service and a phone that may or may not be
    allowed to hear about the events."""

    async def asyncSetUp(self):
        self.dir = tempfile.mkdtemp(prefix="zynk-oc-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.fake = FakeOpenCode()
        await self.fake.start()
        self.addAsyncCleanup(self.fake.stop)
        self.registration = write_registration(self.dir, self.fake.url)

        self.service = FeatureService()
        self.service.start()
        self.addAsyncCleanup(self.service.stop)

        self.source = oc.OpenCodeSource(self.service, path=self.registration)
        self.source.start()
        self.addAsyncCleanup(self.source.stop)

        self.queue = asyncio.Queue(maxsize=32)
        self.device = "0123456789abcdef"
        self.connection = self.service.attach(self.queue, device_id=self.device)

    def grant(self):
        self.service.grant_capability(self.device, CAP_DEVACTIVITY)
        self.addCleanup(
            self.service.revoke_capability, self.device, CAP_DEVACTIVITY
        )

    async def _connected(self, timeout=10.0):
        """Wait until the source has connected to the fake service."""
        return await _wait_for(
            lambda: self.fake.connections >= 1, timeout=timeout
        )

    async def _frames(self, timeout=10.0):
        """Every event that arrived, as a list."""
        out = []
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return out
            try:
                raw = await asyncio.wait_for(self.queue.get(), remaining)
            except asyncio.TimeoutError:
                return out
            out.append(json.loads(raw))

    async def _wait_for_event(self, timeout=10.0):
        """Wait for one event and return it."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            raw = await asyncio.wait_for(self.queue.get(), timeout)
            frame = json.loads(raw)
            if frame.get("t") == "feat":
                return frame["v"]
        return None


class AuthenticationTest(SourceTestCase):
    """The service is called with its own credential."""

    async def test_the_password_is_sent_as_basic_auth(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 1)
        )
        expected = oc.auth_headers("opencode-secret")["Authorization"]
        self.assertEqual(self.fake.requests[0]["auth"], expected)

    async def test_the_event_types_are_filtered_server_side(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 1)
        )
        types = self.fake.requests[0]["types"]
        self.assertEqual(sorted(types), sorted(oc.EVENT_TYPES))
        # Repeated query parameters, never one comma-joined list.
        self.assertTrue(all("," not in name for name in types))

    async def test_the_password_never_appears_in_a_published_event(self):
        self.grant()
        self.assertTrue(await self._connected())
        await self.fake.send({
            "id": "evt_1",
            "type": "session.created",
            "created": 1700000000000,
            "location": {"directory": "C:\\Users\\space\\Projects\\Secret"},
            "data": {
                "sessionID": "ses_abc",
                "password": "opencode-secret",
            },
        })
        event = await self._wait_for_event()
        self.assertIsNotNone(event)
        blob = json.dumps(event)
        # The credential never leaves the process, and the directory
        # never leaves the machine: only the project's own name does.
        self.assertNotIn("opencode-secret", blob)
        self.assertNotIn("Users", blob)
        self.assertNotIn("Projects", blob)
        self.assertNotIn("\\", blob)
        self.assertEqual(event["project"], "Secret")


class EventMappingTest(SourceTestCase):
    """The OpenCode events become the small internal format."""

    async def _publish(self, frame):
        # The fake drops what it is given while nobody is connected,
        # so wait for the source to arrive before pushing an event.
        self.assertTrue(await self._connected())
        await self.fake.send(frame)
        return await self._wait_for_event()

    async def test_a_new_session_becomes_a_running_event(self):
        self.grant()
        event = await self._publish({
            "id": "evt_1",
            "type": "session.created",
            "created": 1700000000000,
            "location": {"directory": "C:\\work\\Zynk"},
            "data": {"sessionID": "ses_abc123"},
        })
        self.assertEqual(event["source"], "opencode")
        self.assertEqual(event["kind"], "running")
        self.assertEqual(event["session"], "ses_abc123")
        self.assertEqual(event["project"], "Zynk")
        self.assertEqual(event["at"], 1700000000000)

    async def test_a_project_becomes_a_project_event(self):
        self.grant()
        event = await self._publish({
            "id": "evt_2",
            "type": "project.updated",
            "created": 1700000000001,
            "location": {"directory": "C:\\work\\Zynk"},
            "data": {"canonical": "C:\\work\\Zynk"},
        })
        self.assertEqual(event["kind"], "project")
        self.assertEqual(event["project"], "Zynk")

    async def test_a_busy_session_is_progress(self):
        self.grant()
        event = await self._publish({
            "id": "evt_3",
            "type": "session.status",
            "created": 1700000000002,
            "data": {"sessionID": "ses_1", "status": {"type": "busy"}},
        })
        self.assertEqual(event["kind"], "running")

    async def test_an_idle_session_is_waiting(self):
        self.grant()
        event = await self._publish({
            "id": "evt_4",
            "type": "session.idle",
            "created": 1700000000003,
            "data": {"sessionID": "ses_1"},
        })
        self.assertEqual(event["kind"], "waiting")

    async def test_a_permission_request_is_waiting(self):
        self.grant()
        event = await self._publish({
            "id": "evt_5",
            "type": "permission.asked",
            "created": 1700000000004,
            "data": {
                "sessionID": "ses_1",
                "action": "bash",
                "message": "run rm -rf /",
            },
        })
        self.assertEqual(event["kind"], "waiting")
        self.assertEqual(event["detail"], "permission")
        # The request's own text is content and is not published.
        self.assertNotIn("rm -rf", json.dumps(event))

    async def test_a_form_is_waiting(self):
        self.grant()
        event = await self._publish({
            "id": "evt_6",
            "type": "form.created",
            "created": 1700000000005,
            "data": {"form": {"id": "frm_1", "title": "Pick one"}},
        })
        self.assertEqual(event["kind"], "waiting")
        self.assertEqual(event["detail"], "form")
        self.assertNotIn("Pick one", json.dumps(event))

    async def test_a_success_is_done(self):
        self.grant()
        event = await self._publish({
            "id": "evt_7",
            "type": "session.execution.succeeded",
            "created": 1700000000006,
            "data": {"sessionID": "ses_1"},
        })
        self.assertEqual(event["kind"], "done")

    async def test_a_failure_is_an_error(self):
        self.grant()
        event = await self._publish({
            "id": "evt_8",
            "type": "session.execution.failed",
            "created": 1700000000007,
            "data": {
                "sessionID": "ses_1",
                "error": {
                    "type": "ProviderAuthError",
                    "message": "token sk-live-abcdef is invalid",
                    "response": {"body": "{\"secret\":\"hunter2\"}"},
                },
            },
        })
        self.assertEqual(event["kind"], "error")
        # Only the category survives. The message and the provider body
        # are content and are never read.
        self.assertEqual(event["detail"], "ProviderAuthError")
        blob = json.dumps(event)
        self.assertNotIn("sk-live-abcdef", blob)
        self.assertNotIn("hunter2", blob)

    async def test_a_tool_failure_is_an_error(self):
        self.grant()
        event = await self._publish({
            "id": "evt_9",
            "type": "session.tool.failed",
            "created": 1700000000008,
            "data": {
                "sessionID": "ses_1",
                "error": {"type": "ToolError", "message": "boom"},
            },
        })
        self.assertEqual(event["kind"], "error")

    async def test_an_unknown_event_type_is_ignored(self):
        self.grant()
        self.assertTrue(await self._connected())
        await self.fake.send({
            "id": "evt_10",
            "type": "session.reasoning.delta",
            "created": 1700000000009,
            "data": {"sessionID": "ses_1", "delta": "thinking hard"},
        })
        # The service's own `server.connected` frame is ignored too.
        await self.fake.send({
            "id": "evt_11",
            "type": "some.future.event",
            "created": 1700000000010,
            "data": {"whatever": True},
        })
        await self.fake.send({
            "id": "evt_12",
            "type": "session.created",
            "created": 1700000000011,
            "data": {"sessionID": "ses_late"},
        })
        event = await self._wait_for_event()
        self.assertIsNotNone(event)
        # Only the mapped event arrived.
        self.assertEqual(event["session"], "ses_late")

    async def test_a_malformed_frame_is_ignored(self):
        self.grant()
        self.assertTrue(await self._connected())
        await self.fake.send(b"data: {not json at all\n\n")
        await self.fake.send(b"data: [1, 2, 3]\n\n")
        await self.fake.send(b"data: {\"type\": 42}\n\n")
        await self.fake.send({
            "id": "evt_13",
            "type": "session.created",
            "created": 1700000000012,
            "data": {"sessionID": "ses_after_garbage"},
        })
        event = await self._wait_for_event()
        self.assertIsNotNone(event)
        self.assertEqual(event["session"], "ses_after_garbage")
        self.assertGreaterEqual(self.source.stats()["malformed"], 3)

    async def test_a_heartbeat_is_not_an_event(self):
        self.grant()
        self.assertTrue(await self._connected())
        await self.fake.send(b": heartbeat\n\n")
        await self.fake.send({
            "id": "evt_14",
            "type": "session.created",
            "created": 1700000000013,
            "data": {"sessionID": "ses_after_heartbeat"},
        })
        event = await self._wait_for_event()
        self.assertIsNotNone(event)
        self.assertEqual(event["session"], "ses_after_heartbeat")
        self.assertGreaterEqual(self.source.stats()["heartbeats"], 1)

    async def test_an_event_without_a_usable_payload_is_ignored(self):
        self.grant()
        self.assertTrue(await self._connected())
        await self.fake.send({
            "id": "evt_15",
            "type": "session.created",
            "created": 1700000000014,
            "data": "not an object",
        })
        await self.fake.send({
            "id": "evt_16",
            "type": "session.created",
            "created": 1700000000015,
            "data": {"sessionID": "ses_final"},
        })
        event = await self._wait_for_event()
        self.assertIsNotNone(event)
        self.assertEqual(event["session"], "ses_final")


class NormalizeTest(unittest.TestCase):
    """The mapping on its own, with no server involved."""

    def test_an_unknown_event_type_maps_to_nothing(self):
        self.assertIsNone(oc.normalize("session.reasoning.delta", {}))

    def test_a_status_without_a_known_type_maps_to_nothing(self):
        self.assertIsNone(
            oc.normalize("session.status", {"data": {"status": {}}})
        )

    def test_the_kind_vocabulary_is_closed(self):
        for event_type in oc.EVENT_TYPES:
            kind = oc._KIND_BY_EVENT.get(event_type)
            if kind is None:
                continue
            self.assertIn(kind, oc.KINDS, event_type)

    def test_a_basename_is_never_a_path(self):
        self.assertEqual(
            oc.safe_basename("C:\\Users\\space\\Projects\\Zynk"), "Zynk"
        )
        self.assertEqual(oc.safe_basename("/home/me/Zynk"), "Zynk")
        self.assertEqual(oc.safe_basename(""), "")
        self.assertEqual(oc.safe_basename(None), "")

    def test_a_token_is_sanitised_and_bounded(self):
        self.assertEqual(oc.safe_token("ses_abc-123.XYZ"), "ses_abc-123.XYZ")
        self.assertEqual(oc.safe_token("a b c"), "abc")
        self.assertEqual(oc.safe_token("x" * 500), "x" * oc.MAX_TOKEN)
        self.assertEqual(oc.safe_token(None), "")
        self.assertEqual(oc.safe_token(42), "")

    def test_an_event_is_bounded(self):
        event = oc.normalize(
            "session.created",
            {
                "created": 1700000000000,
                "location": {"directory": "C:\\" + "x" * 5000},
                "data": {"sessionID": "s" * 5000},
            },
        )
        self.assertLessEqual(oc.event_size(event), oc.MAX_EVENT_BYTES)

    def test_a_path_is_never_published_whole(self):
        event = oc.normalize(
            "session.created",
            {
                "location": {"directory": "C:\\Users\\space\\Projects\\Secret"},
                "data": {"sessionID": "ses_1"},
            },
        )
        # Only the last component survives: no separators, no drive,
        # no directories.
        self.assertNotIn("\\", event["project"])
        self.assertNotIn("/", event["project"])
        self.assertNotIn("Users", event["project"])
        self.assertNotIn("Projects", event["project"])
        self.assertEqual(event["project"], "Secret")


class PermissionGateTest(SourceTestCase):
    """Only a phone the owner granted may hear about the events."""

    async def test_no_event_reaches_a_phone_without_the_grant(self):
        # No grant: the source never even connects.
        self.assertTrue(
            await _wait_for(lambda: not self.source.stats()["running"])
        )
        await asyncio.sleep(0.2)
        self.assertFalse(self.source.stats()["running"])
        self.assertEqual(self.fake.connections, 0)
        await self.fake.send({
            "id": "evt_1",
            "type": "session.created",
            "data": {"sessionID": "ses_1"},
        })
        self.assertEqual(await self._frames(timeout=0.5), [])

    async def test_a_granted_phone_receives_the_event(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 1)
        )
        await self.fake.send({
            "id": "evt_2",
            "type": "session.created",
            "created": 1700000000000,
            "data": {"sessionID": "ses_1"},
        })
        event = await self._wait_for_event()
        self.assertIsNotNone(event)
        self.assertEqual(event["session"], "ses_1")

    async def test_a_second_phone_without_the_grant_gets_nothing(self):
        self.grant()
        other_queue = asyncio.Queue(maxsize=32)
        other_device = "fedcba9876543210"
        self.service.attach(other_queue, device_id=other_device)
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 1)
        )
        await self.fake.send({
            "id": "evt_3",
            "type": "session.created",
            "created": 1700000000000,
            "data": {"sessionID": "ses_1"},
        })
        event = await self._wait_for_event()
        self.assertIsNotNone(event)
        await asyncio.sleep(0.2)
        self.assertTrue(other_queue.empty())

    async def test_revoking_the_grant_stops_the_events(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 1)
        )
        await self.fake.send({
            "id": "evt_4",
            "type": "session.created",
            "created": 1700000000000,
            "data": {"sessionID": "ses_before"},
        })
        event = await self._wait_for_event()
        self.assertEqual(event["session"], "ses_before")

        self.service.revoke_capability(self.device, CAP_DEVACTIVITY)

        await self.fake.send({
            "id": "evt_5",
            "type": "session.created",
            "created": 1700000000001,
            "data": {"sessionID": "ses_after"},
        })
        await asyncio.sleep(0.3)
        self.assertEqual(await self._frames(timeout=0.5), [])


class DormancyTest(SourceTestCase):
    """No waiting phone, no thread and no connection."""

    async def test_arming_starts_nothing(self):
        self.assertTrue(self.source.armed)
        await asyncio.sleep(0.2)
        self.assertFalse(self.source.stats()["running"])
        self.assertEqual(self.fake.connections, 0)

    async def test_the_worker_starts_when_a_phone_wants_events(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.source.stats()["running"])
        )
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 1)
        )

    async def test_the_worker_stops_when_the_phone_goes_away(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.source.stats()["running"])
        )
        self.service.detach(self.connection)
        self.assertTrue(
            await _wait_for(lambda: not self.source.stats()["running"])
        )

    async def test_the_worker_stops_when_the_grant_is_withdrawn(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.source.stats()["running"])
        )
        self.service.revoke_capability(self.device, CAP_DEVACTIVITY)
        self.assertTrue(
            await _wait_for(lambda: not self.source.stats()["running"])
        )

    async def test_the_worker_comes_back_when_the_phone_returns(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.source.stats()["running"])
        )
        self.service.detach(self.connection)
        self.assertTrue(
            await _wait_for(lambda: not self.source.stats()["running"])
        )
        self.connection = self.service.attach(
            self.queue, device_id=self.device
        )
        self.assertTrue(
            await _wait_for(lambda: self.source.stats()["running"])
        )

    async def test_the_worker_thread_is_a_daemon(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.source.stats()["running"])
        )
        names = [t.name for t in threading.enumerate()]
        self.assertIn("zynk-opencode", names)
        for thread in threading.enumerate():
            if thread.name == "zynk-opencode":
                self.assertTrue(thread.daemon)


class ReconnectionTest(SourceTestCase):
    """A broken connection is retried, with a bounded backoff."""

    async def test_the_source_reconnects_after_a_drop(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 1)
        )
        self.fake.disconnect()
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 2)
        )
        # And the new connection still works.
        await self.fake.send({
            "id": "evt_1",
            "type": "session.created",
            "created": 1700000000000,
            "data": {"sessionID": "ses_after_reconnect"},
        })
        event = await self._wait_for_event()
        self.assertIsNotNone(event)
        self.assertEqual(event["session"], "ses_after_reconnect")

    async def test_the_backoff_is_bounded_and_exponential(self):
        source = oc.OpenCodeSource(self.service, path=self.registration)
        self.assertEqual(source._backoff(0), oc.RECONNECT_BASE)
        self.assertEqual(source._backoff(1), oc.RECONNECT_BASE * 2)
        self.assertEqual(source._backoff(2), oc.RECONNECT_BASE * 4)
        self.assertEqual(source._backoff(99), oc.RECONNECT_MAX)
        self.assertLessEqual(source._backoff(99), oc.RECONNECT_MAX)

    async def test_a_missing_registration_does_not_crash_the_worker(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.source.stats()["running"])
        )
        os.remove(self.registration)
        await asyncio.sleep(0.5)
        self.assertTrue(self.source.stats()["running"])
        # And it recovers when the file comes back.
        write_registration(self.dir, self.fake.url)
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 1)
        )


class ShutdownTest(SourceTestCase):
    """Stopping is clean and bounded."""

    async def test_stopping_closes_the_connection(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 1)
        )
        self.source.stop()
        self.assertFalse(self.source.stats()["running"])
        self.assertTrue(self.source.stats()["armed"] is False)

    async def test_stopping_without_a_phone_is_harmless(self):
        self.source.stop()
        self.assertFalse(self.source.stats()["running"])

    async def test_stopping_twice_is_harmless(self):
        self.grant()
        self.source.stop()
        self.source.stop()
        self.assertFalse(self.source.stats()["running"])

    async def test_the_worker_is_not_left_behind(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.source.stats()["running"])
        )
        self.source.stop()
        names = [t.name for t in threading.enumerate()]
        self.assertNotIn("zynk-opencode", names)

    async def test_a_stopped_source_publishes_nothing_more(self):
        self.grant()
        self.assertTrue(
            await _wait_for(lambda: self.fake.connections >= 1)
        )
        self.source.stop()
        await self.fake.send({
            "id": "evt_1",
            "type": "session.created",
            "created": 1700000000000,
            "data": {"sessionID": "ses_late"},
        })
        await asyncio.sleep(0.3)
        self.assertEqual(await self._frames(timeout=0.5), [])


if __name__ == "__main__":
    unittest.main()
