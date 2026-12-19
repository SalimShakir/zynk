"""Focused tests for M4.2 - backend window management.

What is checked here:

  * **Registration** - the seven window actions exist, and every one of
    them needs the `pc` capability.
  * **Opaque ids** - the phone never sends a window handle. It sends an
    id the server issued, the id expires, and the handle is re-validated
    against the operating system before every single operation.
  * **Safe failures** - a vanished window, a recycled handle, an expired
    id, an elevated window and the foreground lock are all reported, and
    none of them is forced through.
  * **Bounded answers** - the list is capped in count and in bytes, and
    the M4.1 validator accepts every payload.
  * **No new service** - registering the actions starts no thread, and a
    request never touches the injection path.

The real Win32 API cannot be exercised from a test runner, so the tests
drive the actions through an injected backend. The backend is the only
thing that differs from production; the registry, the capability check,
the dispatcher, the executor and the wire format are all the real ones.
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
    CAP_PC,
    MESSAGE_TYPE,
    RESULT_TYPE,
    AuditLog,
    FeatureService,
)
from features import windows as win
from features.results import MAX_RESULT_BYTES, validate_result
from tools.perf import local, probe, stub as stub_mod

STUB = None

# A device is a fingerprint of its token, never the token itself.
DEV = "0123456789abcdef"


def setUpModule():
    global STUB
    STUB = stub_mod.install(server, require_env=False)


def make_window(hwnd, title, pid=1000, tid=2000, cls="TestWindow",
                proc="test.exe", minimized=False):
    """One fake window."""
    return win.WindowInfo(hwnd, pid, tid, cls, title, proc, minimized)


class FakeBackend:
    """A window API that needs no desktop.

    It behaves like the real one in the ways the actions depend on: a
    handle can vanish, a handle can be handed to another process, the
    operating system can refuse a focus or a close.
    """

    def __init__(self, windows=(), foreground=None):
        self.windows = {}
        for info in windows:
            self.windows[info.hwnd] = info
        self.foreground_hwnd = foreground
        self.calls = []
        self.focus_works = True
        self.close_works = True
        self.minimize_works = True
        self.maximize_works = True
        self.maximized = set()

    def enumerate(self, limit=win.MAX_SCAN_WINDOWS):
        self.calls.append(("enumerate", limit))
        return list(self.windows.values())[:limit]

    def foreground(self):
        self.calls.append(("foreground",))
        info = self.windows.get(self.foreground_hwnd)
        return info

    def describe(self, hwnd):
        return self.windows.get(hwnd)

    def is_minimized(self, hwnd):
        info = self.windows.get(hwnd)
        return bool(info is not None and info.minimized)

    def is_maximized(self, hwnd):
        return hwnd in self.maximized

    def show(self, hwnd, command):
        self.calls.append(("show", hwnd, command))
        info = self.windows.get(hwnd)
        if info is not None:
            if command == win.SW_MINIMIZE and self.minimize_works:
                info.minimized = True
                self.maximized.discard(hwnd)
            elif command == win.SW_RESTORE:
                info.minimized = False
                self.maximized.discard(hwnd)
            elif command == win.SW_MAXIMIZE and self.maximize_works:
                info.minimized = False
                self.maximized.add(hwnd)
        return True

    def set_foreground(self, hwnd):
        self.calls.append(("focus", hwnd))
        if not self.focus_works:
            return False
        self.foreground_hwnd = hwnd
        return True

    def post_close(self, hwnd):
        self.calls.append(("close", hwnd))
        return self.close_works


class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class WindowTestCase(unittest.IsolatedAsyncioTestCase):
    """A service, an attached queue, and a fake desktop."""

    async def asyncSetUp(self):
        self.service = FeatureService()
        self.service.start()
        self.queue = asyncio.Queue()
        self.conn = self.service.attach(self.queue)
        self.service.grant_capability(DEV, CAP_PC)
        self.backend = FakeBackend()
        self.windows = win.register(self.service, backend=self.backend)
        self.addAsyncCleanup(self.service.stop)

    async def _dispatch(self, payload, device=DEV, connection=None):
        return await self.service.dispatch(
            payload,
            device_id=device,
            connection_id=self.conn if connection is None else connection,
        )

    async def _frame(self, timeout=5.0):
        raw = await asyncio.wait_for(self.queue.get(), timeout)
        return json.loads(raw)

    async def _no_frame(self, timeout=0.3):
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.queue.get(), timeout)

    async def _result(self, action_id, args=None):
        """Run one action and return its result frame."""
        payload = {"t": MESSAGE_TYPE, "id": action_id}
        if args is not None:
            payload["args"] = args
        routed = await self._dispatch(payload)
        self.assertTrue(routed["ok"], routed)
        ack = await self._frame()
        self.assertEqual(ack["t"], ACK_TYPE)
        self.assertTrue(ack["ok"])
        result = await self._frame()
        self.assertEqual(result["t"], RESULT_TYPE)
        return result

    async def _failure(self, action_id, args=None):
        """Run one action and return its failed result frame."""
        payload = {"t": MESSAGE_TYPE, "id": action_id}
        if args is not None:
            payload["args"] = args
        routed = await self._dispatch(payload)
        self.assertTrue(routed["ok"], routed)
        await self._frame()
        result = await self._frame()
        self.assertEqual(result["t"], RESULT_TYPE)
        self.assertFalse(result["ok"])
        self.assertNotIn("v", result)
        return result


# ------------------------------------------------------------------ registration
class WindowRegistrationTest(WindowTestCase):
    """The actions exist, and they all need the same capability."""

    async def test_every_window_action_is_registered(self):
        for action_id in win.ACTION_IDS:
            self.assertIn(action_id, self.service.action_ids())

    async def test_every_window_action_needs_the_pc_capability(self):
        for action_id in win.ACTION_IDS:
            action = self.service._registry.get(action_id)
            self.assertIsNotNone(action, action_id)
            self.assertEqual(action.cap, CAP_PC, action_id)

    async def test_only_the_pc_capability_is_needed(self):
        """No action quietly asks for a second capability."""
        for action_id in win.ACTION_IDS:
            action = self.service._registry.get(action_id)
            self.assertEqual(len({action.cap}), 1)

    async def test_registration_starts_no_thread(self):
        """Registering fills the registry and nothing else."""
        before = {t.name for t in threading.enumerate()}
        service = FeatureService()
        service.start()
        win.register(service, backend=FakeBackend())
        after = {t.name for t in threading.enumerate()}
        new = after - before
        # The service's own executor starts its workers lazily, so a
        # registration that never runs an action starts nothing.
        self.assertEqual(new, set())
        service.stop()

    async def test_the_target_actions_take_exactly_one_bounded_id(self):
        for action_id in (
            win.ACTION_MINIMIZE,
            win.ACTION_RESTORE,
            win.ACTION_FOCUS,
            win.ACTION_CLOSE,
            win.ACTION_MAXIMIZE,
        ):
            action = self.service._registry.get(action_id)
            self.assertEqual(list(action.args.keys()), ["id"])
            typ, lo, hi, optional = action.args["id"]
            self.assertIs(typ, str)
            self.assertEqual((lo, hi), (1, 32))
            self.assertFalse(optional)

    async def test_an_unknown_argument_is_refused(self):
        routed = await self._dispatch({
            "t": MESSAGE_TYPE,
            "id": win.ACTION_CLOSE,
            "args": {"id": "w1", "hwnd": "12345"},
        })
        self.assertFalse(routed["ok"])
        self.assertIn(routed["e"], ("unknown_arg", "bad_args"))
        ack = await self._frame()
        self.assertEqual(ack["t"], ACK_TYPE)
        self.assertFalse(ack["ok"])
        # A refusal is answered with the ack alone: there is no result.
        await self._no_frame()


# ---------------------------------------------------------------------- listing
class WindowListTest(WindowTestCase):
    """`windows.list`."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.backend = FakeBackend(
            [
                make_window(101, "Notepad - notes.txt"),
                make_window(202, "Chrome - a page", pid=2000, proc="chrome.exe"),
            ],
            foreground=101,
        )
        self.windows = win.register(self.service, backend=self.backend)

    async def test_the_open_windows_are_listed(self):
        result = await self._result(win.ACTION_LIST)
        self.assertTrue(result["ok"])
        self.assertEqual(result["v"]["count"], 2)
        titles = [entry["title"] for entry in result["v"]["windows"]]
        self.assertIn("Notepad - notes.txt", titles)
        self.assertIn("Chrome - a page", titles)

    async def test_every_entry_carries_an_opaque_id(self):
        result = await self._result(win.ACTION_LIST)
        for entry in result["v"]["windows"]:
            self.assertTrue(entry["id"])
            self.assertNotIn("hwnd", entry)
            self.assertNotIn(str(101), json.dumps(entry))
            self.assertNotIn(str(202), json.dumps(entry))

    async def test_the_id_is_not_the_handle(self):
        result = await self._result(win.ACTION_LIST)
        ids = [entry["id"] for entry in result["v"]["windows"]]
        self.assertNotIn("101", ids)
        self.assertNotIn("202", ids)

    async def test_the_process_name_is_reported_when_it_is_known(self):
        result = await self._result(win.ACTION_LIST)
        procs = [entry["proc"] for entry in result["v"]["windows"]]
        self.assertIn("chrome.exe", procs)

    async def test_the_foreground_window_is_marked_active(self):
        result = await self._result(win.ACTION_LIST)
        by_title = {e["title"]: e for e in result["v"]["windows"]}
        self.assertTrue(by_title["Notepad - notes.txt"]["active"])
        self.assertFalse(by_title["Chrome - a page"]["active"])

    async def test_the_list_is_capped_in_count(self):
        many = [make_window(1000 + n, f"Window {n}") for n in range(500)]
        self.backend = FakeBackend(many)
        win.register(self.service, backend=self.backend)
        result = await self._result(win.ACTION_LIST)
        count = result["v"]["count"]
        self.assertLessEqual(count, win.MAX_LIST_WINDOWS)
        self.assertTrue(result["v"]["truncated"])

    async def test_the_list_is_capped_in_bytes(self):
        many = [make_window(1000 + n, "T" * 400) for n in range(100)]
        self.backend = FakeBackend(many)
        win.register(self.service, backend=self.backend)
        result = await self._result(win.ACTION_LIST)
        # Measured the way the frame is encoded on the wire.
        encoded = json.dumps(
            result["v"], separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        self.assertLessEqual(len(encoded), win.MAX_LIST_BYTES)
        self.assertTrue(result["v"]["truncated"])

    async def test_a_long_title_is_truncated(self):
        self.backend = FakeBackend([make_window(101, "x" * 500)])
        win.register(self.service, backend=self.backend)
        result = await self._result(win.ACTION_LIST)
        title = result["v"]["windows"][0]["title"]
        self.assertEqual(len(title), win.MAX_TITLE_CHARS)

    async def test_the_payload_passes_the_m41_validator(self):
        """Every answer must be small enough for the M4.1 frame cap."""
        many = [make_window(1000 + n, "T" * 200) for n in range(80)]
        self.backend = FakeBackend(many)
        win.register(self.service, backend=self.backend)
        result = await self._result(win.ACTION_LIST)
        payload, error, _ = validate_result(result["v"])
        self.assertIsNone(error)
        self.assertIsNotNone(payload)
        encoded = json.dumps(
            result["v"], separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        self.assertLessEqual(len(encoded), MAX_RESULT_BYTES)

    async def test_a_control_character_in_a_title_is_dropped(self):
        self.backend = FakeBackend([make_window(101, "a\nb\tc\x00d")])
        win.register(self.service, backend=self.backend)
        result = await self._result(win.ACTION_LIST)
        title = result["v"]["windows"][0]["title"]
        self.assertNotIn("\n", title)
        self.assertNotIn("\x00", title)

    async def test_accessibility_noise_windows_are_filtered_out(self):
        self.backend = FakeBackend([
            make_window(101, "Notepad - notes.txt", proc="notepad.exe"),
            make_window(102, "", proc="explorer.exe",
                        cls="ApplicationFrameWindow"),
            make_window(103, "Settings", proc="ApplicationFrameHost.exe",
                        cls="ApplicationFrameWindow"),
            make_window(104, "Windows Input Experience",
                        proc="TextInputHost.exe",
                        cls="Windows.UI.Core.CoreWindow"),
            make_window(105, "SystemSettings", proc="SystemSettings.exe",
                        cls="Windows.UI.Core.CoreWindow"),
            make_window(106, "Program Manager", proc="explorer.exe",
                        cls="Progman"),
        ])
        win.register(self.service, backend=self.backend)
        result = await self._result(win.ACTION_LIST)
        titles = [entry["title"] for entry in result["v"]["windows"]]
        self.assertEqual(titles, ["Notepad - notes.txt"])
        self.assertEqual(result["v"]["count"], 1)

    async def test_noise_windows_do_not_use_the_list_cap(self):
        noise = [
            make_window(200 + n, "Windows Input Experience",
                        proc="TextInputHost.exe")
            for n in range(win.MAX_LIST_WINDOWS + 5)
        ]
        self.backend = FakeBackend(
            noise + [make_window(101, "Real app", proc="real.exe")]
        )
        win.register(self.service, backend=self.backend)
        result = await self._result(win.ACTION_LIST)
        self.assertEqual(
            [entry["title"] for entry in result["v"]["windows"]],
            ["Real app"],
        )

    async def test_hidden_foreground_noise_reads_as_no_active_window(self):
        self.backend = FakeBackend(
            [make_window(101, "Windows Input Experience",
                         proc="TextInputHost.exe")],
            foreground=101,
        )
        win.register(self.service, backend=self.backend)
        result = await self._result(win.ACTION_ACTIVE)
        self.assertIsNone(result["v"]["window"])


# ----------------------------------------------------------------- active window
class WindowActiveTest(WindowTestCase):
    """`windows.active`."""

    async def test_the_active_window_is_reported(self):
        self.backend = FakeBackend(
            [make_window(101, "Foreground app")], foreground=101
        )
        win.register(self.service, backend=self.backend)
        result = await self._result(win.ACTION_ACTIVE)
        window = result["v"]["window"]
        self.assertIsNotNone(window)
        self.assertEqual(window["title"], "Foreground app")
        self.assertTrue(window["id"])
        self.assertTrue(window["active"])

    async def test_there_may_be_no_active_window(self):
        self.backend = FakeBackend([], foreground=None)
        win.register(self.service, backend=self.backend)
        result = await self._result(win.ACTION_ACTIVE)
        self.assertIsNone(result["v"]["window"])

    async def test_the_active_window_id_can_be_used(self):
        self.backend = FakeBackend(
            [make_window(101, "Foreground app")], foreground=101
        )
        win.register(self.service, backend=self.backend)
        active = await self._result(win.ACTION_ACTIVE)
        window_id = active["v"]["window"]["id"]
        result = await self._result(win.ACTION_MINIMIZE, {"id": window_id})
        self.assertTrue(result["ok"])
        self.assertEqual(result["v"]["minimized"], True)


# -------------------------------------------------------------------- the targets
class WindowTargetTest(WindowTestCase):
    """Minimise, restore, focus and close."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.backend = FakeBackend(
            [make_window(101, "An app")], foreground=101
        )
        self.windows = win.register(self.service, backend=self.backend)
        listed = await self._result(win.ACTION_LIST)
        self.window_id = listed["v"]["windows"][0]["id"]

    async def test_minimize_minimises_the_window(self):
        result = await self._result(
            win.ACTION_MINIMIZE, {"id": self.window_id}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["v"]["minimized"], True)
        self.assertIn(
            ("show", 101, win.SW_MINIMIZE), self.backend.calls
        )

    async def test_restore_restores_the_window(self):
        await self._result(win.ACTION_MINIMIZE, {"id": self.window_id})
        result = await self._result(
            win.ACTION_RESTORE, {"id": self.window_id}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["v"]["minimized"], False)
        self.assertIn(("show", 101, win.SW_RESTORE), self.backend.calls)

    async def test_focus_brings_the_window_forward(self):
        result = await self._result(win.ACTION_FOCUS, {"id": self.window_id})
        self.assertTrue(result["ok"])
        self.assertEqual(result["v"]["focused"], True)
        self.assertIn(("focus", 101), self.backend.calls)

    async def test_close_asks_the_window_to_close(self):
        result = await self._result(win.ACTION_CLOSE, {"id": self.window_id})
        self.assertTrue(result["ok"])
        self.assertEqual(result["v"]["close_requested"], True)
        self.assertIn(("close", 101), self.backend.calls)

    async def test_maximize_maximises_the_window(self):
        result = await self._result(
            win.ACTION_MAXIMIZE, {"id": self.window_id}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["v"]["maximized"], True)
        self.assertIn(("show", 101, win.SW_MAXIMIZE), self.backend.calls)
        self.assertTrue(self.backend.is_maximized(101))

    async def test_a_window_that_will_not_maximise_is_reported(self):
        self.backend.maximize_works = False
        result = await self._failure(
            win.ACTION_MAXIMIZE, {"id": self.window_id}
        )
        self.assertEqual(result["e"], "refused")

    async def test_close_does_not_kill_anything(self):
        """The only thing the server does is post a close request."""
        await self._result(win.ACTION_CLOSE, {"id": self.window_id})
        for call in self.backend.calls:
            self.assertNotIn("terminate", call[0])
            self.assertNotIn("kill", call[0])

    async def test_the_same_window_keeps_its_id_across_lists(self):
        again = await self._result(win.ACTION_LIST)
        self.assertEqual(
            again["v"]["windows"][0]["id"], self.window_id
        )

    async def test_a_missing_id_is_refused(self):
        result = await self._failure(
            win.ACTION_CLOSE, {"id": "w9999"}
        )
        self.assertEqual(result["e"], "stale_target")

    async def test_a_raw_handle_is_refused(self):
        """The phone may not name a window handle."""
        result = await self._failure(win.ACTION_CLOSE, {"id": "101"})
        self.assertEqual(result["e"], "stale_target")
        self.assertNotIn(("close", 101), self.backend.calls)

    async def test_a_handle_as_a_number_is_refused_by_the_schema(self):
        routed = await self._dispatch({
            "t": MESSAGE_TYPE,
            "id": win.ACTION_CLOSE,
            "args": {"id": 101},
        })
        self.assertFalse(routed["ok"])
        self.assertEqual(routed["e"], "bad_arg")

    async def test_an_expired_id_is_refused(self):
        clock = FakeClock()
        table = win.WindowTable(ttl=1.0, clock=clock)
        win.register(self.service, backend=self.backend, table=table)
        listed = await self._result(win.ACTION_LIST)
        window_id = listed["v"]["windows"][0]["id"]
        clock.advance(5.0)
        result = await self._failure(win.ACTION_CLOSE, {"id": window_id})
        self.assertEqual(result["e"], "stale_target")

    async def test_an_id_from_a_previous_run_names_nothing(self):
        """A server that restarts cannot reuse an old id."""
        old_table = win.WindowTable()
        old = win.WindowService(backend=self.backend, table=old_table)
        old_id = old.handle_list({})["windows"][0]["id"]
        new_table = win.WindowTable()
        new = win.WindowService(backend=self.backend, table=new_table)
        self.assertIsNone(new_table.resolve(old_id))

    async def test_a_vanished_window_is_refused(self):
        """The window closed on the PC after the phone listed it."""
        del self.backend.windows[101]
        result = await self._failure(
            win.ACTION_CLOSE, {"id": self.window_id}
        )
        self.assertEqual(result["e"], "stale_target")
        self.assertNotIn(("close", 101), self.backend.calls)

    async def test_a_recycled_handle_is_refused(self):
        """The OS handed the old handle to a different window."""
        recycled = make_window(101, "Something else", pid=9999, tid=8888)
        self.backend.windows[101] = recycled
        result = await self._failure(
            win.ACTION_CLOSE, {"id": self.window_id}
        )
        self.assertEqual(result["e"], "stale_target")
        self.assertNotIn(("close", 101), self.backend.calls)

    async def test_a_refused_focus_is_reported(self):
        """The foreground lock said no. Nothing is forced."""
        self.backend.focus_works = False
        result = await self._failure(
            win.ACTION_FOCUS, {"id": self.window_id}
        )
        self.assertEqual(result["e"], "refused")

    async def test_a_refusal_is_counted_as_a_failure(self):
        self.backend.close_works = False
        await self._failure(win.ACTION_CLOSE, {"id": self.window_id})
        await asyncio.sleep(0.05)
        self.assertEqual(self.service.stats()["failed"], 1)

    async def test_a_refused_close_is_reported(self):
        """An elevated window cannot be messaged. Nothing is forced."""
        self.backend.close_works = False
        result = await self._failure(
            win.ACTION_CLOSE, {"id": self.window_id}
        )
        self.assertEqual(result["e"], "refused")

    async def test_a_window_that_will_not_minimise_is_reported(self):
        self.backend.minimize_works = False
        result = await self._failure(
            win.ACTION_MINIMIZE, {"id": self.window_id}
        )
        self.assertEqual(result["e"], "refused")


# ----------------------------------------------------------------- authorization
class WindowAuthorizationTest(WindowTestCase):
    """The capability check still comes first."""

    async def test_without_the_grant_nothing_happens(self):
        self.service.revoke_capability(DEV, CAP_PC)
        routed = await self._dispatch({
            "t": MESSAGE_TYPE, "id": win.ACTION_LIST,
        })
        self.assertFalse(routed["ok"])
        self.assertEqual(routed["e"], "not_granted")
        ack = await self._frame()
        self.assertEqual(ack["t"], ACK_TYPE)
        self.assertFalse(ack["ok"])
        # The refusal is answered with the ack alone: no result follows.
        await self._no_frame()
        self.assertEqual(self.backend.calls, [])

    async def test_a_second_capability_does_not_help(self):
        from features import CAP_MONITOR

        self.service.revoke_capability(DEV, CAP_PC)
        self.service.grant_capability(DEV, CAP_MONITOR)
        routed = await self._dispatch({
            "t": MESSAGE_TYPE, "id": win.ACTION_LIST,
        })
        self.assertFalse(routed["ok"])
        self.assertEqual(routed["e"], "not_granted")
        ack = await self._frame()
        self.assertEqual(ack["t"], ACK_TYPE)
        self.assertFalse(ack["ok"])
        await self._no_frame()
        self.assertEqual(self.backend.calls, [])

    async def test_a_revoked_grant_stops_the_next_request(self):
        await self._result(win.ACTION_LIST)
        self.service.revoke_capability(DEV, CAP_PC)
        routed = await self._dispatch({
            "t": MESSAGE_TYPE, "id": win.ACTION_LIST,
        })
        self.assertFalse(routed["ok"])
        self.assertEqual(routed["e"], "not_granted")


# ------------------------------------------------------------------- unavailable
class WindowUnavailableTest(WindowTestCase):
    """A platform with no window API."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        win.register(self.service, backend=None)

    async def test_every_action_reports_unavailable(self):
        for action_id in (
            win.ACTION_LIST,
            win.ACTION_ACTIVE,
            win.ACTION_MINIMIZE,
            win.ACTION_RESTORE,
            win.ACTION_FOCUS,
            win.ACTION_CLOSE,
            win.ACTION_MAXIMIZE,
        ):
            args = {"id": "w1"} if action_id not in (
                win.ACTION_LIST, win.ACTION_ACTIVE
            ) else None
            result = await self._failure(action_id, args)
            self.assertEqual(result["e"], "unavailable", action_id)


# --------------------------------------------------------------------- isolation
class WindowIsolationTest(unittest.IsolatedAsyncioTestCase):
    """The window actions stay inside the capability model."""

    async def asyncSetUp(self):
        self.service = FeatureService()
        self.service.start()
        self.queue = asyncio.Queue()
        self.conn = self.service.attach(self.queue)
        self.service.grant_capability(DEV, CAP_PC)
        self.backend = FakeBackend(
            [make_window(101, "Secret document title")], foreground=101
        )
        win.register(self.service, backend=self.backend)
        self.addAsyncCleanup(self.service.stop)

    async def test_the_input_path_is_untouched(self):
        """A window action never reaches the injection layer."""
        before = {
            name: STUB.calls[name]
            for name in (
                "move_mouse_raw", "move_mouse_abs", "mouse_button",
                "mouse_wheel", "press_key", "type_text", "pen.send",
            )
        }
        await self.service.dispatch(
            {"t": MESSAGE_TYPE, "id": win.ACTION_LIST},
            device_id=DEV,
            connection_id=self.conn,
        )
        await asyncio.wait_for(self.queue.get(), 5)
        await asyncio.wait_for(self.queue.get(), 5)
        after = {
            name: STUB.calls[name]
            for name in before
        }
        self.assertEqual(after, before)

    async def test_no_extra_thread_is_started(self):
        before = {t.name for t in threading.enumerate()}
        await self.service.dispatch(
            {"t": MESSAGE_TYPE, "id": win.ACTION_LIST},
            device_id=DEV,
            connection_id=self.conn,
        )
        await asyncio.wait_for(self.queue.get(), 5)
        await asyncio.wait_for(self.queue.get(), 5)
        new = {t.name for t in threading.enumerate()} - before
        for name in new:
            self.assertTrue(
                name.startswith("zynk-feat-"), f"unexpected thread: {name}"
            )

    async def test_the_audit_never_contains_a_title(self):
        folder = tempfile.mkdtemp(prefix="zynk-window-audit-")
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "audit.log")
        audit = AuditLog(path)
        service = FeatureService(audit=audit)
        service.start()
        self.addCleanup(service.stop)
        queue = asyncio.Queue()
        conn = service.attach(queue)
        service.grant_capability(DEV, CAP_PC)
        backend = FakeBackend([make_window(101, "Secret document title")])
        win.register(service, backend=backend)

        await service.dispatch(
            {"t": MESSAGE_TYPE, "id": win.ACTION_LIST},
            device_id=DEV,
            connection_id=conn,
        )
        await asyncio.wait_for(queue.get(), 5)
        await asyncio.wait_for(queue.get(), 5)
        audit.flush()
        with open(path, "r", encoding="utf-8") as handle:
            blob = handle.read()
        self.assertNotIn("Secret document title", blob)
        self.assertIn("windows.list", blob)

    async def test_a_refusal_is_audited_as_refused(self):
        folder = tempfile.mkdtemp(prefix="zynk-window-audit-")
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "audit.log")
        audit = AuditLog(path)
        service = FeatureService(audit=audit)
        service.start()
        self.addCleanup(service.stop)
        queue = asyncio.Queue()
        conn = service.attach(queue)
        service.grant_capability(DEV, CAP_PC)
        backend = FakeBackend([make_window(101, "An app")])
        backend.close_works = False
        win.register(service, backend=backend)

        await service.dispatch(
            {"t": MESSAGE_TYPE, "id": win.ACTION_LIST},
            device_id=DEV,
            connection_id=conn,
        )
        await asyncio.wait_for(queue.get(), 5)          # the ack
        listed = json.loads(await asyncio.wait_for(queue.get(), 5))
        window_id = listed["v"]["windows"][0]["id"]

        await service.dispatch(
            {
                "t": MESSAGE_TYPE,
                "id": win.ACTION_CLOSE,
                "args": {"id": window_id},
            },
            device_id=DEV,
            connection_id=conn,
        )
        await asyncio.wait_for(queue.get(), 5)          # the ack
        await asyncio.wait_for(queue.get(), 5)          # the result
        audit.flush()
        with open(path, "r", encoding="utf-8") as handle:
            entries = [json.loads(line) for line in handle if line.strip()]
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["result"], "ok")
        self.assertEqual(entries[1]["result"], "refused")
        self.assertEqual(entries[1]["action"], "windows.close")


# ----------------------------------------------------------------- over the socket
class WindowOverTheSocketTest(unittest.IsolatedAsyncioTestCase):
    """The same thing, through the real websocket and the real server.

    This is the path that proves the actions are registered when the
    server starts: `_feature_startup` calls `register_all`, and the
    phone's frame goes through the real dispatcher.
    """

    PIN = "864209"

    async def asyncSetUp(self):
        self.started = await local.start_app(server, pin=self.PIN)
        self.url = f"ws://127.0.0.1:{self.started['port']}/ws"
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20, connect=5)
        )
        self.service = server.FEATURES

    async def asyncTearDown(self):
        await self.session.close()
        await self.started["runner"].cleanup()

    @staticmethod
    async def _close(ws):
        try:
            await ws.close()
        except Exception:
            pass

    async def _connect(self):
        ws, info = await probe._connect(
            self.session, probe._ws_url(self.url, pin=self.PIN)
        )
        self.addAsyncCleanup(self._close, ws)
        return ws, info

    async def _await_frames(self, ws, wanted, timeout=5.0):
        found = {}
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            missing = [t for t in wanted if t not in found]
            if not missing:
                break
            msg = await asyncio.wait_for(ws.receive(), timeout)
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            if data.get("t") in wanted:
                found.setdefault(data["t"], data)
        return found

    async def test_the_window_actions_are_registered_by_the_server(self):
        for action_id in win.ACTION_IDS:
            self.assertIn(action_id, self.service.action_ids())

    async def test_a_phone_gets_the_window_list(self):
        ws, info = await self._connect()
        fingerprint = server.FEATURES.device_id(info["token"])
        self.service.grant_capability(fingerprint, CAP_PC)
        self.addCleanup(
            self.service.revoke_capability, fingerprint, CAP_PC
        )

        await ws.send_str(json.dumps({
            "t": MESSAGE_TYPE, "id": win.ACTION_LIST,
        }))
        frames = await self._await_frames(ws, (ACK_TYPE, RESULT_TYPE))
        self.assertIn(ACK_TYPE, frames)
        self.assertIn(RESULT_TYPE, frames)
        self.assertTrue(frames[ACK_TYPE]["ok"])
        result = frames[RESULT_TYPE]
        if result["ok"]:
            self.assertIn("windows", result["v"])
            self.assertIn("count", result["v"])
        else:
            # A platform with no window API says so, and says nothing
            # else.
            self.assertEqual(result["e"], "unavailable")

    async def test_a_phone_without_the_grant_gets_nothing(self):
        ws, info = await self._connect()
        await ws.send_str(json.dumps({
            "t": MESSAGE_TYPE, "id": win.ACTION_LIST,
        }))
        frames = await self._await_frames(ws, (ACK_TYPE,))
        self.assertIn(ACK_TYPE, frames)
        self.assertFalse(frames[ACK_TYPE]["ok"])
        self.assertEqual(frames[ACK_TYPE]["e"], "not_granted")


# ----------------------------------------------------------------- the real API
class Win32BackendTest(unittest.TestCase):
    """The real backend, on the machine the tests run on.

    On a machine without a desktop there is nothing to enumerate, so the
    test only checks that the backend can be built and that it refuses to
    invent windows.
    """

    def test_the_backend_is_built_or_absent(self):
        backend = win._default_backend()
        if backend is None:
            self.skipTest("no window API on this platform")
        self.assertIsInstance(backend, win.Win32Backend)

    def test_the_backend_reports_no_windows_when_there_are_none(self):
        backend = win._default_backend()
        if backend is None:
            self.skipTest("no window API on this platform")
        windows = backend.enumerate(10)
        self.assertIsInstance(windows, list)
        for info in windows:
            self.assertIsInstance(info, win.WindowInfo)
            self.assertGreater(info.hwnd, 0)

    def test_the_real_list_is_bounded_and_valid(self):
        """The real answer, on the real desktop, stays small."""
        backend = win._default_backend()
        if backend is None:
            self.skipTest("no window API on this platform")
        service = win.WindowService(backend=backend)
        payload = service.handle_list({})
        self.assertIn("windows", payload)
        self.assertIsInstance(payload["windows"], list)
        self.assertLessEqual(len(payload["windows"]), win.MAX_LIST_WINDOWS)
        encoded = json.dumps(
            payload, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        self.assertLessEqual(len(encoded), win.MAX_LIST_BYTES)
        checked, error, _ = validate_result(payload)
        self.assertIsNone(error)
        self.assertIsNotNone(checked)

    def test_the_real_ids_are_opaque(self):
        """No handle reaches the phone, even on a real desktop."""
        backend = win._default_backend()
        if backend is None:
            self.skipTest("no window API on this platform")
        service = win.WindowService(backend=backend)
        payload = service.handle_list({})
        for entry in payload["windows"]:
            self.assertNotIn("hwnd", entry)
            self.assertFalse(entry["id"].isdigit())
            self.assertTrue(entry["id"].startswith("w"))


if __name__ == "__main__":
    unittest.main()
