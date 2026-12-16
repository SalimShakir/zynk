"""M2.5B hostname-validation regression tests.

Scope (docs/M2_5B_CORRECTIONS.md, findings A1/A2 of
docs/M2_5A_PERMANENT_HOSTNAME_AUDIT.md):

  * the permanent device hostname keeps working, including after the PC
    changes network (it is an exact name, never a pattern),
  * arbitrary subdomains of our own zone - and the bare zone - are refused,
    which is what closes the DNS-rebinding path to the PC-local /qr page,
  * a legitimate remote hostname (Tailscale MagicDNS, a router alias) is
    accepted through an explicit owner-approved mechanism,
  * hostile Host headers stay refused, and /qr stays PC-local,
  * trusted-device reconnection keeps working over every accepted host.

Everything runs against the real app object with the input layer stubbed
(tools/perf/stub.py) and the per-user data directory pointed at a throwaway
folder, so the owner's device id, pairings and host list are never touched.
"""

import asyncio
import json
import os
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
    STUB = stub_mod.InputStub().install(server, require_env=False)
    STUB.selftest()


class HostnameValidationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._real_data_dir = server.DATA_DIR
        self._real_qr_pin = server._QR_PIN
        self._real_ts_dns = dict(server._TS_DNS)
        self._real_names = dict(server._LOCAL_NAMES)
        self._real_user_data_dir = server.user_data_dir
        server._QR_PIN = None
        server._TS_DNS.update(at=0.0, name="")
        server._LOCAL_NAMES.update(at=0.0, names=frozenset())
        # start_app points user_data_dir at a throwaway folder: the approved
        # host list and the device id live there, never in the real profile.
        self.started = await local.start_app(server, pin=TEST_PIN)
        server.DATA_DIR = self.started["tmpdir"]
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
        server.DATA_DIR = self._real_data_dir
        server._QR_PIN = self._real_qr_pin
        server._TS_DNS.update(**self._real_ts_dns)
        server._LOCAL_NAMES.update(**self._real_names)
        server.user_data_dir = self._real_user_data_dir

    # -- helpers --------------------------------------------------------
    async def _status(self, path, headers=None):
        async with self.session.get(self.http + path, headers=headers) as resp:
            body = await resp.read()
            return resp.status, body.decode("utf-8", "replace")

    async def _host_status(self, host, path="/"):
        """GET with an exact Host header (the client adds the port itself)."""
        status, _ = await self._status(path, headers={"Host": host})
        return status

    async def _raw_status(self, host_header, path="/"):
        """GET with a hand-written Host header, exactly like a browser sends it.

        aiohttp rewrites the URL host from a Host header override, which
        makes its own header handling unusable for this check; a raw socket
        puts the bytes on the wire verbatim.
        """
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            request = (f"GET {path} HTTP/1.1\r\n"
                       f"Host: {host_header}\r\n"
                       "Connection: close\r\n\r\n")
            writer.write(request.encode("ascii"))
            await writer.drain()
            first = await reader.readline()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
        text = first.decode("ascii", "replace").strip()
        parts = text.split()
        return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0

    async def _pair(self, headers=None, token=None, pin=None):
        """Pair (or reconnect) and return the auth reply."""
        ws = await self.session.ws_connect(self.ws_url, headers=headers,
                                           heartbeat=None, timeout=5)
        self._open.append(ws)
        msg = {"t": "auth"}
        if pin:
            msg["pin"] = pin
        if token:
            msg["token"] = token
        await ws.send_str(json.dumps(msg))
        while True:
            frame = await ws.receive(timeout=5)
            if frame.type == aiohttp.WSMsgType.TEXT:
                data = json.loads(frame.data)
                if data.get("t") == "auth":
                    return data
            elif frame.type == aiohttp.WSMsgType.CLOSE:
                return {"t": "auth", "ok": False, "close": frame.data or ws.close_code}

    async def _close_code_auth(self, token=None, headers=None):
        ws = await self.session.ws_connect(self.ws_url, headers=headers,
                                           heartbeat=None, timeout=5)
        self._open.append(ws)
        await ws.send_str(json.dumps({"t": "auth", "token": token}))
        while True:
            frame = await ws.receive(timeout=5)
            if frame.type == aiohttp.WSMsgType.CLOSE:
                return frame.data or ws.close_code
            if frame.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                return ws.close_code

    # -- 1. the permanent hostname keeps working ------------------------
    async def test_permanent_hostname_is_accepted(self):
        host = server.device_host()
        self.assertEqual(await self._host_status(host), 200)
        # The exact name with the root dot, and with the port a browser sends.
        self.assertEqual(await self._host_status(f"{host}."), 200)
        self.assertEqual(await self._raw_status(f"{host}:{self.port}"), 200)

    async def test_permanent_hostname_survives_an_ip_change(self):
        """The allowlist is name-based: a new LAN IP does not change it."""
        host = server.device_host()
        real_ip = server.get_local_ip
        real_names = server._LOCAL_NAMES
        try:
            for ip in ("192.168.1.5", "172.20.10.2", "100.101.102.103"):
                server.get_local_ip = lambda ip=ip: ip
                server._LOCAL_NAMES.update(at=0.0, names=frozenset())
                self.assertEqual(await self._host_status(host), 200, ip)
                self.assertEqual(
                    await self._host_status(ip), 200,
                    f"the new LAN address {ip} must stay reachable",
                )
        finally:
            server.get_local_ip = real_ip
            server._LOCAL_NAMES.update(**real_names)

    # -- 2. A1: no wildcard rule under our own zone ---------------------
    async def test_arbitrary_subdomains_of_our_zone_are_rejected(self):
        for host in ("pad-aaaaaaaa.0009847.xyz", "evil.0009847.xyz",
                     "pad-evil.0009847.xyz", "anything.atall.0009847.xyz"):
            self.assertEqual(await self._host_status(host), 403, host)

    async def test_the_bare_zone_is_rejected(self):
        self.assertEqual(await self._host_status("0009847.xyz"), 403)

    async def test_the_wildcard_rule_is_gone_from_the_code(self):
        with open(server.__file__, "r", encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn(
            'endswith("." + CERT_DOMAIN)', source,
            "the wildcard zone rule must not come back",
        )

    # -- 3. A2: legitimate remote hostnames, explicitly approved ---------
    async def test_an_approved_remote_hostname_is_accepted(self):
        self.assertEqual(await self._host_status("mypc.home.arpa"), 403)
        stored = server.add_allowed_host("mypc.home.arpa")
        self.assertEqual(stored, "mypc.home.arpa")
        self.assertEqual(await self._host_status("mypc.home.arpa"), 200)

    async def test_the_approved_list_persists_and_can_be_withdrawn(self):
        server.add_allowed_host("mypc.home.arpa")
        server.add_allowed_host("nas.local")
        path = server.allowed_hosts_path()
        self.assertTrue(os.path.isfile(path))
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(sorted(data["hosts"]), ["mypc.home.arpa", "nas.local"])
        # A fresh reader (new process) sees the same list.
        self.assertEqual(
            sorted(server.load_allowed_hosts()), ["mypc.home.arpa", "nas.local"]
        )
        self.assertTrue(server.remove_allowed_host("nas.local"))
        self.assertFalse(server.remove_allowed_host("nas.local"))
        self.assertEqual(sorted(server.load_allowed_hosts()), ["mypc.home.arpa"])
        self.assertEqual(await self._host_status("nas.local"), 403)

    async def test_only_sane_hostnames_can_be_approved(self):
        for junk in ("", "   ", "http://mypc.home.arpa", "mypc home.arpa",
                     "*.home.arpa", "mypc..home.arpa", "-mypc.home.arpa",
                     "mypc-.home.arpa", "mypc.home.arpa:8000", "x" * 64 + ".arpa",
                     "mypc/home.arpa", "mypc@home.arpa"):
            with self.assertRaises(ValueError, msg=junk):
                server.add_allowed_host(junk)
        self.assertEqual(server.load_allowed_hosts(), frozenset())

    async def test_an_approved_hostname_is_normalised(self):
        stored = server.add_allowed_host("MyPC.Home.Arpa.")
        self.assertEqual(stored, "mypc.home.arpa")
        self.assertEqual(await self._host_status("mypc.home.arpa"), 200)
        self.assertEqual(await self._host_status("MYPC.HOME.ARPA"), 200)

    async def test_the_tailscale_magicdns_name_is_accepted(self):
        """The MagicDNS name comes from the local Tailscale client."""
        self.assertEqual(await self._host_status("pc.tail1234.ts.net"), 403)
        server._TS_DNS.update(at=1.0, name="pc.tail1234.ts.net")
        server._LOCAL_NAMES.update(at=0.0, names=frozenset())
        self.assertEqual(await self._host_status("pc.tail1234.ts.net"), 200)

    # -- 4. hostile hosts stay refused -----------------------------------
    async def test_dns_rebinding_hosts_are_rejected(self):
        for host in ("attacker.example.com", "attacker.0009847.xyz",
                     "127.0.0.1.attacker.example", "0009847.xyz.evil.example",
                     "evil.example.com", "localhost.evil.example"):
            self.assertEqual(await self._host_status(host), 403, host)

    async def test_qr_stays_pc_local(self):
        """Approving a hostname must not open /qr to the network."""
        server.add_allowed_host("mypc.home.arpa")
        real_local = server.is_local_client

        async def remote(_request):
            return False

        server.is_local_client = remote
        try:
            for path in ("/qr", "/qr.png"):
                status, body = await self._status(path)
                self.assertEqual(status, 403, path)
                self.assertNotIn(TEST_PIN, body)
        finally:
            server.is_local_client = real_local

    # -- 5. trusted-device reconnection ---------------------------------
    async def test_trusted_device_reconnects_over_the_permanent_hostname(self):
        token = (await self._pair(pin=TEST_PIN))["tok"]
        self.assertTrue(token)
        reply = await self._pair(token=token,
                                 headers={"Host": server.device_host()})
        self.assertTrue(reply.get("ok"), reply)

    async def test_trusted_device_reconnects_over_an_approved_hostname(self):
        server.add_allowed_host("mypc.home.arpa")
        token = (await self._pair(pin=TEST_PIN))["tok"]
        reply = await self._pair(
            token=token,
            headers={"Host": "mypc.home.arpa",
                     "Origin": f"https://mypc.home.arpa:{self.port}"},
        )
        self.assertTrue(reply.get("ok"), reply)

    async def test_unknown_token_is_still_rejected(self):
        code = await self._close_code_auth(token="not-a-real-token")
        self.assertEqual(code, 4001)

    async def test_a_fresh_pair_works_over_an_approved_hostname(self):
        server.add_allowed_host("mypc.home.arpa")
        reply = await self._pair(
            pin=TEST_PIN,
            headers={"Host": "mypc.home.arpa",
                     "Origin": f"https://mypc.home.arpa:{self.port}"},
        )
        self.assertTrue(reply.get("ok"), reply)
        self.assertTrue(reply.get("tok"))


class DeviceRegistrationTest(unittest.TestCase):
    """The DNS worker must hear about every address change (M2.5B).

    The worker holds one address per device, so the announcement has to
    follow the PC onto every network it uses - including one it used before.
    A stale announcement leaves the permanent hostname resolving to the
    address the PC has already left, and the phone can no longer connect.
    """

    def setUp(self):
        self._real = (server._worker_post, server._DEV_REG_LOCK,
                      server._DEV_REG_CONFIRMED, server._DEV_REG_PENDING,
                      server.get_device_id)
        server._DEV_REG_LOCK = threading.Lock()
        server._DEV_REG_CONFIRMED = {"ip": None}
        server._DEV_REG_PENDING = set()
        server.get_device_id = lambda: "pad-test000000"
        self.posts = []
        self.fail_next = False

        def fake_post(path, payload):
            if self.fail_next:
                self.fail_next = False
                return False
            self.posts.append((path, payload.get("ip")))
            return True

        server._worker_post = fake_post

    def tearDown(self):
        (server._worker_post, server._DEV_REG_LOCK, server._DEV_REG_CONFIRMED,
         server._DEV_REG_PENDING, server.get_device_id) = self._real

    def _announce(self, ip, expect_post=True):
        """register_device() posts on a daemon thread; wait for it."""
        before = len(self.posts)
        server.register_device(ip)
        deadline = time.time() + 5
        while time.time() < deadline and len(self.posts) == before:
            time.sleep(0.01)
        if not expect_post:
            time.sleep(0.2)          # give a stray post time to show up
        return [payload_ip for _path, payload_ip in self.posts]

    def test_returning_to_a_previous_network_re_announces_it(self):
        """The regression: A -> B -> A must post A again."""
        self._announce("10.0.0.1")
        self._announce("10.0.0.2")
        self._announce("10.0.0.1")
        self.assertEqual(self.posts, [("/register-device", "10.0.0.1"),
                                      ("/register-device", "10.0.0.2"),
                                      ("/register-device", "10.0.0.1")])

    def test_the_same_address_is_not_announced_twice(self):
        self._announce("10.0.0.1")
        self._announce("10.0.0.1", expect_post=False)
        self.assertEqual(len(self.posts), 1)

    def test_a_failed_announcement_is_retried(self):
        self.fail_next = True
        self._announce("10.0.0.1", expect_post=False)
        self.assertEqual(self.posts, [])
        self._announce("10.0.0.1")
        self.assertEqual(self.posts, [("/register-device", "10.0.0.1")])

    def test_the_worker_endpoint_and_payload_are_unchanged(self):
        """Only the client-side memo changed - the API call is the same."""
        self._announce("10.0.0.1")
        self.assertEqual(self.posts[0][0], "/register-device")


if __name__ == "__main__":
    unittest.main()
