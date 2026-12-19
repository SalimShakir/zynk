"""The static tripwire must pass on the real file and fail on a tampered one.

Every test here reads the *real* `server.py`, injects one change into a copy
of it, and runs the guard against that copy. The "current code passes" case
runs the guard against the repository file itself, with no copy at all.
"""

import os
import tempfile
import unittest

from tools.perf import guard
from tools.perf import protected_symbols as ps


class GuardTest(unittest.TestCase):
    def test_real_hot_path_is_frozen(self):
        result = guard.run()
        self.assertTrue(result["ok"], result["violations"])
        self.assertIn("press_key", result["seen"]["bare"])
        self.assertIn("ws.send_str", result["seen"]["dotted"])
        self.assertGreater(len(result["seen"]["bare"]), 10)

    def _tampered(self, old, new):
        with open(os.path.join(guard.ROOT, "server.py"), "r", encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn(old, source)
        source = source.replace(old, new, 1)
        handle = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8")
        handle.write(source)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def test_detects_blocking_sleep(self):
        path = self._tampered(
            "        async for msg in ws:\n",
            "        async for msg in ws:\n            time.sleep(0.001)\n",
        )
        result = guard.run(path)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("time.sleep" in v for v in result["violations"]), result["violations"]
        )

    def test_detects_unregistered_call(self):
        path = self._tampered(
            "        async for msg in ws:\n",
            "        async for msg in ws:\n            export_everything()\n",
        )
        result = guard.run(path)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("export_everything" in v for v in result["violations"]), result["violations"]
        )

    def test_detects_removed_cleanup(self):
        path = self._tampered(
            "        _release_slot(slot)\n", "        pass  # _release_slot removed\n"
        )
        result = guard.run(path)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("_release_slot" in v for v in result["violations"]), result["violations"]
        )

    # -- M3 Phase 0 (audit R1): the guard must see dotted calls too -----------
    #
    # Before this phase ALLOWED_BARE_CALLS only governed bare names, so a
    # dotted call such as FEATURES.dispatch(data) sailed straight through the
    # tripwire. The tests below pin that hole shut.

    def test_feature_dispatch_hook_is_registered(self):
        """M2 registers the feature hook deliberately, and only as a dotted call."""
        self.assertIn("FEATURES.dispatch", ps.ALLOWED_DOTTED_CALLS)
        self.assertNotIn("FEATURES.dispatch", ps.ALLOWED_BARE_CALLS)
        self.assertNotIn("FEATURES.dispatch", ps.ALLOWED_CHAINED_CALLS)
        self.assertNotIn("FEATURES.dispatch", ps.ALLOWED_ATTRIBUTE_READS)

    def test_feature_dispatch_hook_fails_without_its_registration(self):
        """The registration is the only thing that allows the hook.

        Take it away and the *real* repository - not a copy - is rejected.
        """
        rules = ps.PROTECTED_FUNCTIONS[ps.HOT_PATH]
        original = rules["dotted"]
        rules["dotted"] = frozenset(n for n in original if n != "FEATURES.dispatch")
        try:
            result = guard.run()
        finally:
            rules["dotted"] = original
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("FEATURES.dispatch" in v for v in result["violations"]),
            result["violations"],
        )

    def test_real_code_passes_and_is_reported(self):
        """The repository as it stands passes, and the report says what it saw."""
        result = guard.run()
        self.assertTrue(result["ok"], result["violations"])
        self.assertIn("press_key", result["seen"]["bare"])
        self.assertIn("ws.send_str", result["seen"]["dotted"])
        self.assertIn("FEATURES.dispatch", result["seen"]["dotted"])
        self.assertIn(
            "asyncio.get_running_loop().run_in_executor", result["seen"]["chained"]
        )
        self.assertIn("msg.data", result["seen"]["attributes"])
        self.assertIn("execute_macro", result["seen"]["functions"])

    def test_registered_feature_dispatch_hook_is_accepted(self):
        """The M2 hook is in the real server.py and the guard accepts it."""
        with open(os.path.join(guard.ROOT, "server.py"), "r", encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("await FEATURES.dispatch(", source)
        self.assertIn("device_id=feature_device", source)
        result = guard.run()
        self.assertTrue(result["ok"], result["violations"])
        self.assertIn("FEATURES.dispatch", result["seen"]["dotted"])

    def test_the_device_fingerprint_call_is_registered(self):
        """M2.5 identifies a phone by the hash of its token.

        That call is a dotted call in the hot path, so it has to be
        registered deliberately - and it is.
        """
        self.assertIn("FEATURES.device_id", ps.ALLOWED_DOTTED_CALLS)
        self.assertNotIn("FEATURES.device_id", ps.ALLOWED_BARE_CALLS)
        self.assertNotIn("FEATURES.device_id", ps.ALLOWED_CHAINED_CALLS)
        result = guard.run()
        self.assertTrue(result["ok"], result["violations"])
        self.assertIn("FEATURES.device_id", result["seen"]["dotted"])

    def test_the_device_fingerprint_call_fails_without_its_registration(self):
        """Take the registration away and the real repository is rejected."""
        rules = ps.PROTECTED_FUNCTIONS[ps.HOT_PATH]
        original = rules["dotted"]
        rules["dotted"] = frozenset(n for n in original if n != "FEATURES.device_id")
        try:
            result = guard.run()
        finally:
            rules["dotted"] = original
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("FEATURES.device_id" in v for v in result["violations"]),
            result["violations"],
        )

    def test_registered_hook_is_accepted_anywhere_in_the_loop(self):
        """The registration covers the hook wherever it is planted."""
        path = self._tampered(
            "        async for msg in ws:\n",
            "        async for msg in ws:\n            await FEATURES.dispatch(data)\n",
        )
        result = guard.run(path)
        self.assertTrue(result["ok"], result["violations"])

    def test_detects_unregistered_dotted_call(self):
        path = self._tampered(
            "        async for msg in ws:\n",
            "        async for msg in ws:\n            FEATURES.telemetry(data)\n",
        )
        result = guard.run(path)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("FEATURES.telemetry" in v for v in result["violations"]),
            result["violations"],
        )
        self.assertTrue(
            any("unregistered dotted call" in v for v in result["violations"]),
            result["violations"],
        )

    def test_detects_unregistered_attribute_read(self):
        path = self._tampered(
            "        async for msg in ws:\n",
            "        async for msg in ws:\n            _ = FEATURES.state\n",
        )
        result = guard.run(path)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("FEATURES.state" in v for v in result["violations"]),
            result["violations"],
        )
        self.assertTrue(
            any("unregistered attribute read" in v for v in result["violations"]),
            result["violations"],
        )

    def test_detects_dunder_attribute(self):
        path = self._tampered(
            "        async for msg in ws:\n",
            "        async for msg in ws:\n            _ = msg.__class__\n",
        )
        result = guard.run(path)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("dunder" in v for v in result["violations"]), result["violations"]
        )

    def test_detects_chained_call(self):
        path = self._tampered(
            "        async for msg in ws:\n",
            "        async for msg in ws:\n            await FEATURES().dispatch(data)\n",
        )
        result = guard.run(path)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("unregistered chained call" in v for v in result["violations"]),
            result["violations"],
        )

    def test_detects_dynamic_dispatch(self):
        """A callable looked up at runtime is reported, not silently accepted."""
        path = self._tampered(
            "        async for msg in ws:\n",
            "        async for msg in ws:\n            _HANDLERS[t](data)\n",
        )
        result = guard.run(path)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("subscript call" in v for v in result["violations"]), result["violations"]
        )

    def test_execute_macro_is_protected(self):
        """M1 skipped execute_macro; M3 Phase 0 brings it under the guard."""
        path = self._tampered(
            "    pressed_pad = set()\n",
            "    pressed_pad = set()\n    FEATURES.dispatch(steps)\n",
        )
        result = guard.run(path)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("FEATURES.dispatch" in v for v in result["violations"]),
            result["violations"],
        )
        self.assertTrue(
            any("execute_macro" in v for v in result["violations"]), result["violations"]
        )

    def test_execute_macro_cleanup_is_required(self):
        """Removing release_pressed() would leave a key held down."""
        path = self._tampered(
            "        release_pressed()\n", "        pass  # release_pressed removed\n"
        )
        result = guard.run(path)
        self.assertFalse(result["ok"])
        self.assertTrue(
            any("release_pressed" in v for v in result["violations"]),
            result["violations"],
        )


if __name__ == "__main__":
    unittest.main()
