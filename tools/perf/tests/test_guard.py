"""The static tripwire must pass on the real file and fail on a tampered one."""

import os
import tempfile
import unittest

from tools.perf import guard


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


if __name__ == "__main__":
    unittest.main()
