"""Forced-disconnect cleanup, at a size that fits in CI.

The full 200-iteration run belongs in `run.py`; this keeps a small number so
the check stays fast and deterministic. It proves the server returns to a
clean state and that releases were requested through the input layer. It does
not prove Windows received them.
"""

import unittest

import server
from tools.perf import cleanup, stub as stub_mod

STUB = None


def setUpModule():
    global STUB
    STUB = stub_mod.InputStub().install(server, require_env=False)
    STUB.selftest()


class CleanupTest(unittest.IsolatedAsyncioTestCase):
    async def test_forced_and_graceful_disconnects_leave_no_state(self):
        report = await cleanup.cleanup_suite(server, STUB, iterations=20, forced_ratio=0.5)
        self.assertTrue(report["ok"], report)
        self.assertGreater(report["forced"], 0, "no forced disconnects were exercised")
        self.assertGreater(report["graceful"], 0, "no graceful disconnects were exercised")
        self.assertEqual(report["slots_busy_after"], 0)
        self.assertEqual(report["phone_count_after"], 0)

    async def test_no_slot_stays_busy_after_a_burst(self):
        report = await cleanup.cleanup_suite(server, STUB, iterations=12, forced_ratio=1.0)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["forced"], 12)


if __name__ == "__main__":
    unittest.main()
