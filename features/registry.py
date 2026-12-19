"""The action registry: what a phone may ask for, and with which arguments.

Two rules define this module, and both of them are security rules rather
than convenience features:

  * **No shell, ever.** A registry entry maps a *static* action id to a
    Python callable. The phone never names a program, a path, a command
    line or a script, so there is no string that could ever reach
    `subprocess`, `shell=True`, `eval`, `exec` or `os.system`. A phone
    that asks for `power.shutdown` runs *our* shutdown code, or nothing.
  * **Typed, bounded arguments.** Every argument is checked against a
    declared `(type, min, max)` tuple *before* the handler runs. No
    free-form dicts, no unbounded strings, no paths chosen by the phone,
    and no silent coercion: a string "5" is not the integer 5.

The schema forms are deliberately small:

    args = {
        "delay_s": (int, 0, 60),      # required, integer in [0, 60]
        "pct":     (int, 0, 100),     # required, integer in [0, 100]
        "name":    (str, 1, 32),      # required, string of 1..32 chars
        "level":   (float, 0.0, 1.0), # required, number in [0.0, 1.0]
        "notify":  bool,              # required, boolean
        "note":    (str, 0, 64, True) # optional (4th element True)
    }

`min`/`max` are value bounds for numbers and *length* bounds for strings.
They are mandatory for `int`, `float` and `str`: an unbounded schema is
rejected at registration time, because an unbounded argument is exactly
the hole this module exists to close. A bare `bool` is allowed, since a
boolean has no meaningful range.

Validation never raises and never coerces. It returns the checked values,
or a short refusal code plus a detail string that is safe to put in the
audit log.
"""

from __future__ import annotations

import math
import re
import threading

from .capabilities import CAPABILITIES

# The refusal codes a malformed frame can produce. They are short on
# purpose: the phone sees the code, the audit log sees the detail.
ERR_BAD_ARGS = "bad_args"
ERR_UNKNOWN_ARG = "unknown_arg"
ERR_MISSING_ARG = "missing_arg"
ERR_BAD_ARG = "bad_arg"

# Action ids are static keys. Keep them boring: lowercase letters, digits,
# dots, underscores and dashes, no spaces, no paths, no shell metacharacters.
# The same pattern is applied to the action id a *phone* sends, so a phone
# cannot make the server write an arbitrary string (a token, say) into the
# audit log by putting it in the id field.
_ACTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Argument names are bounded and filtered the same way, because they end
# up in the audit log's reason field.
_ARG_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

# The types an argument may declare.
_TYPES = (bool, int, float, str)

# The default ceiling for one action, in seconds. A handler that overruns
# it is reported as slow; the request is abandoned even though Python
# cannot preempt the thread it is running on.
DEFAULT_TIMEOUT = 2.0

# The longest string an action may declare. A bounded string is the point
# of the schema, but "bounded" still has to mean something: a megabyte of
# text is bounded and still absurd.
MAX_STRING_LENGTH = 4096


def valid_action_id(value):
    """True when `value` may be used as an action id."""
    return isinstance(value, str) and bool(_ACTION_ID_RE.fullmatch(value))


def safe_name(value):
    """A name that is safe to write to the audit log.

    Argument names come from the phone. If a name does not look like a
    name it is replaced, so a phone cannot smuggle a token into the
    audit log through an argument name.
    """
    text = str(value)
    return text if _ARG_NAME_RE.fullmatch(text) else "<invalid>"


class Action:
    """One registered action: an id, a capability, a schema and a handler.

    `requires_approval` marks an action that needs a per-request
    confirmation on top of the owner's capability grant.

    The owner's grant of the capability is the standing approval. For
    such an action each individual invocation has to be confirmed as
    well, and the confirmation is a short-lived, single-use nonce: the
    phone's first request is answered with a nonce, and its second
    request has to carry that nonce back. The nonce is bound to the
    action, the device and the connection.

    So the phone is confirming *its own* request - the nonce is what
    stops a single tap (or a replayed frame) from firing the action
    twice. It is not a second opinion from the owner: the owner has
    already spoken by granting the capability, and a phone without that
    grant never reaches this point at all.
    """

    __slots__ = (
        "id",
        "handler",
        "cap",
        "args",
        "requires_approval",
        "note",
        "timeout",
    )

    def __init__(
        self,
        action_id,
        handler,
        cap,
        args=None,
        requires_approval=False,
        note="",
        timeout=DEFAULT_TIMEOUT,
    ):
        self.id = action_id
        self.handler = handler
        self.cap = cap
        self.args = dict(args or {})
        self.requires_approval = bool(requires_approval)
        self.note = note
        self.timeout = float(timeout)
    def __repr__(self):
        return f"<Action {self.id!r} cap={self.cap!r}>"


def _schema_entry(name, spec):
    """Normalise one schema entry into `(type, lo, hi, optional)`.

    Raises ValueError for a malformed schema: a schema that cannot be
    understood at registration time must never become a hole that is only
    noticed when a phone sends something odd.
    """
    optional = False
    if isinstance(spec, tuple):
        if len(spec) == 3:
            typ, lo, hi = spec
        elif len(spec) == 4:
            typ, lo, hi, optional = spec
            if not isinstance(optional, bool):
                raise ValueError(
                    f"argument {name!r}: the fourth schema element must be a bool"
                )
        else:
            raise ValueError(
                f"argument {name!r}: schema must be (type, min, max) or "
                f"(type, min, max, optional)"
            )
    elif isinstance(spec, type) and spec in _TYPES:
        typ, lo, hi = spec, None, None
    else:
        raise ValueError(f"argument {name!r}: unsupported schema {spec!r}")

    if typ not in _TYPES:
        raise ValueError(
            f"argument {name!r}: type must be one of bool, int, float, str"
        )
    if typ is bool:
        # A boolean has no range; bounds are meaningless, so they are
        # dropped rather than silently accepted and ignored.
        lo = hi = None
        return typ, lo, hi, optional
    if lo is None or hi is None:
        raise ValueError(
            f"argument {name!r}: {typ.__name__} arguments must declare bounds "
            f"(type, min, max)"
        )
    if typ is str:
        if not isinstance(lo, int) or not isinstance(hi, int):
            raise ValueError(
                f"argument {name!r}: string bounds are lengths and must be integers"
            )
        if lo < 0 or hi < lo:
            raise ValueError(f"argument {name!r}: invalid length bounds")
        if hi > MAX_STRING_LENGTH:
            raise ValueError(
                f"argument {name!r}: a string argument may be at most "
                f"{MAX_STRING_LENGTH} characters"
            )
    else:
        if isinstance(lo, bool) or isinstance(hi, bool):
            raise ValueError(f"argument {name!r}: bounds must be numbers")
        if not isinstance(lo, (int, float)) or not isinstance(hi, (int, float)):
            raise ValueError(f"argument {name!r}: bounds must be numbers")
        if hi < lo:
            raise ValueError(f"argument {name!r}: min must not exceed max")
        if typ is float:
            # A non-finite bound makes every range comparison meaningless:
            # NaN compares False to everything, and infinity is no bound
            # at all. Only floats are checked: an integer bound is always
            # finite, and `math.isfinite` overflows on a huge integer.
            for bound in (lo, hi):
                if isinstance(bound, float) and not math.isfinite(bound):
                    raise ValueError(
                        f"argument {name!r}: bounds must be finite numbers"
                    )
    return typ, lo, hi, optional


def _type_ok(value, typ):
    """True when `value` is exactly the declared type.

    `bool` is a subclass of `int` in Python, but JSON `true` is not a
    number, so a boolean never satisfies an `int` or `float` schema. An
    integer does satisfy a `float` schema (a lossless widening), but a
    float never satisfies an `int` schema: 3.5 is not an integer and 3.0
    is not one either, because silently truncating a number the phone
    sent is exactly the kind of surprise this module refuses.
    """
    if typ is bool:
        return type(value) is bool
    if typ is int:
        return type(value) is int
    if typ is float:
        return type(value) is float or type(value) is int
    if typ is str:
        return type(value) is str
    return False


def validate_args(schema, args):
    """Check `args` against `schema`.

    Returns `(values, error, detail)`:

      * `values` - the checked arguments (empty when `error` is set),
      * `error`  - None on success, else a short refusal code,
      * `detail` - a human-readable reason for the audit log.

    The schema may be raw (`(type, min, max)`) or already normalised; both
    are accepted, so a caller does not have to know which one the registry
    keeps. Nothing is coerced and nothing raises.
    """
    if not isinstance(args, dict):
        return {}, ERR_BAD_ARGS, "args must be an object"

    # Normalise the schema first. A registered action's schema is already
    # normalised, so this is a no-op for it; a raw schema handed in
    # directly is normalised here.
    normalised = {}
    for name, spec in schema.items():
        try:
            normalised[name] = _schema_entry(name, spec)
        except ValueError as exc:
            return {}, ERR_BAD_ARGS, str(exc)

    # An unknown argument is refused: it would otherwise be a free-form
    # dictionary passed straight to a handler. The name is NOT repeated
    # in the detail: it came from the phone, and it may be anything -
    # including a credential. The action id already says which action was
    # asked for, and the developer knows the schema.
    for name in args:
        if name not in normalised:
            return {}, ERR_UNKNOWN_ARG, "unknown argument"

    values = {}
    for name, spec in normalised.items():
        typ, lo, hi, optional = spec
        if name not in args:
            if optional:
                continue
            return {}, ERR_MISSING_ARG, f"missing argument {safe_name(name)}"
        value = args[name]
        if not _type_ok(value, typ):
            return (
                {},
                ERR_BAD_ARG,
                f"argument {safe_name(name)} must be {typ.__name__}",
            )
        if typ is str:
            if len(value) < lo or len(value) > hi:
                return (
                    {},
                    ERR_BAD_ARG,
                    f"argument {safe_name(name)} length {len(value)} "
                    f"outside {lo}..{hi}",
                )
        elif typ is not bool:
            if typ is float and isinstance(value, float) and not math.isfinite(value):
                # NaN compares False to every bound, so without this a
                # NaN would sail through any range check. Python's JSON
                # decoder accepts it, which makes this reachable. Only
                # floats are tested: an integer is always finite, and
                # `math.isfinite` overflows on a huge integer.
                return (
                    {},
                    ERR_BAD_ARG,
                    f"argument {safe_name(name)} must be a finite number",
                )
            if value < lo or value > hi:
                # The rejected *value* is deliberately not repeated here:
                # the detail goes to the audit log, and an argument a
                # phone sent may be sensitive whatever it was.
                return (
                    {},
                    ERR_BAD_ARG,
                    f"argument {safe_name(name)} outside {lo}..{hi}",
                )
        values[name] = value
    return values, None, None


class Registry:
    """The static map from action id to action.

    The map is static on purpose: an action exists because the product
    ships it, not because a phone asked for it. There is no path by which
    a frame can add an entry.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._actions = {}

    # -- writing ---------------------------------------------------------
    def register(
        self,
        action_id,
        handler,
        *,
        cap,
        args=None,
        requires_approval=False,
        note="",
        timeout=DEFAULT_TIMEOUT,
    ):
        """Register one action. Returns False when the id is already taken.

        Raises ValueError for a malformed action: an unknown capability, a
        bad id, an unusable handler or a malformed schema. When `cap` is
        `None` the action is always allowed; otherwise the capability must
        be one of `CAPABILITIES`.
        """
        if not valid_action_id(action_id):
            raise ValueError(f"invalid action id: {action_id!r}")
        if not callable(handler):
            raise TypeError("action handler must be callable")
        if cap is not None and (not isinstance(cap, str) or cap not in CAPABILITIES):
            raise ValueError(f"unknown capability: {cap!r}")
        if not isinstance(requires_approval, bool):
            raise TypeError("requires_approval must be a bool")
        try:
            timeout = float(timeout)
        except (TypeError, ValueError):
            raise ValueError("timeout must be a number") from None
        if not (0 < timeout <= 60):
            raise ValueError("timeout must be between 0 and 60 seconds")

        raw = dict(args or {})
        schema = {}
        for name, spec in raw.items():
            if not isinstance(name, str) or not name:
                raise ValueError(f"invalid argument name: {name!r}")
            if not _ARG_NAME_RE.fullmatch(name):
                # The name ends up in the audit log's reason field, so it
                # has to look like a name and not like arbitrary text.
                raise ValueError(f"invalid argument name: {name!r}")
            schema[name] = _schema_entry(name, spec)

        with self._lock:
            if action_id in self._actions:
                return False
            self._actions[action_id] = Action(
                action_id,
                handler,
                cap,
                schema,
                requires_approval,
                note,
                timeout,
            )
            return True

    def unregister(self, action_id):
        """Remove one action. Returns True when it was there."""
        with self._lock:
            return self._actions.pop(action_id, None) is not None

    # -- reading ---------------------------------------------------------
    def get(self, action_id):
        """One action, or None."""
        with self._lock:
            return self._actions.get(action_id)

    def ids(self):
        """Every registered action id, sorted."""
        with self._lock:
            return sorted(self._actions)

    def actions(self):
        """Every registered action, sorted by id."""
        with self._lock:
            return [self._actions[key] for key in sorted(self._actions)]

    def __len__(self):
        with self._lock:
            return len(self._actions)
