"""Recording no-ops that make the harness physically unable to inject input.

Every simulated phone in this package talks to the real `server.py`. The only
difference from production is this module: before the app starts serving, each
OS-facing input function is replaced by a counter. A perf run therefore
exercises the real protocol, the real dispatch chain, the real coalescing and
the real slot bookkeeping, while touching no keyboard, mouse, pen or gamepad.

Three independent guarantees, because one is not enough:

  1. `vg.VX360Gamepad` is replaced by a callable that raises. The virtual pad
     is never created, so the ViGEm driver is never opened. The per-slot pads
     are pre-populated with `StubPad`, so `_PadSlot.ensure()` returns early.
  2. `send_input`, `move_mouse_*`, `mouse_button`, `mouse_wheel`, `press_key`,
     `type_text`, `set_clipboard_text` and `pen_injector` are replaced by
     counters. Nothing calls the originals.
  3. The raw Win32 entry points (`SendInput`, `mouse_event`, `keybd_event`,
     `InjectSyntheticPointerInput`, `SetCursorPos`) are hooked as well. If any
     code path reaches the operating system directly, these counters move and
     the run is declared invalid.

`install()` refuses to run unless ZYNK_PERF_STUB=1, so the stubs cannot be
enabled by accident, and `selftest()` proves the replacement layer is live
before a single frame of simulated traffic is sent.
"""

from __future__ import annotations

import collections
import os

STUB_ENV = "ZYNK_PERF_STUB"

INJECTOR_NAMES = (
    "send_input",
    "move_mouse_raw",
    "move_mouse_abs",
    "mouse_button",
    "mouse_wheel",
    "press_key",
    "type_text",
    "set_clipboard_text",
)

OS_HOOK_NAMES = (
    "SendInput",
    "mouse_event",
    "keybd_event",
    "InjectSyntheticPointerInput",
    "SetCursorPos",
)


class StubPad:
    """Stands in for a vgamepad controller. Records instead of updating."""

    def __init__(self, index, calls):
        self.index = index
        self._calls = calls

    def __getattr__(self, name):
        calls = self._calls

        def _record(*args, **kwargs):
            calls[f"pad.{name}"] += 1
            return None

        return _record


class StubPen:
    """Stands in for server.PenInjector. Reports unavailable, like a Mac."""

    available = False
    handle = None
    in_contact = False

    def __init__(self, calls):
        self._calls = calls

    def send(self, *args, **kwargs):
        self._calls["pen.send"] += 1
        return False

    def release(self, *args, **kwargs):
        self._calls["pen.release"] += 1
        return None


class InputStub:
    def __init__(self):
        self.calls = collections.Counter()
        self.os_calls = collections.Counter()
        self.originals = {}
        self.replacements = {}
        self.installed = []
        self.slots = []
        self.pen = None
        self._baseline = collections.Counter()
        self.selftest_result = None
        # Off by default: a 480 frame/s run would flood this. Cleanup tests
        # turn it on because they need the argument order of releases.
        self.record_events = False
        self.events = collections.deque(maxlen=20000)

    # -- installation -------------------------------------------------------
    def install(self, server_module, require_env=True):
        if require_env and os.environ.get(STUB_ENV) != "1":
            raise RuntimeError(
                "refusing to install input stubs without "
                f"{STUB_ENV}=1; simulated traffic must never reach the OS"
            )

        for name in INJECTOR_NAMES:
            self.originals[name] = getattr(server_module, name)
            replacement = self._recorder(name)
            self.replacements[name] = replacement
            setattr(server_module, name, replacement)
            self.installed.append(name)

        self.originals["pen_injector"] = server_module.pen_injector
        self.pen = StubPen(self.calls)
        server_module.pen_injector = self.pen
        self.installed.append("pen_injector")

        self.slots = list(server_module._SLOTS)
        for slot in self.slots:
            slot.pad = StubPad(slot.index, self.calls)
            slot.ws = None
            slot.loop = None
        self.installed.append("_SLOTS[].pad")

        # vgamepad is optional (and absent on the hardware-free CI runner), so
        # BUTTON_MAP would be empty there and button frames would be dropped
        # before reaching StubPad. Give the stub its own map so press/release
        # frames are exercised identically on every platform.
        if not getattr(server_module, "BUTTON_MAP", None):
            server_module.BUTTON_MAP = {
                "A": 0, "B": 1, "X": 2, "Y": 3, "LB": 4, "RB": 5,
                "LS": 6, "RS": 7, "START": 8, "BACK": 9,
                "DPAD_UP": 10, "DPAD_DOWN": 11,
                "DPAD_LEFT": 12, "DPAD_RIGHT": 13,
            }
            self.installed.append("BUTTON_MAP")

        if getattr(server_module, "vg", None) is not None:
            self.originals["vg.VX360Gamepad"] = server_module.vg.VX360Gamepad
            server_module.vg.VX360Gamepad = self._forbidden_pad()
            self.installed.append("vg.VX360Gamepad")

        self._hook_os(server_module)
        return self

    def _recorder(self, name):
        calls = self.calls
        events = self.events

        def _record(*args, **kwargs):
            calls[name] += 1
            if self.record_events:
                events.append((name, args))
            return None

        _record.__name__ = name
        return _record

    @staticmethod
    def _forbidden_pad():
        def _no_pad(*args, **kwargs):
            raise RuntimeError(
                "a real virtual gamepad was requested during a perf run; "
                "this run is invalid and has been aborted"
            )

        return _no_pad

    def _hook_os(self, server_module):
        user32 = getattr(server_module, "user32", None)
        if user32 is None:
            return
        for name in OS_HOOK_NAMES:
            try:
                original = getattr(user32, name)
            except AttributeError:
                continue
            self.originals[f"user32.{name}"] = original
            setattr(user32, name, self._os_recorder(name))
            self.installed.append(f"user32.{name}")

    def _os_recorder(self, name):
        os_calls = self.os_calls

        def _record(*args, **kwargs):
            os_calls[name] += 1
            return 0

        return _record

    # -- verification -------------------------------------------------------
    def selftest(self):
        """Prove the replacement layer is live before any traffic is sent."""
        hits = {}
        for name, replacement in self.replacements.items():
            before = self.calls[name]
            replacement()              # every replacement accepts no arguments
            hits[name] = self.calls[name] - before

        before = self.calls["pen.send"]
        self.pen.send()
        hits["pen_injector"] = self.calls["pen.send"] - before

        if self.slots:
            pad = self.slots[0].pad
            before = self.calls["pad.update"]
            pad.update()
            pad.left_joystick(x_value=1, y_value=1)
            hits["_SLOTS[].pad"] = self.calls["pad.update"] - before

        failed = [name for name, delta in hits.items() if delta != 1]
        self.selftest_result = {
            "ok": not failed and not self.os_calls,
            "hits": hits,
            "failed": failed,
            "os_calls": dict(self.os_calls),
        }
        self._baseline = collections.Counter(self.calls)
        return self.selftest_result

    def proof(self):
        """What actually happened during the run. Every OS counter must be 0."""
        runtime = {k: v - self._baseline.get(k, 0) for k, v in self.calls.items()}
        runtime = {k: v for k, v in runtime.items() if v}
        return {
            "ok": bool(
                not self.os_calls
                and self.selftest_result
                and self.selftest_result["ok"]
            ),
            "installed": sorted(self.installed),
            "selftest": self.selftest_result,
            "calls": dict(sorted(runtime.items())),
            "os_calls": dict(self.os_calls),
            "originals_never_invoked": not self.os_calls,
        }

    def assert_clean(self):
        proof = self.proof()
        if not proof["ok"]:
            raise AssertionError(f"input stubs were bypassed: {proof}")
        return proof


_INSTALLED = {}


def install(server_module, require_env=True):
    """Install the input stubs on `server_module`.

    Idempotent: a second call returns the stub that is already live, so two
    test modules can share one installation instead of stacking a second
    layer of replacements on top of the first.
    """
    key = id(server_module)
    existing = _INSTALLED.get(key)
    if existing is not None:
        return existing
    stub = InputStub().install(server_module, require_env=require_env)
    stub.selftest()
    _INSTALLED[key] = stub
    return stub
