"""M2.5A pairing-security regression tests.

Scope (docs/M2_5A_PAIRING_SECURITY.md): the PIN must not leak to
unauthenticated clients, PIN guessing must be bounded, expired/rotated PINs
must be dead, device tokens must keep working exactly as before, and foreign
Origin/Host headers must not reach the pairing code.

Everything runs against the real `ws_handler` and the real app object with the
input layer stubbed (tools/perf/stub.py) and the trusted-device store pointed
at a throwaway directory, so nothing here touches the owner's pairings, the
operating system or a real PIN.
"""

import asyncio
import contextlib
import io
import json
import re
import threading
import time
import unittest

import aiohttp

import server
from tools.perf import local, stub as stub_mod

TEST_PIN = "135790"
STUB = None


def setUpModule():
    global STUB
    # The stubs are what keep simulated traffic away from the OS; this module
    # is itself the harness, so it installs them without the env guard.
    STUB = stub_mod.InputStub().install(server, require_env=False)
    STUB.selftest()


class FakeClock:
    """Stand-in for `server._CLOCK` so expiry and lockout need no sleeping."""

    def __init__(self, start=10000.0):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class FakeRequest:
    """Just enough of an aiohttp request for the local-client predicate."""

    def __init__(self, remote):
        self.remote = remote


class PairingSecurityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = FakeClock()
        self._real_clock = server._CLOCK
        server._CLOCK = self.clock
        server.PIN_THROTTLE.reset()
        self._real_is_local = server.is_local_client
        self.started = await local.start_app(server, pin=TEST_PIN)
        # Keep generated QR images out of the source tree.
        self._real_data_dir = server.DATA_DIR
        server.DATA_DIR = self.started["tmpdir"]
        self._real_qr_pin = server._QR_PIN
        server._QR_PIN = None
        self.port = self.started["port"]
        self.http = f"http://127.0.0.1:{self.port}"
        self.ws_url = f"ws://127.0.0.1:{self.port}/ws"
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20, connect=5)
        )
        self._open = []

    async def asyncTearDown(self):
        for ws in self._open:
            try:
                await ws.close()
            except Exception:
                pass
        await self.session.close()
        await self.started["runner"].cleanup()
        server.is_local_client = self._real_is_local
        server.DATA_DIR = self._real_data_dir
        server._QR_PIN = self._real_qr_pin
        server._CLOCK = self._real_clock
        server.PIN_THROTTLE.reset()

    # -- helpers --------------------------------------------------------
    async def _pair(self, pin=None, headers=None, query="pin"):
        url = self.ws_url
        if pin is not None:
            url = f"{url}?{query}={pin}"
        ws = await self.session.ws_connect(url, headers=headers, heartbeat=None, timeout=5)
        self._open.append(ws)
        info = {"token": None, "slot": None}
        while info["slot"] is None:
            msg = await ws.receive(timeout=5)
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise AssertionError(
                    f"unexpected frame {msg.type} (close {ws.close_code})"
                )
            data = json.loads(msg.data)
            kind = data.get("t")
            if kind == "auth":
                if not data.get("ok"):
                    raise AssertionError(f"auth rejected: {data}")
                info["token"] = data.get("tok") or info["token"]
            elif kind == "hello":
                info["slot"] = data.get("slot")
            else:
                raise AssertionError(f"unexpected message {data}")
        return info

    async def _close_code(self, pin=None, headers=None, query="pin"):
        """Connect, wait for the server to hang up, return the close code."""
        url = self.ws_url if pin is None else f"{self.ws_url}?{query}={pin}"
        ws = await self.session.ws_connect(url, headers=headers, heartbeat=None, timeout=5)
        try:
            while True:
                msg = await ws.receive(timeout=5)
                if msg.type == aiohttp.WSMsgType.CLOSE:
                    return msg.data or ws.close_code
                if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    return ws.close_code
        finally:
            await ws.close()

    async def _close_code_auth(self, pin=None, token=None):
        """Reject path of the in-socket auth message (what index.html sends)."""
        ws = await self.session.ws_connect(self.ws_url, heartbeat=None, timeout=5)
        try:
            msg = {"t": "auth"}
            if pin:
                msg["pin"] = pin
            if token:
                msg["token"] = token
            await ws.send_str(json.dumps(msg))
            while True:
                frame = await ws.receive(timeout=5)
                if frame.type == aiohttp.WSMsgType.CLOSE:
                    return frame.data or ws.close_code
                if frame.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    return ws.close_code
        finally:
            await ws.close()

    async def _status(self, path, headers=None):
        async with self.session.get(self.http + path, headers=headers) as resp:
            body = await resp.read()
            return resp.status, body.decode("utf-8", "replace")

    async def _fail_pin(self, times=1):
        for _ in range(times):
            self.assertEqual(await self._close_code("000000"), 4003)

    # -- 1. unauthenticated /qr -----------------------------------------
    async def test_qr_pages_are_denied_to_remote_clients(self):
        async def remote(_request):
            return False

        server.is_local_client = remote
        for path in ("/qr", "/qr.png"):
            status, body = await self._status(path)
            self.assertEqual(status, 403, path)
            self.assertNotIn(TEST_PIN, body, f"{path} leaked the PIN")

    async def test_qr_pages_are_served_to_the_pc_itself(self):
        status, body = await self._status("/qr")
        self.assertEqual(status, 200)
        self.assertIn(TEST_PIN, body)
        status, _ = await self._status("/qr.png")
        self.assertEqual(status, 200)

    async def test_local_client_predicate(self):
        self.assertTrue(await server.is_local_client(FakeRequest("127.0.0.1")))
        self.assertTrue(await server.is_local_client(FakeRequest("::1")))

        real = server._local_addresses
        server._local_addresses = lambda: frozenset({"192.168.1.42"})
        try:
            self.assertTrue(await server.is_local_client(FakeRequest("192.168.1.42")))
            self.assertFalse(await server.is_local_client(FakeRequest("192.168.1.43")))
            self.assertFalse(await server.is_local_client(FakeRequest("")))
            self.assertFalse(await server.is_local_client(FakeRequest("evil.example.com")))
        finally:
            server._local_addresses = real

    # -- 2. valid / invalid pairing -------------------------------------
    async def test_valid_pin_pairs_and_gets_a_device_token(self):
        info = await self._pair(TEST_PIN)
        self.assertTrue(info["token"], "fresh pairing must issue a device token")
        self.assertIsInstance(info["slot"], int)
        self.assertTrue(server.check_device_token(info["token"]))

    async def test_invalid_pin_is_rejected_with_4003_and_issues_nothing(self):
        self.assertEqual(await self._close_code("111112"), 4003)
        self.assertEqual(server._load_trusted_devices(), {})

    async def test_repeated_wrong_pins_never_pair(self):
        await self._fail_pin(5)
        self.assertEqual(server._load_trusted_devices(), {})
        info = await self._pair(TEST_PIN)
        self.assertTrue(info["token"])

    # -- 3. PIN lifetime / rotation -------------------------------------
    async def test_expired_pin_rotates_and_the_old_pin_dies(self):
        old = server.pairing_pin()
        self.clock.advance(server.PIN_TTL + 1)
        new = server.pairing_pin()
        self.assertNotEqual(old, new)
        self.assertRegex(new, r"^\d{6}$")
        self.assertEqual(await self._close_code(old), 4003)
        info = await self._pair(new)
        self.assertTrue(info["token"])

    async def test_pin_stays_valid_inside_its_lifetime(self):
        first = server.pairing_pin()
        self.clock.advance(server.PIN_TTL - 1)
        self.assertEqual(server.pairing_pin(), first)
        info = await self._pair(first)
        self.assertTrue(info["token"])

    async def test_explicit_new_pin_invalidates_the_previous_one(self):
        server.set_pairing_pin("246810")
        self.assertEqual(await self._close_code(TEST_PIN), 4003)
        info = await self._pair("246810")
        self.assertTrue(info["token"])

    async def test_revoking_phones_rotates_the_pin(self):
        info = await self._pair(TEST_PIN)
        token = info["token"]
        server.revoke_trusted_devices()
        self.assertNotEqual(server.pairing_pin(), TEST_PIN)
        self.assertEqual(await self._close_code_auth(token=token), 4001)
        self.assertEqual(await self._close_code(TEST_PIN), 4003)
        self.assertTrue((await self._pair(server.pairing_pin()))["token"])

    async def test_fresh_pairing_replaces_the_qr_the_pc_serves(self):
        self.clock.advance(server.PIN_TTL + 1)
        current = server.pairing_pin()  # rotates; qr.png is now stale
        self.assertTrue(server._qr_stale())
        status, _ = await self._status("/qr.png")
        self.assertEqual(status, 200)
        self.assertFalse(server._qr_stale())
        self.assertEqual(server._QR_PIN, current)

    # -- 4. rate limiting ------------------------------------------------
    async def test_lockout_after_the_failure_budget(self):
        await self._fail_pin(server.PIN_MAX_FAILURES)
        ip = "127.0.0.1"
        self.assertTrue(server.PIN_THROTTLE.blocked(ip))
        # Locked out, so even the correct PIN is refused - and with the same
        # close code as a wrong PIN, so the lockout is not an oracle.
        self.assertEqual(await self._close_code(TEST_PIN), 4003)
        self.assertEqual(server._load_trusted_devices(), {})

    async def test_lockout_expires_and_pairing_works_again(self):
        await self._fail_pin(server.PIN_MAX_FAILURES)
        self.assertEqual(await self._close_code(TEST_PIN), 4003)
        self.clock.advance(server.PIN_LOCKOUT + 1)
        self.assertFalse(server.PIN_THROTTLE.blocked("127.0.0.1"))
        # The PIN itself also expired while the address was locked; re-arming it
        # must not shorten the lockout, so this also proves the two are
        # independent (rotating the PIN is not a way to reset the budget).
        server.set_pairing_pin(TEST_PIN)
        self.assertTrue((await self._pair(TEST_PIN))["token"])

    async def test_success_resets_the_failure_counter(self):
        await self._fail_pin(server.PIN_MAX_FAILURES - 1)
        self.assertTrue((await self._pair(TEST_PIN))["token"])
        # The budget must be back to full: 19 more misses still pair.
        await self._fail_pin(server.PIN_MAX_FAILURES - 1)
        self.assertTrue((await self._pair(TEST_PIN))["token"])

    async def test_stale_failures_outside_the_window_do_not_accumulate(self):
        await self._fail_pin(5)
        self.clock.advance(server.PIN_FAIL_WINDOW + 1)
        await self._fail_pin(5)
        self.assertFalse(server.PIN_THROTTLE.blocked("127.0.0.1"))

    async def test_trusted_reconnect_is_not_throttled(self):
        token = (await self._pair(TEST_PIN))["token"]
        await self._fail_pin(server.PIN_MAX_FAILURES)
        self.assertTrue(server.PIN_THROTTLE.blocked("127.0.0.1"))
        # A paired phone must never be locked out by someone else's guessing.
        info = await self._pair(token, query="token")
        self.assertIsInstance(info["slot"], int)
        self.assertIsNone(info["token"], "a reconnect must not issue a new token")

    async def test_global_backstop_limits_a_flood(self):
        await self._fail_pin(server.PIN_MAX_FAILURES)
        # Replay the same misses from a spread of addresses: the per-IP budget
        # never trips, the global one must.
        real_ip = server._client_ip
        try:
            for i in range(server.PIN_MAX_FAILURES_ALL):
                server._client_ip = lambda _r, i=i: f"10.0.0.{i % 250}"
                await self._fail_pin(1)
        finally:
            server._client_ip = real_ip
        self.assertTrue(server.PIN_THROTTLE.blocked("127.0.0.1"))

    # -- 5. trusted-device reconnection ---------------------------------
    async def test_trusted_device_reconnects_with_its_token(self):
        token = (await self._pair(TEST_PIN))["token"]
        info = await self._pair(token, query="token")
        self.assertIsInstance(info["slot"], int)

    async def test_unknown_token_is_rejected_with_4001(self):
        self.assertEqual(await self._close_code_auth(token="not-a-real-token"), 4001)

    # -- 6. origin / host validation ------------------------------------
    async def test_foreign_host_header_is_rejected(self):
        status, _ = await self._status("/", headers={"Host": "evil.example.com"})
        self.assertEqual(status, 403)
        status, _ = await self._status("/ws", headers={"Host": "evil.example.com"})
        self.assertEqual(status, 403)

    async def test_known_hosts_and_ip_literals_are_allowed(self):
        port = self.port
        for host in ("127.0.0.1", "localhost", "192.168.1.42", "100.101.102.103",
                     server.device_host()):
            status, _ = await self._status("/", headers={"Host": f"{host}:{port}"})
            self.assertEqual(status, 200, f"Host {host} must be accepted")
        status, _ = await self._status("/", headers={"Host": f"8.8.8.8:{port}"})
        self.assertEqual(status, 403, "a public IP literal is not a local host")

    async def test_unknown_dns_name_without_port_is_rejected(self):
        status, _ = await self._status("/", headers={"Host": "attacker.invalid"})
        self.assertEqual(status, 403)

    async def test_cross_origin_websocket_is_rejected(self):
        for headers in (
            {"Origin": "http://evil.example.com"},
            {"Origin": "https://evil.example.com"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            status, _ = await self._status("/ws", headers=headers)
            self.assertEqual(status, 403, f"{headers} must be refused")

    async def test_same_origin_and_non_browser_clients_pair(self):
        origin = {"Origin": self.http}
        self.assertTrue((await self._pair(TEST_PIN, headers=origin))["token"])
        self.assertTrue((await self._pair(TEST_PIN, headers={}))["token"])

    # -- 7. secrets must not reach the logs -----------------------------
    async def test_cli_rotation_refreshes_the_qr_without_reprinting_the_pin(self):
        """M2.5B: a rotated PIN must not be printed again.

        The console shows the PIN once at start-up. When it expires, the QR
        is refreshed and the console says where the current PIN is - a PIN
        in the scrollback (or in a captured log) outlives its five minutes.
        """
        server.set_pairing_pin(TEST_PIN)
        buf = io.StringIO()
        stop = threading.Event()
        worker = threading.Thread(
            target=server.watch_pairing_rotation, args=(stop, 0.01), daemon=True
        )
        with contextlib.redirect_stdout(buf):
            worker.start()
            try:
                self.clock.advance(server.PIN_TTL + 1)
                deadline = time.time() + 5
                while time.time() < deadline:
                    await asyncio.sleep(0.05)
                    if "rotated" in buf.getvalue():
                        break
            finally:
                stop.set()
                worker.join(timeout=2)
        printed = buf.getvalue()
        self.assertIn("rotated", printed, "the console must say the PIN rotated")
        self.assertNotIn(TEST_PIN, printed, "a rotated PIN must not be printed")
        self.assertIn("/qr", printed, "the console must say where the PIN is")
        self.assertFalse(server._qr_stale(), "the QR file must be refreshed")

    async def test_logs_never_contain_the_pin_or_a_token(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            await self._close_code("111113")
            token = (await self._pair(TEST_PIN))["token"]
        logged = buf.getvalue()
        self.assertNotIn(TEST_PIN, logged)
        self.assertNotIn(token, logged)

    def test_the_https_startup_banner_no_longer_embeds_a_pin(self):
        with open(server.__file__, "r", encoding="utf-8") as fh:
            source = fh.read()
        offenders = [
            line.strip()
            for line in source.splitlines()
            if "print(" in line and "?pin=" in line
        ]
        self.assertEqual(offenders, [], "a log line still prints the pairing PIN")
        self.assertIsNone(
            re.search(r"print\([^\n]*PAIRING_PIN", source),
            "a log line still prints PAIRING_PIN",
        )

    # -- 8. the PIN never appears in a URL we log, but QR keeps its format
    def test_qr_payload_still_carries_the_pin_for_one_scan_pairing(self):
        info = server.build_pairing(TEST_PIN)
        self.assertIn(f"?pin={TEST_PIN}", info["pair_url"])
        self.assertEqual(info["pin"], TEST_PIN)


if __name__ == "__main__":
    unittest.main()
