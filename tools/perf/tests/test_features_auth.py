"""Focused tests for the M2.5 capability and authorization layer.

Five things are checked here:

  * **Authorization** - default-deny. An action runs only when the owner
    granted the device the capability the action declares, and revoking
    the grant stops it again.
  * **Malformed arguments** - a request with the wrong shape, the wrong
    type, a missing argument or an unknown argument never reaches a
    handler.
  * **Approval nonces** - short-lived, single-use, and bound to the
    action, the device and the connection. No replay, no expiry abuse,
    no cross-connection use.
  * **Connection isolation** - one phone's approval is useless to
    another, and one phone's refusal never reaches another.
  * **Audit** - every refusal and every run leaves a record with the
    device id, the action id, the result and the duration - and no
    secrets.

The real-time input path is deliberately outside all of this: a phone
that has no grants at all can still send input exactly as before.
"""

import asyncio
import json
import os
import shutil
import tempfile
import unittest

import aiohttp

import server
from features import (
    ACK_TYPE,
    CAP_MONITOR,
    CAP_NOTIFY,
    CAP_PC,
    MESSAGE_TYPE,
    ApprovalStore,
    AuditLog,
    FeatureService,
    device_id,
)
from features.registry import Registry, valid_action_id, validate_args
from tools.perf import local, probe, stub as stub_mod

STUB = None

PIN = "975310"

# Two paired phones, as the capability store sees them: a fingerprint of
# the device token, never the token itself.
DEV1 = "0123456789abcdef"
DEV2 = "fedcba9876543210"

# A bearer credential that must never reach a file.
SECRET_TOKEN = "super-secret-device-token-value"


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


class FakeClock:
    """A clock the test drives by hand."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class ServiceTestCase(unittest.IsolatedAsyncioTestCase):
    """A service with a fake clock, for tests that need precise time."""

    async def asyncSetUp(self):
        self.clock = FakeClock()
        self.approvals = ApprovalStore(clock=self.clock)
        self.service = FeatureService(approvals=self.approvals)
        self.service.start()
        self.calls = []
        self.addAsyncCleanup(self.service.stop)

    def register(self, action_id, handler=None, **kwargs):
        """Register an action that records its arguments."""
        if handler is None:
            handler = lambda args: self.calls.append(args)   # noqa: E731
        self.service.register(action_id, handler, **kwargs)
        self.addCleanup(self.service.unregister, action_id)
        return handler

    async def dispatch(self, payload, device=None, connection=1):
        return await self.service.dispatch(
            payload, device_id=device, connection_id=connection
        )


# ---------------------------------------------------------------- registry
class RegistryTest(unittest.TestCase):
    """The registry's own rules."""

    def test_an_action_must_declare_a_capability(self):
        registry = Registry()
        with self.assertRaises(TypeError):
            registry.register("no.cap", lambda args: None)

    def test_an_unknown_capability_cannot_be_registered(self):
        registry = Registry()
        with self.assertRaises(ValueError):
            registry.register("x.y", lambda args: None, cap="not_a_capability")

    def test_a_capability_the_owner_cannot_grant_is_refused(self):
        """Every declared capability must be a grantable one."""
        registry = Registry()
        for cap in (CAP_MONITOR, CAP_PC, CAP_NOTIFY):
            self.assertTrue(
                registry.register(f"x.{cap}", lambda args: None, cap=cap)
            )

    def test_an_unbounded_schema_is_refused(self):
        """An unbounded argument is exactly the hole this closes."""
        registry = Registry()
        with self.assertRaises(ValueError):
            registry.register("x.y", lambda args: None, cap=CAP_MONITOR,
                              args={"name": str})
        with self.assertRaises(ValueError):
            registry.register("x.z", lambda args: None, cap=CAP_MONITOR,
                              args={"count": int})

    def test_an_absurd_string_bound_is_refused(self):
        """A bounded string still has to be a sane length."""
        registry = Registry()
        with self.assertRaises(ValueError):
            registry.register("x.y", lambda args: None, cap=CAP_MONITOR,
                              args={"name": (str, 0, 10_000_000)})

    def test_an_action_id_may_not_end_in_a_newline(self):
        """The matcher must not accept a trailing newline."""
        registry = Registry()
        self.assertFalse(valid_action_id("a" * 64 + "\n"))
        self.assertFalse(valid_action_id("x.y\n"))
        self.assertTrue(valid_action_id("x.y"))
        self.assertFalse(valid_action_id("x" * 65))

    def test_a_huge_integer_is_refused_not_crashed(self):
        """A huge int in a float schema is a bad argument, not a crash."""
        values, error, _ = validate_args(
            {"ratio": (float, 0.0, 1.0)}, {"ratio": 10 ** 400}
        )
        self.assertEqual(error, "bad_arg")

    def test_a_huge_integer_bound_does_not_crash_registration(self):
        registry = Registry()
        # An integer bound is always finite; it must not raise
        # OverflowError.
        self.assertTrue(registry.register(
            "x.y", lambda args: None, cap=CAP_MONITOR,
            args={"ratio": (float, 0.0, 10 ** 400)},
        ))

    def test_a_malformed_action_id_is_refused(self):
        registry = Registry()
        for bad in ("", "has space", "../etc/passwd", "a" * 100, 42, None):
            with self.assertRaises(ValueError):
                registry.register(bad, lambda args: None, cap=CAP_MONITOR)

    def test_a_duplicate_id_is_refused(self):
        registry = Registry()
        self.assertTrue(registry.register("x.y", lambda args: None, cap=CAP_MONITOR))
        self.assertFalse(registry.register("x.y", lambda args: None, cap=CAP_MONITOR))


class ArgumentValidationTest(unittest.TestCase):
    """The schema checker, on its own."""

    SCHEMA = {
        "count": (int, 0, 10),
        "ratio": (float, 0.0, 1.0),
        "label": (str, 1, 8),
        "flag": bool,
        "note": (str, 0, 16, True),
    }

    def check(self, args):
        return validate_args(self.SCHEMA, args)

    def test_valid_arguments_pass(self):
        values, error, detail = self.check(
            {"count": 3, "ratio": 0.5, "label": "ok", "flag": True}
        )
        self.assertIsNone(error)
        self.assertEqual(values["count"], 3)
        self.assertEqual(values["label"], "ok")

    def test_an_optional_argument_may_be_omitted(self):
        values, error, _ = self.check(
            {"count": 1, "ratio": 0.0, "label": "x", "flag": False}
        )
        self.assertIsNone(error)
        self.assertNotIn("note", values)

    def test_an_unknown_argument_is_refused(self):
        values, error, detail = self.check(
            {"count": 1, "ratio": 0.0, "label": "x", "flag": True, "extra": 1}
        )
        self.assertEqual(error, "unknown_arg")
        self.assertEqual(values, {})

    def test_a_missing_argument_is_refused(self):
        values, error, detail = self.check({"count": 1, "ratio": 0.0, "flag": True})
        self.assertEqual(error, "missing_arg")
        self.assertIn("label", detail)

    def test_a_wrong_type_is_refused(self):
        values, error, detail = self.check(
            {"count": "3", "ratio": 0.0, "label": "x", "flag": True}
        )
        self.assertEqual(error, "bad_arg")
        self.assertIn("count", detail)

    def test_a_boolean_is_not_an_integer(self):
        """JSON true is not the number 1, even though Python says so."""
        values, error, _ = self.check(
            {"count": True, "ratio": 0.0, "label": "x", "flag": True}
        )
        self.assertEqual(error, "bad_arg")

    def test_an_integer_is_not_a_boolean(self):
        values, error, _ = self.check(
            {"count": 1, "ratio": 0.0, "label": "x", "flag": 1}
        )
        self.assertEqual(error, "bad_arg")

    def test_a_float_is_not_an_integer(self):
        """No silent truncation of a number the phone sent."""
        values, error, _ = self.check(
            {"count": 3.0, "ratio": 0.0, "label": "x", "flag": True}
        )
        self.assertEqual(error, "bad_arg")

    def test_a_string_is_not_a_number(self):
        values, error, _ = self.check(
            {"count": "3", "ratio": "0.5", "label": "x", "flag": True}
        )
        self.assertEqual(error, "bad_arg")

    def test_an_integer_may_satisfy_a_float(self):
        """A lossless widening is fine: 1 is a valid 1.0."""
        values, error, _ = self.check(
            {"count": 1, "ratio": 1, "label": "x", "flag": True}
        )
        self.assertIsNone(error)
        self.assertEqual(values["ratio"], 1)

    def test_an_out_of_range_number_is_refused(self):
        values, error, detail = self.check(
            {"count": 99, "ratio": 0.0, "label": "x", "flag": True}
        )
        self.assertEqual(error, "bad_arg")
        self.assertIn("count", detail)

    def test_an_out_of_range_string_is_refused(self):
        values, error, _ = self.check(
            {"count": 1, "ratio": 0.0, "label": "x" * 20, "flag": True}
        )
        self.assertEqual(error, "bad_arg")

    def test_args_must_be_an_object(self):
        for bad in (None, [], "x", 7, True):
            values, error, _ = self.check(bad)
            self.assertEqual(error, "bad_args", bad)

    def test_nan_does_not_pass_a_float_range(self):
        """Python's JSON decoder accepts NaN; a range check does not.

        NaN compares False to every bound, so without an explicit
        finiteness check it would sail through any float schema.
        """
        values, error, detail = self.check(
            {"count": 1, "ratio": float("nan"), "label": "x", "flag": True}
        )
        self.assertEqual(error, "bad_arg")
        self.assertIn("finite", detail)

    def test_infinity_does_not_pass_a_float_range(self):
        values, error, _ = self.check(
            {"count": 1, "ratio": float("inf"), "label": "x", "flag": True}
        )
        self.assertEqual(error, "bad_arg")

    def test_a_non_finite_bound_is_refused_at_registration(self):
        registry = Registry()
        with self.assertRaises(ValueError):
            registry.register("x.y", lambda args: None, cap=CAP_MONITOR,
                              args={"ratio": (float, 0.0, float("inf"))})
        with self.assertRaises(ValueError):
            registry.register("x.z", lambda args: None, cap=CAP_MONITOR,
                              args={"ratio": (float, float("nan"), 1.0)})

    def test_an_argument_name_cannot_smuggle_text_into_the_audit(self):
        """The name comes from the phone; it is not repeated in the detail."""
        values, error, detail = self.check(
            {"count": 1, "ratio": 0.0, "label": "x", "flag": True,
             "a-secret-token-value": 1}
        )
        self.assertEqual(error, "unknown_arg")
        self.assertNotIn("a-secret-token-value", detail)


# ------------------------------------------------------------ capabilities
class CapabilityStoreTest(unittest.TestCase):
    """The owner's grant store."""

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="zynk-caps-")
        self.path = os.path.join(self.folder, "capabilities.json")
        self.addCleanup(shutil.rmtree, self.folder, True)

    def test_the_default_is_deny(self):
        from features.capabilities import CapabilityStore

        store = CapabilityStore(self.path)
        self.assertFalse(store.has(DEV1, CAP_MONITOR))
        self.assertEqual(store.grants(DEV1), set())

    def test_a_grant_persists(self):
        from features.capabilities import CapabilityStore

        store = CapabilityStore(self.path)
        self.assertTrue(store.grant(DEV1, CAP_MONITOR))
        store = CapabilityStore(self.path)
        self.assertTrue(store.has(DEV1, CAP_MONITOR))
        self.assertFalse(store.has(DEV2, CAP_MONITOR))

    def test_a_revocation_persists(self):
        from features.capabilities import CapabilityStore

        store = CapabilityStore(self.path)
        store.grant(DEV1, CAP_MONITOR)
        self.assertTrue(store.revoke(DEV1, CAP_MONITOR))
        store = CapabilityStore(self.path)
        self.assertFalse(store.has(DEV1, CAP_MONITOR))

    def test_an_unknown_capability_cannot_be_granted(self):
        from features.capabilities import CapabilityStore

        store = CapabilityStore(self.path)
        self.assertFalse(store.grant(DEV1, "not_a_capability"))
        self.assertFalse(store.has(DEV1, "not_a_capability"))

    def test_a_raw_token_cannot_be_persisted(self):
        """The invariant is enforced at the persistence boundary.

        Not only at the owner-facing wrapper: the store itself refuses
        anything that is not a device fingerprint, so no code path can
        write a bearer credential into capabilities.json.
        """
        from features.capabilities import CapabilityStore

        store = CapabilityStore(self.path)
        self.assertFalse(store.grant(SECRET_TOKEN, CAP_MONITOR))
        self.assertFalse(store.has(SECRET_TOKEN, CAP_MONITOR))
        self.assertFalse(store.revoke(SECRET_TOKEN, CAP_MONITOR))
        self.assertFalse(store.revoke_all(SECRET_TOKEN))
        store.grant(DEV1, CAP_MONITOR)
        with open(self.path, "r", encoding="utf-8") as fh:
            blob = fh.read()
        self.assertNotIn(SECRET_TOKEN, blob)

    def test_an_old_file_holding_a_token_is_scrubbed(self):
        """A file written by an older version must not keep a token alive."""
        import json as _json

        from features.capabilities import CapabilityStore

        with open(self.path, "w", encoding="utf-8") as fh:
            _json.dump(
                {"version": 1,
                 "devices": {SECRET_TOKEN: {"monitor": True},
                             DEV1: {"monitor": True}}},
                fh,
            )
        store = CapabilityStore(self.path)
        self.assertTrue(store.has(DEV1, CAP_MONITOR))
        self.assertFalse(store.has(SECRET_TOKEN, CAP_MONITOR))
        # The scrubbed entry is not written back out either.
        store.grant(DEV1, CAP_PC)
        with open(self.path, "r", encoding="utf-8") as fh:
            blob = fh.read()
        self.assertNotIn(SECRET_TOKEN, blob)

    def test_the_token_is_never_written(self):
        """The store is keyed by a fingerprint, never by the token."""
        from features.capabilities import CapabilityStore

        token = "super-secret-device-token"
        fingerprint = device_id(token)
        store = CapabilityStore(self.path)
        store.grant(fingerprint, CAP_MONITOR)
        with open(self.path, "r", encoding="utf-8") as fh:
            blob = fh.read()
        self.assertNotIn(token, blob)
        self.assertIn(fingerprint, blob)

    def test_the_fingerprint_is_stable_and_short(self):
        token = "abc"
        self.assertEqual(device_id(token), device_id(token))
        self.assertNotEqual(device_id(token), device_id("abd"))
        self.assertEqual(len(device_id(token)), 16)

    def test_an_empty_token_has_no_fingerprint(self):
        """A caller that forgets to identify the device gets default-deny."""
        self.assertEqual(device_id(None), "")
        self.assertEqual(device_id(""), "")
        self.assertEqual(device_id("   "), "")

    def test_the_fingerprint_ignores_surrounding_whitespace(self):
        """The same token must always give the same fingerprint."""
        self.assertEqual(device_id(" abc "), device_id("abc"))


# ----------------------------------------------------------------- approvals
class ApprovalStoreTest(unittest.TestCase):
    """The nonce store, on its own."""

    def setUp(self):
        self.clock = FakeClock()
        self.store = ApprovalStore(ttl=6.0, arm_delay=1.5, clock=self.clock)

    def test_a_nonce_must_be_armed_before_it_works(self):
        nonce = self.store.issue("a.b", DEV1, "conn1")
        self.assertIsNotNone(nonce)
        self.assertFalse(self.store.consume(nonce, "a.b", DEV1, "conn1"))
        self.clock.advance(1.5)
        self.assertTrue(self.store.consume(nonce, "a.b", DEV1, "conn1"))

    def test_a_nonce_is_single_use(self):
        nonce = self.store.issue("a.b", DEV1, "conn1")
        self.clock.advance(2.0)
        self.assertTrue(self.store.consume(nonce, "a.b", DEV1, "conn1"))
        self.assertFalse(self.store.consume(nonce, "a.b", DEV1, "conn1"))

    def test_a_nonce_expires(self):
        nonce = self.store.issue("a.b", DEV1, "conn1")
        self.clock.advance(6.5)
        self.assertFalse(self.store.consume(nonce, "a.b", DEV1, "conn1"))
        self.assertEqual(self.store.pending_count(), 0)

    def test_a_nonce_is_bound_to_the_action(self):
        nonce = self.store.issue("a.b", DEV1, "conn1")
        self.clock.advance(2.0)
        self.assertFalse(self.store.consume(nonce, "a.other", DEV1, "conn1"))
        # A wrong guess must not burn a legitimate nonce.
        self.assertTrue(self.store.consume(nonce, "a.b", DEV1, "conn1"))

    def test_a_nonce_is_bound_to_the_device(self):
        nonce = self.store.issue("a.b", DEV1, "conn1")
        self.clock.advance(2.0)
        self.assertFalse(self.store.consume(nonce, "a.b", DEV2, "conn1"))
        self.assertTrue(self.store.consume(nonce, "a.b", DEV1, "conn1"))

    def test_a_nonce_is_bound_to_the_connection(self):
        nonce = self.store.issue("a.b", DEV1, "conn1")
        self.clock.advance(2.0)
        self.assertFalse(self.store.consume(nonce, "a.b", DEV1, "conn2"))
        self.assertTrue(self.store.consume(nonce, "a.b", DEV1, "conn1"))

    def test_an_unknown_nonce_is_refused(self):
        self.assertFalse(self.store.consume("nope", "a.b", DEV1, "conn1"))
        self.assertFalse(self.store.consume("", "a.b", DEV1, "conn1"))
        self.assertFalse(self.store.consume(None, "a.b", DEV1, "conn1"))

    def test_the_pending_count_is_capped(self):
        store = ApprovalStore(ttl=60.0, arm_delay=0.0, max_pending=4,
                              clock=self.clock)
        for _ in range(4):
            self.assertIsNotNone(store.issue("a.b", DEV1, "conn1"))
        self.assertIsNone(store.issue("a.b", DEV1, "conn1"))
        self.assertEqual(store.pending_count(), 4)

    def test_a_disconnect_revokes_the_pending_approvals(self):
        nonce = self.store.issue("a.b", DEV1, "conn1")
        self.assertEqual(self.store.revoke_connection("conn1"), 1)
        self.clock.advance(2.0)
        self.assertFalse(self.store.consume(nonce, "a.b", DEV1, "conn1"))

    def test_two_nonces_are_never_equal(self):
        seen = {self.store.issue("a.b", DEV1, f"c{i}") for i in range(20)}
        self.assertEqual(len(seen), 20)


# ------------------------------------------------------------ authorization
class AuthorizationTest(ServiceTestCase):
    """Default-deny, grants and revocation."""

    async def test_an_ungranted_device_is_refused(self):
        self.register("test.run", cap=CAP_MONITOR)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run"}, device=DEV1
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "not_granted")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [], "a refused request reached the handler")

    async def test_a_device_with_no_id_at_all_is_refused(self):
        """An unauthenticated caller gets nothing."""
        self.register("test.run", cap=CAP_MONITOR)
        result = await self.dispatch({"t": MESSAGE_TYPE, "id": "test.run"})
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "not_granted")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_a_granted_device_may_run_the_action(self):
        self.register("test.run", cap=CAP_MONITOR)
        self.service.grant_capability(DEV1, CAP_MONITOR)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run"}, device=DEV1
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(await _wait_for(lambda: self.calls))

    async def test_a_grant_is_for_one_capability_only(self):
        self.register("test.run", cap=CAP_MONITOR)
        self.service.grant_capability(DEV1, CAP_PC)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run"}, device=DEV1
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "not_granted")

    async def test_a_grant_is_for_one_device_only(self):
        self.register("test.run", cap=CAP_MONITOR)
        self.service.grant_capability(DEV1, CAP_MONITOR)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run"}, device=DEV2
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "not_granted")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_revocation_takes_effect_at_once(self):
        self.register("test.run", cap=CAP_MONITOR)
        self.service.grant_capability(DEV1, CAP_MONITOR)
        self.assertTrue(
            (await self.dispatch(
                {"t": MESSAGE_TYPE, "id": "test.run"}, device=DEV1))["ok"]
        )
        self.assertTrue(await _wait_for(lambda: self.calls))
        self.assertTrue(self.service.revoke_capability(DEV1, CAP_MONITOR))
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run"}, device=DEV1
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "not_granted")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.calls), 1, "a revoked device still ran the action")

    async def test_revoking_everything_works_too(self):
        self.register("test.run", cap=CAP_MONITOR)
        self.service.grant_capability(DEV1, CAP_MONITOR)
        self.service.grant_capability(DEV1, CAP_PC)
        self.assertTrue(self.service.revoke_all_capabilities(DEV1))
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run"}, device=DEV1
        )
        self.assertEqual(result["e"], "not_granted")

    async def test_the_capability_check_comes_before_the_schema_check(self):
        """An ungranted device learns nothing about the schema."""
        self.register(
            "test.run", cap=CAP_MONITOR, args={"count": (int, 0, 10)}
        )
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run", "args": {"count": "nonsense"}},
            device=DEV1,
        )
        self.assertEqual(result["e"], "not_granted")
        self.assertNotEqual(result["e"], "bad_arg")

    async def test_an_unknown_action_is_refused(self):
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.nothing"}, device=DEV1
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "unknown_action")

    async def test_a_malformed_frame_is_refused(self):
        for payload in (
            {"t": MESSAGE_TYPE},
            {"t": MESSAGE_TYPE, "id": 42},
            {"t": MESSAGE_TYPE, "id": ""},
        ):
            result = await self.dispatch(payload, device=DEV1)
            self.assertFalse(result["ok"], payload)
            self.assertEqual(result["e"], "bad_frame", payload)


class MalformedArgumentTest(ServiceTestCase):
    """A malformed request never reaches a handler."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service.grant_capability(DEV1, CAP_MONITOR)
        self.register(
            "test.run",
            cap=CAP_MONITOR,
            args={"count": (int, 0, 10), "label": (str, 1, 8)},
        )

    async def test_an_unknown_argument_is_refused(self):
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run", "args": {"count": 1, "x": 2}},
            device=DEV1,
        )
        self.assertEqual(result["e"], "unknown_arg")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_a_missing_argument_is_refused(self):
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run", "args": {"count": 1}},
            device=DEV1,
        )
        self.assertEqual(result["e"], "missing_arg")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_a_wrong_type_is_refused(self):
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run",
             "args": {"count": "1", "label": "x"}},
            device=DEV1,
        )
        self.assertEqual(result["e"], "bad_arg")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_an_out_of_range_value_is_refused(self):
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run",
             "args": {"count": 99, "label": "x"}},
            device=DEV1,
        )
        self.assertEqual(result["e"], "bad_arg")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_args_must_be_an_object(self):
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run", "args": [1, 2, 3]},
            device=DEV1,
        )
        self.assertEqual(result["e"], "bad_args")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_a_valid_request_still_runs(self):
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run",
             "args": {"count": 3, "label": "ok"}},
            device=DEV1,
        )
        self.assertTrue(result["ok"], result)
        self.assertTrue(await _wait_for(lambda: self.calls))
        self.assertEqual(self.calls, [{"count": 3, "label": "ok"}])

    async def test_the_rejected_value_is_not_echoed_back(self):
        """A refused argument must not come back in the answer."""
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run",
             "args": {"count": 1, "label": "x" * 5000}},
            device=DEV1,
        )
        self.assertEqual(result["e"], "bad_arg")
        self.assertNotIn("x" * 100, json.dumps(result))


class ApprovalTest(ServiceTestCase):
    """The two-step approval for an action the owner must confirm."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service.grant_capability(DEV1, CAP_PC)
        self.register("test.power", cap=CAP_PC, requires_approval=True)

    async def test_the_first_request_asks_for_approval(self):
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "approval_required")
        self.assertTrue(result.get("nonce"))
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [], "an unapproved request reached the handler")

    async def test_the_second_request_with_the_nonce_runs(self):
        first = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.clock.advance(2.0)
        second = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power", "nonce": first["nonce"]},
            device=DEV1,
            connection=7,
        )
        self.assertTrue(second["ok"], second)
        self.assertTrue(await _wait_for(lambda: self.calls))

    async def test_a_nonce_cannot_be_replayed(self):
        first = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.clock.advance(2.0)
        payload = {"t": MESSAGE_TYPE, "id": "test.power", "nonce": first["nonce"]}
        self.assertTrue((await self.dispatch(payload, device=DEV1,
                                             connection=7))["ok"])
        self.assertTrue(await _wait_for(lambda: self.calls))
        replay = await self.dispatch(payload, device=DEV1, connection=7)
        self.assertFalse(replay["ok"])
        self.assertEqual(replay["e"], "bad_nonce")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.calls), 1, "a replayed nonce ran the action again")

    async def test_an_expired_nonce_is_refused(self):
        first = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.clock.advance(7.0)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power", "nonce": first["nonce"]},
            device=DEV1,
            connection=7,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "bad_nonce")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_a_nonce_expires_exactly_at_its_ttl(self):
        """The expiry boundary is exclusive: six seconds is too late."""
        first = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.clock.advance(6.0)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power", "nonce": first["nonce"]},
            device=DEV1,
            connection=7,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "bad_nonce")

    async def test_a_malformed_nonce_does_not_mint_a_new_one(self):
        """A broken nonce is a bad request, not a request for approval."""
        for bad in (123, "", [], True, {"a": 1}):
            result = await self.dispatch(
                {"t": MESSAGE_TYPE, "id": "test.power", "nonce": bad},
                device=DEV1,
                connection=7,
            )
            self.assertEqual(result["e"], "bad_nonce", bad)
            self.assertIsNone(result.get("nonce"), bad)
        self.assertEqual(self.service.stats()["pending_approvals"], 0)

    async def test_a_nonce_used_too_early_is_refused(self):
        """The arm delay stops a double-tap from confirming."""
        first = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.clock.advance(0.5)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power", "nonce": first["nonce"]},
            device=DEV1,
            connection=7,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "bad_nonce")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_a_nonce_from_another_action_is_refused(self):
        self.register("test.other", cap=CAP_PC, requires_approval=True)
        first = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.clock.advance(2.0)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.other", "nonce": first["nonce"]},
            device=DEV1,
            connection=7,
        )
        self.assertEqual(result["e"], "bad_nonce")

    async def test_a_nonce_from_another_device_is_refused(self):
        self.service.grant_capability(DEV2, CAP_PC)
        first = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.clock.advance(2.0)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power", "nonce": first["nonce"]},
            device=DEV2,
            connection=7,
        )
        self.assertEqual(result["e"], "bad_nonce")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_a_nonce_from_another_connection_is_refused(self):
        first = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.clock.advance(2.0)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power", "nonce": first["nonce"]},
            device=DEV1,
            connection=8,
        )
        self.assertEqual(result["e"], "bad_nonce")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_an_ungranted_device_never_gets_a_nonce(self):
        """A nonce is not free to obtain."""
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV2, connection=9
        )
        self.assertEqual(result["e"], "not_granted")
        self.assertIsNone(result.get("nonce"))

    async def test_a_malformed_request_never_gets_a_nonce(self):
        """The schema check comes before the approval check."""
        self.register("test.args", cap=CAP_PC, requires_approval=True,
                      args={"count": (int, 0, 10)})
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.args", "args": {"count": "x"}},
            device=DEV1,
            connection=7,
        )
        self.assertEqual(result["e"], "bad_arg")
        self.assertIsNone(result.get("nonce"))

    async def test_a_disconnect_revokes_the_pending_approval(self):
        first = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.service.detach(7)
        self.clock.advance(2.0)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power", "nonce": first["nonce"]},
            device=DEV1,
            connection=7,
        )
        self.assertEqual(result["e"], "bad_nonce")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_revoking_the_capability_kills_the_pending_approval(self):
        first = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power"}, device=DEV1, connection=7
        )
        self.service.revoke_capability(DEV1, CAP_PC)
        self.clock.advance(2.0)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.power", "nonce": first["nonce"]},
            device=DEV1,
            connection=7,
        )
        self.assertEqual(result["e"], "not_granted")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_an_action_without_approval_needs_no_nonce(self):
        self.register("test.plain", cap=CAP_MONITOR)
        self.service.grant_capability(DEV1, CAP_MONITOR)
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.plain"}, device=DEV1, connection=7
        )
        self.assertTrue(result["ok"], result)

    async def test_a_revocation_stops_a_queued_action(self):
        """The grant is re-checked when the handler would actually run.

        The request passes the check on the event loop and then waits in
        the executor's queue. If the owner revokes the grant in that
        window, the action must not run.
        """
        release = __import__("threading").Event()
        entered = __import__("threading").Event()
        ran = []

        def blocker(_args):
            entered.set()
            release.wait(10)

        self.service.register("test.block", blocker, cap=CAP_PC)
        self.service.grant_capability(DEV1, CAP_PC)
        # Fill the single worker so the next request has to queue.
        self.assertTrue(
            (await self.dispatch(
                {"t": MESSAGE_TYPE, "id": "test.block"}, device=DEV1,
                connection=7))["ok"]
        )
        self.assertTrue(entered.wait(5))

        self.service.register("test.queued", lambda args: ran.append(args),
                              cap=CAP_PC)
        self.assertTrue(
            (await self.dispatch(
                {"t": MESSAGE_TYPE, "id": "test.queued"}, device=DEV1,
                connection=7))["ok"]
        )
        # Revoke while the queued action is still waiting.
        self.service.revoke_capability(DEV1, CAP_PC)
        release.set()
        self.assertTrue(await _wait_for(lambda: self.service.stats()["revoked"] >= 1))
        await asyncio.sleep(0.1)
        self.assertEqual(ran, [], "a revoked action ran anyway")

    async def test_an_unregistered_action_does_not_run(self):
        """An action removed while it was queued must not run."""
        release = __import__("threading").Event()
        entered = __import__("threading").Event()
        ran = []

        def blocker(_args):
            entered.set()
            release.wait(10)

        self.service.register("test.block", blocker, cap=CAP_PC)
        self.service.grant_capability(DEV1, CAP_PC)
        self.assertTrue(
            (await self.dispatch(
                {"t": MESSAGE_TYPE, "id": "test.block"}, device=DEV1,
                connection=7))["ok"]
        )
        self.assertTrue(entered.wait(5))

        self.service.register("test.queued", lambda args: ran.append(args),
                              cap=CAP_PC)
        self.assertTrue(
            (await self.dispatch(
                {"t": MESSAGE_TYPE, "id": "test.queued"}, device=DEV1,
                connection=7))["ok"]
        )
        self.service.unregister("test.queued")
        release.set()
        self.assertTrue(await _wait_for(lambda: self.service.stats()["revoked"] >= 1))
        await asyncio.sleep(0.1)
        self.assertEqual(ran, [], "an unregistered action ran anyway")


# -------------------------------------------------------------------- audit
class AuditTest(unittest.TestCase):
    """The audit trail."""

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="zynk-audit-")
        self.path = os.path.join(self.folder, "audit.log")
        self.addCleanup(shutil.rmtree, self.folder, True)

    def _read(self):
        if not os.path.exists(self.path):
            return []
        with open(self.path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_a_record_reaches_the_file(self):
        log = AuditLog(self.path)
        log.start()
        self.addCleanup(log.stop)
        log.record(DEV1, "test.run", "ok", 12.5)
        self.assertTrue(log.flush())
        entries = self._read()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["device"], DEV1)
        self.assertEqual(entries[0]["action"], "test.run")
        self.assertEqual(entries[0]["result"], "ok")
        self.assertAlmostEqual(entries[0]["duration_ms"], 12.5, places=1)
        self.assertIn("ts", entries[0])

    def test_the_log_is_append_only(self):
        log = AuditLog(self.path)
        log.start()
        self.addCleanup(log.stop)
        log.record(DEV1, "a.b", "ok", 1.0)
        log.flush()
        log.record(DEV1, "a.b", "refused", 1.0)
        log.flush()
        entries = self._read()
        self.assertEqual([e["result"] for e in entries], ["ok", "refused"])

    def test_a_reason_is_kept_but_bounded(self):
        log = AuditLog(self.path)
        log.start()
        self.addCleanup(log.stop)
        log.record(DEV1, "a.b", "refused", 1.0, "x" * 5000)
        log.flush()
        entries = self._read()
        self.assertLessEqual(len(entries[0]["reason"]), 200)

    def test_the_fields_are_bounded(self):
        """The action id comes from the phone; it may not be an amplifier."""
        log = AuditLog(self.path)
        log.start()
        self.addCleanup(log.stop)
        log.record("d" * 5000, "a" * 5000, "r" * 500, 1.0)
        log.flush()
        entry = self._read()[0]
        self.assertLessEqual(len(entry["device"]), 64)
        self.assertLessEqual(len(entry["action"]), 64)
        self.assertLessEqual(len(entry["result"]), 32)

    def test_the_log_rolls_over_instead_of_growing_without_limit(self):
        """A phone can send invalid frames at a high rate.

        Each one leaves a record, so without a cap the log would grow
        until the disk is full. One previous generation is kept.
        """
        from features import audit as audit_mod

        original = audit_mod.MAX_AUDIT_BYTES
        audit_mod.MAX_AUDIT_BYTES = 512
        self.addCleanup(setattr, audit_mod, "MAX_AUDIT_BYTES", original)

        log = AuditLog(self.path)
        log.start()
        self.addCleanup(log.stop)
        for index in range(200):
            log.record(DEV1, f"test.action-{index}", "refused", 1.0)
        log.flush()
        self.assertTrue(os.path.exists(self.path + ".1"), "the log did not roll over")
        self.assertTrue(os.path.exists(self.path))
        self.assertLessEqual(os.path.getsize(self.path), 4096)
        self.assertLessEqual(os.path.getsize(self.path + ".1"), 4096)
        # The newest records are in the live file, the older ones in the
        # rolled-over generation.
        live = self._read()
        self.assertTrue(live)
        self.assertIn("test.action-199", live[-1]["action"])

    def test_the_writer_runs_on_its_own_daemon_thread(self):
        """The audit must never be written from the event loop."""
        import threading

        log = AuditLog(self.path)
        log.start()
        self.addCleanup(log.stop)
        writers = [t for t in threading.enumerate() if t.name == "zynk-audit"]
        self.assertTrue(writers, "the audit writer did not start")
        for thread in writers:
            self.assertTrue(thread.daemon, "a hung disk would keep the process alive")
        log.record(DEV1, "a.b", "ok", 1.0)
        self.assertTrue(log.flush())
        self.assertEqual(len(self._read()), 1)

    def test_a_restart_does_not_silently_stop_the_writer(self):
        """The old writer must not switch off the new one.

        `stop()` does not wait for the writer thread, so a quick
        stop/start cycle leaves the old thread winding down while the
        new one is already running. If the old thread cleared the
        running flag, auditing would stop without a trace.
        """
        log = AuditLog(self.path)
        log.start()
        self.addCleanup(log.stop)
        log.stop()
        self.assertTrue(log.start())
        log.record(DEV1, "a.b", "ok", 1.0)
        self.assertTrue(log.flush(), "the restarted writer did not drain the queue")
        self.assertEqual(len(self._read()), 1)
        self.assertTrue(log.running)


class ServiceAuditTest(ServiceTestCase):
    """Every request leaves a record - refusals included."""

    async def asyncSetUp(self):
        self.folder = tempfile.mkdtemp(prefix="zynk-audit-")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.path = os.path.join(self.folder, "audit.log")
        self.audit = AuditLog(self.path)
        self.approvals = ApprovalStore(clock=FakeClock())
        self.service = FeatureService(approvals=self.approvals, audit=self.audit)
        self.service.start()
        self.addAsyncCleanup(self.service.stop)
        self.calls = []

    def _entries(self):
        self.audit.flush()
        if not os.path.exists(self.path):
            return []
        with open(self.path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    async def test_a_refusal_is_audited(self):
        self.register("test.run", cap=CAP_MONITOR)
        await self.dispatch({"t": MESSAGE_TYPE, "id": "test.run"}, device=DEV1)
        entries = self._entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["device"], DEV1)
        self.assertEqual(entries[0]["action"], "test.run")
        self.assertEqual(entries[0]["result"], "refused")
        self.assertIn("duration_ms", entries[0])

    async def test_an_unknown_action_is_audited(self):
        await self.dispatch({"t": MESSAGE_TYPE, "id": "test.nothing"}, device=DEV1)
        entries = self._entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["action"], "")
        self.assertEqual(entries[0]["result"], "refused")
        self.assertIn("no such action", entries[0]["reason"])

    async def test_a_phone_cannot_smuggle_text_into_the_audit_log(self):
        """The audit records only action ids the server chose.

        A base64url token looks exactly like a plausible action id, so
        filtering by shape is not enough: an id that is not a registered
        action is never written to disk.
        """
        secret = "SECRET_TOKEN"
        await self.dispatch({"t": MESSAGE_TYPE, "id": secret}, device=DEV1)
        entries = self._entries()
        self.assertEqual(len(entries), 1)
        self.assertNotIn(secret, json.dumps(entries))
        self.assertEqual(entries[0]["action"], "")

    async def test_a_huge_action_id_is_refused_and_not_echoed(self):
        """A multi-megabyte id must not come back in the answer."""
        huge = "a" * 200000
        result = await self.dispatch(
            {"t": MESSAGE_TYPE, "id": huge}, device=DEV1
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["e"], "bad_frame")
        self.assertLess(len(json.dumps(result)), 200)

    async def test_a_successful_action_is_audited(self):
        self.register("test.run", cap=CAP_MONITOR)
        self.service.grant_capability(DEV1, CAP_MONITOR)
        await self.dispatch({"t": MESSAGE_TYPE, "id": "test.run"}, device=DEV1)
        self.assertTrue(await _wait_for(lambda: self.calls))
        entries = self._entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["result"], "ok")

    async def test_the_audit_never_holds_the_token(self):
        self.register("test.run", cap=CAP_MONITOR)
        token = "a-real-device-token-value"
        fingerprint = device_id(token)
        self.service.grant_capability(fingerprint, CAP_MONITOR)
        await self.dispatch(
            {"t": MESSAGE_TYPE, "id": "test.run"}, device=fingerprint
        )
        self.assertTrue(await _wait_for(lambda: self.calls))
        with open(self.path, "r", encoding="utf-8") as fh:
            blob = fh.read()
        self.assertNotIn(token, blob)
        self.assertIn(fingerprint, blob)

    async def test_a_failing_handler_does_not_leak_its_message(self):
        """The audit records the exception's type, never its message.

        A handler's message may quote whatever it was working on -
        notification text, clipboard text - and the audit log must not
        carry content.
        """
        secret = "clipboard contents the owner never wanted logged"

        def boom(_args):
            raise RuntimeError(secret)

        self.register("test.boom", boom, cap=CAP_MONITOR)
        self.service.grant_capability(DEV1, CAP_MONITOR)
        await self.dispatch({"t": MESSAGE_TYPE, "id": "test.boom"}, device=DEV1)
        self.assertTrue(
            await _wait_for(lambda: self.service.stats()["failed"] == 1)
        )
        with open(self.path, "r", encoding="utf-8") as fh:
            blob = fh.read()
        self.assertNotIn(secret, blob)
        entries = [json.loads(line) for line in blob.splitlines() if line.strip()]
        self.assertEqual(entries[-1]["result"], "failed")
        self.assertEqual(entries[-1]["reason"], "RuntimeError")


# ------------------------------------------------------- the real websocket
class ServerAuthorizationTest(unittest.IsolatedAsyncioTestCase):
    """The same rules, through the real websocket and the real server."""

    async def asyncSetUp(self):
        self.started = await local.start_app(server, pin=PIN)
        self.url = f"ws://127.0.0.1:{self.started['port']}/ws"
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20, connect=5)
        )
        self.service = server.FEATURES
        self.calls = []

    async def asyncTearDown(self):
        await self.session.close()
        await self.started["runner"].cleanup()

    async def _connect(self, token=None):
        url = probe._ws_url(self.url, token=token) if token else \
            probe._ws_url(self.url, pin=PIN)
        ws, info = await probe._connect(self.session, url)
        self.addAsyncCleanup(self._close, ws)
        return ws, info

    @staticmethod
    async def _close(ws):
        try:
            await ws.close()
        except Exception:
            pass

    def _register(self, action_id, cap=CAP_MONITOR, schema=None, **kwargs):
        self.service.register(action_id, lambda args: self.calls.append(args),
                              cap=cap, args=schema, **kwargs)
        self.addCleanup(self.service.unregister, action_id)
    async def _await_ack(self, ws, timeout=5.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            msg = await asyncio.wait_for(ws.receive(), timeout)
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            if data.get("t") == ACK_TYPE:
                return data
        self.fail("no acknowledgement arrived")

    async def test_a_freshly_paired_phone_can_do_nothing_but_send_input(self):
        """Default-deny: pairing grants no feature permission."""
        ws, info = await self._connect()
        self._register("test.run")
        await ws.send_str(json.dumps({"t": MESSAGE_TYPE, "id": "test.run"}))
        ack = await self._await_ack(ws)
        self.assertFalse(ack["ok"])
        self.assertEqual(ack["e"], "not_granted")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_a_granted_phone_may_run_the_action(self):
        ws, info = await self._connect()
        fingerprint = server.FEATURES.device_id(info["token"])
        self.service.grant_capability(fingerprint, CAP_MONITOR)
        self.addCleanup(self.service.revoke_capability, fingerprint, CAP_MONITOR)
        self._register("test.run")
        await ws.send_str(json.dumps({"t": MESSAGE_TYPE, "id": "test.run"}))
        ack = await self._await_ack(ws)
        self.assertTrue(ack["ok"], ack)
        self.assertTrue(await _wait_for(lambda: self.calls))

    async def _assert_no_ack(self, ws, timeout=0.6):
        """Fail if an acknowledgement arrives on this socket."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            try:
                msg = await asyncio.wait_for(
                    ws.receive(), max(0.05, deadline - asyncio.get_running_loop().time())
                )
            except asyncio.TimeoutError:
                return
            if msg.type == aiohttp.WSMsgType.TEXT:
                data = json.loads(msg.data)
                if data.get("t") == ACK_TYPE:
                    self.fail(f"the phone was answered: {msg.data}")

    async def test_the_ack_goes_only_to_the_phone_that_asked(self):
        """One phone's refusal never reaches another."""
        ws1, info1 = await self._connect()
        ws2, info2 = await self._connect()
        self._register("test.run")
        await ws2.send_str(json.dumps({"t": MESSAGE_TYPE, "id": "test.run"}))
        ack = await self._await_ack(ws2)
        self.assertEqual(ack["e"], "not_granted")
        # ws1 must not have been answered.
        await self._assert_no_ack(ws1)

    async def test_two_connections_of_one_phone_have_separate_approvals(self):
        """A nonce is bound to the connection, not just to the device."""
        ws1, info = await self._connect()
        token = info["token"]
        ws2, info2 = await self._connect(token=token)
        fingerprint = server.FEATURES.device_id(token)
        self.service.grant_capability(fingerprint, CAP_PC)
        self.addCleanup(self.service.revoke_capability, fingerprint, CAP_PC)
        self._register("test.power", cap=CAP_PC, requires_approval=True)

        await ws1.send_str(json.dumps({"t": MESSAGE_TYPE, "id": "test.power"}))
        ack = await self._await_ack(ws1)
        self.assertEqual(ack["e"], "approval_required")
        nonce = ack["n"]

        # The same nonce on the *other* connection of the same phone is
        # refused: the approval is bound to one connection.
        await ws2.send_str(
            json.dumps({"t": MESSAGE_TYPE, "id": "test.power", "nonce": nonce})
        )
        ack2 = await self._await_ack(ws2)
        self.assertFalse(ack2["ok"])
        self.assertEqual(ack2["e"], "bad_nonce")
        await asyncio.sleep(0.05)
        self.assertEqual(self.calls, [])

    async def test_a_reconnecting_phone_keeps_its_grants(self):
        """The same token means the same phone, so the grant still holds."""
        ws, info = await self._connect()
        token = info["token"]
        fingerprint = server.FEATURES.device_id(token)
        self.service.grant_capability(fingerprint, CAP_MONITOR)
        self.addCleanup(self.service.revoke_capability, fingerprint, CAP_MONITOR)
        self._register("test.run")

        # Reconnect with the token, the way a phone's home screen does.
        ws2, info2 = await self._connect(token=token)
        # A returning phone is not re-issued a token.
        self.assertIsNone(info2["token"])
        await ws2.send_str(json.dumps({"t": MESSAGE_TYPE, "id": "test.run"}))
        ack = await self._await_ack(ws2)
        self.assertTrue(ack["ok"], ack)
        self.assertTrue(await _wait_for(lambda: self.calls))

    async def test_the_input_path_is_untouched_by_the_grants(self):
        """A phone with no grants still sends input exactly as before."""
        ws, _ = await self._connect()
        await asyncio.sleep(0.05)
        before = STUB.calls["move_mouse_raw"]
        await ws.send_str('{"t":"m","dx":9,"dy":-4}')
        self.assertTrue(
            await _wait_for(lambda: STUB.calls["move_mouse_raw"] > before)
        )

    async def test_the_owner_can_revoke_a_grant_at_runtime(self):
        ws, info = await self._connect()
        fingerprint = server.FEATURES.device_id(info["token"])
        self.service.grant_capability(fingerprint, CAP_MONITOR)
        self.addCleanup(self.service.revoke_capability, fingerprint, CAP_MONITOR)
        self._register("test.run")

        await ws.send_str(json.dumps({"t": MESSAGE_TYPE, "id": "test.run"}))
        self.assertTrue((await self._await_ack(ws))["ok"])
        self.assertTrue(await _wait_for(lambda: self.calls))

        self.service.revoke_capability(fingerprint, CAP_MONITOR)
        await ws.send_str(json.dumps({"t": MESSAGE_TYPE, "id": "test.run"}))
        ack = await self._await_ack(ws)
        self.assertFalse(ack["ok"])
        self.assertEqual(ack["e"], "not_granted")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.calls), 1)


class ServerStorageTest(unittest.IsolatedAsyncioTestCase):
    """The real server writes the two files the feature plane owns."""

    async def asyncSetUp(self):
        self.started = await local.start_app(server, pin=PIN)
        self.url = f"ws://127.0.0.1:{self.started['port']}/ws"
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20, connect=5)
        )
        # The harness points the per-user data directory at a throwaway
        # folder, so this test never touches the owner's real files.
        self.folder = server.user_data_dir()
        self.service = server.FEATURES

    async def asyncTearDown(self):
        await self.session.close()
        await self.started["runner"].cleanup()

    async def test_the_capability_store_lands_in_the_data_directory(self):
        caps_path = os.path.join(self.folder, "capabilities.json")
        server.grant_feature_capability(DEV1, CAP_MONITOR)
        self.addCleanup(
            server.revoke_feature_capability, DEV1, CAP_MONITOR
        )
        self.assertTrue(os.path.exists(caps_path), caps_path)
        with open(caps_path, "r", encoding="utf-8") as fh:
            blob = fh.read()
        self.assertIn(DEV1, blob)
        self.assertIn(CAP_MONITOR, blob)

    async def test_the_audit_log_lands_in_the_data_directory(self):
        audit_path = os.path.join(self.folder, "audit.log")
        ws, info = await probe._connect(
            self.session, probe._ws_url(self.url, pin=PIN)
        )
        try:
            await ws.send_str(json.dumps({"t": MESSAGE_TYPE, "id": "test.nothing"}))
            deadline = asyncio.get_running_loop().time() + 5
            while asyncio.get_running_loop().time() < deadline:
                if os.path.exists(audit_path) and os.path.getsize(audit_path):
                    break
                await asyncio.sleep(0.05)
        finally:
            await ws.close()
        self.assertTrue(os.path.exists(audit_path), audit_path)
        with open(audit_path, "r", encoding="utf-8") as fh:
            entries = [json.loads(line) for line in fh if line.strip()]
        self.assertTrue(entries)
        entry = entries[-1]
        # An unregistered action id is never written to disk.
        self.assertEqual(entry["action"], "")
        self.assertEqual(entry["result"], "refused")
        self.assertIn("device", entry)
        self.assertIn("duration_ms", entry)


class ServerAccessLogTest(unittest.IsolatedAsyncioTestCase):
    """The device token must not reach a log file.

    The legacy transport puts the token in the websocket URL, and
    aiohttp's access log writes the whole request line. The access log
    is therefore switched off.
    """

    async def test_the_access_log_never_sees_the_token(self):
        import io
        import logging

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        access = logging.getLogger("aiohttp.access")
        access.setLevel(logging.INFO)
        access.addHandler(handler)
        self.addCleanup(access.removeHandler, handler)
        self.addCleanup(access.setLevel, logging.NOTSET)

        started = await local.start_app(server, pin=PIN)
        self.addAsyncCleanup(started["runner"].cleanup)
        url = f"ws://127.0.0.1:{started['port']}/ws"
        async with aiohttp.ClientSession() as session:
            ws, info = await probe._connect(session, probe._ws_url(url, pin=PIN))
            token = info["token"]
            await ws.close()
            ws2, info2 = await probe._connect(
                session, probe._ws_url(url, token=token)
            )
            await ws2.close()

        blob = stream.getvalue()
        self.assertNotIn(token, blob, "the device token reached the access log")


class PinRepairTokenReuseTest(unittest.IsolatedAsyncioTestCase):
    """Re-entering the PIN on the same phone keeps its device identity."""

    PIN = "246810"

    async def asyncSetUp(self):
        self.started = await local.start_app(server, pin=self.PIN)
        self.url = f"ws://127.0.0.1:{self.started['port']}/ws"
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20, connect=5)
        )
        self.addAsyncCleanup(self.session.close)
        self.addAsyncCleanup(self.started["runner"].cleanup)

    async def _auth(self, payload):
        ws = await self.session.ws_connect(self.url, heartbeat=None)
        await ws.send_str(json.dumps(payload))
        auth = None
        deadline = asyncio.get_running_loop().time() + 5
        while asyncio.get_running_loop().time() < deadline:
            msg = await asyncio.wait_for(ws.receive(), 5)
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise AssertionError(msg.type)
            data = json.loads(msg.data)
            if data.get("t") == "auth":
                auth = data
            elif data.get("t") == "hello":
                break
        self.assertIsNotNone(auth)
        return ws, auth

    async def test_pin_repair_reuses_a_trusted_token(self):
        ws1, auth1 = await self._auth({"t": "auth", "pin": self.PIN})
        token = auth1.get("tok")
        self.assertTrue(token)
        await ws1.close()
        await asyncio.sleep(0.05)

        ws2, auth2 = await self._auth(
            {"t": "auth", "pin": self.PIN, "token": token}
        )
        self.assertTrue(auth2["ok"])
        self.assertEqual(auth2.get("tok"), token)
        self.assertEqual(
            server.FEATURES.device_id(token),
            server.FEATURES.device_id(auth2.get("tok")),
        )
        await ws2.close()
        await asyncio.sleep(0.05)

        # A later reconnect with that token is still accepted.
        ws3, info3 = await probe._connect(
            self.session, probe._ws_url(self.url, token=token)
        )
        self.assertIsNone(info3["token"])
        await ws3.close()

    async def test_pin_repair_with_unknown_token_issues_a_fresh_one(self):
        ws, auth = await self._auth({
            "t": "auth", "pin": self.PIN, "token": "not-a-real-token",
        })
        self.assertTrue(auth["ok"])
        self.assertTrue(auth.get("tok"))
        self.assertNotEqual(auth.get("tok"), "not-a-real-token")
        await ws.close()


class ServerOwnerApiTest(unittest.TestCase):
    """The PC-side helpers the desktop window uses."""

    def test_paired_device_ids_are_fingerprints(self):
        """The helper returns fingerprints, never tokens."""
        folder = tempfile.mkdtemp(prefix="zynk-owner-")
        self.addCleanup(shutil.rmtree, folder, True)
        original = server.user_data_dir
        server.user_data_dir = lambda: folder
        self.addCleanup(setattr, server, "user_data_dir", original)

        token = server.issue_device_token()
        ids = server.paired_device_ids()
        self.assertIn(device_id(token), ids)
        for entry in ids:
            self.assertNotIn(token, entry)
            self.assertEqual(len(entry), 16)

    def test_the_capability_list_is_the_grantable_set(self):
        caps = server.feature_capabilities()
        self.assertTrue(caps)
        for cap, label in caps:
            self.assertIsInstance(cap, str)
            self.assertIsInstance(label, str)

    def test_granting_and_revoking_through_the_owner_api(self):
        folder = tempfile.mkdtemp(prefix="zynk-owner-")
        self.addCleanup(shutil.rmtree, folder, True)
        original = server.user_data_dir
        server.user_data_dir = lambda: folder
        self.addCleanup(setattr, server, "user_data_dir", original)

        dev = DEV1
        self.assertTrue(server.grant_feature_capability(dev, CAP_MONITOR))
        self.assertIn(CAP_MONITOR, server.feature_grants(dev))
        self.assertTrue(server.revoke_feature_capability(dev, CAP_MONITOR))
        self.assertNotIn(CAP_MONITOR, server.feature_grants(dev))
        self.assertFalse(server.revoke_feature_capability(dev, CAP_MONITOR))

    def test_an_unknown_capability_cannot_be_granted(self):
        self.assertFalse(server.grant_feature_capability(DEV1,
                                                          "not_a_capability"))

    def test_a_raw_token_cannot_be_granted(self):
        """The owner API only accepts fingerprints.

        A caller that passes the raw device token by mistake is refused
        rather than persisting a bearer credential to disk.
        """
        token = "a-real-device-token-value"
        self.assertFalse(server.grant_feature_capability(token, CAP_MONITOR))
        self.assertEqual(server.feature_grants(token), [])


if __name__ == "__main__":
    unittest.main()
