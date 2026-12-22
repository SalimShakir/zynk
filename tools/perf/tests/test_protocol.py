"""Protocol-level checks that run in CI without a phone, a gamepad or a driver.

These talk to the real `ws_handler` with the input layer stubbed, so they test
the parts that would actually break a user: auth, hello, dispatch, slot
ownership, error tolerance and teardown.
"""

import asyncio
import json
import unittest

import aiohttp

import server
from tools.perf import local, probe, stub as stub_mod

STUB = None


def setUpModule():
    global STUB
    # require_env=False on purpose: this module *is* the harness. The stubs
    # are still installed, so nothing here can reach the operating system.
    STUB = stub_mod.install(server, require_env=False)


class ProtocolTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.started = await local.start_app(server, pin="135790")
        self.url = f"ws://127.0.0.1:{self.started['port']}/ws"
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20, connect=5)
        )

    async def asyncTearDown(self):
        await self.session.close()
        await self.started["runner"].cleanup()

    async def _connect(self):
        ws, info = await probe._connect(
            self.session, probe._ws_url(self.url, pin="135790")
        )
        self.addAsyncCleanup(self._close, ws)
        return ws, info

    @staticmethod
    async def _close(ws):
        try:
            await ws.close()
        except Exception:
            pass

    async def test_pairing_issues_token_and_hello(self):
        ws, info = await self._connect()
        self.assertTrue(info["token"], "a fresh PIN pairing must return a device token")
        self.assertIsInstance(info["slot"], int)
        self.assertGreaterEqual(info["slot"], 0)
        self.assertLess(info["slot"], server.MAX_PLAYERS)
        self.assertGreater(info["ar"], 0)

    async def test_each_phone_gets_a_distinct_slot(self):
        slots = []
        for _ in range(server.MAX_PLAYERS):
            _, info = await self._connect()
            slots.append(info["slot"])
        self.assertEqual(sorted(slots), list(range(server.MAX_PLAYERS)))

    async def test_input_frames_reach_the_stub_and_never_the_os(self):
        before_mouse = STUB.calls["move_mouse_raw"]
        before_pad = STUB.calls["pad.update"]
        before_press = STUB.calls["pad.press_button"]
        ws, _ = await self._connect()

        await ws.send_str('{"t":"m","dx":9,"dy":-4}')
        await ws.send_str('{"t":"s","x":0.5,"y":-0.5}')
        await ws.send_str('{"t":"b","b":"A","d":true}')

        for _ in range(200):
            if (STUB.calls["move_mouse_raw"] > before_mouse
                    and STUB.calls["pad.update"] > before_pad
                    and STUB.calls["pad.press_button"] > before_press):
                break
            await asyncio.sleep(0.01)

        self.assertGreater(STUB.calls["move_mouse_raw"], before_mouse)
        self.assertGreater(STUB.calls["pad.update"], before_pad)
        self.assertGreater(STUB.calls["pad.press_button"], before_press)
        self.assertEqual(dict(STUB.os_calls), {}, "a stub bypassed into the OS")

    async def test_media_seek_frames_are_validated_and_coop_is_refused(self):
        ws, _ = await self._connect()
        calls = []
        original = server.MEDIA.seek
        server.MEDIA.seek = lambda pos_s: calls.append(pos_s) or True
        self.addCleanup(setattr, server.MEDIA, "seek", original)

        await ws.send_str(json.dumps({"t": "media_seek", "v": 42.5}))
        await ws.send_str(json.dumps({"t": "media_seek", "v": -1}))
        await ws.send_str(json.dumps({"t": "media_seek", "v": 86401}))
        await ws.send_str(json.dumps({"t": "media_seek", "v": "bad"}))
        await ws.send_str(json.dumps({"t": "media_seek", "v": None}))
        await ws.send_str(json.dumps({"t": "media_seek", "v": 10.0}))
        await ws.send_str(json.dumps({"t": "ping", "ts": 41001.5}))
        await self._await_pong(ws, 41001.5)
        self.assertEqual(calls, [42.5, 10.0])

        calls[:] = []
        await ws.send_str(json.dumps({"t": "cfg", "coop": True}))
        await ws.send_str(json.dumps({"t": "media_seek", "v": 20.0}))
        await ws.send_str(json.dumps({"t": "ping", "ts": 41002.5}))
        await self._await_pong(ws, 41002.5)
        self.assertEqual(calls, [], "a co-op pad must not seek the PC media")

        await ws.send_str(json.dumps({"t": "cfg", "coop": False}))
        await ws.send_str(json.dumps({"t": "media_seek", "v": 21.0}))
        await ws.send_str(json.dumps({"t": "ping", "ts": 41003.5}))
        await self._await_pong(ws, 41003.5)
        self.assertEqual(calls, [21.0])

    async def test_unknown_message_does_not_drop_the_connection(self):
        ws, _ = await self._connect()
        await ws.send_str('{"t":"not_a_real_message"}')
        await ws.send_str("not json at all")
        ts = 12345.5
        await ws.send_str(json.dumps({"t": "ping", "ts": ts}))
        pong = await self._await_pong(ws, ts)
        self.assertEqual(pong["ts"], ts)

    async def test_pong_echoes_the_client_timestamp(self):
        ws, _ = await self._connect()
        ts = 9876.25
        await ws.send_str(json.dumps({"t": "ping", "ts": ts}))
        pong = await self._await_pong(ws, ts)
        self.assertEqual(pong.get("t"), "pong")

    async def test_disconnect_frees_the_slot(self):
        ws, info = await self._connect()
        self.assertEqual(server.phone_count(), 1)
        await ws.close()
        for _ in range(200):
            if server.phone_count() == 0:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(server.phone_count(), 0)
        self.assertIsNone(server._SLOTS[info["slot"]].ws)

    async def _await_pong(self, ws, ts, timeout=5.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            msg = await asyncio.wait_for(ws.receive(), timeout)
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            if data.get("t") == "pong" and data.get("ts") == ts:
                return data
        self.fail("no pong arrived")


if __name__ == "__main__":
    unittest.main()
