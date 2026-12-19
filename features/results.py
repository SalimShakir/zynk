"""Validated result payloads for feature actions.

A handler may return a small JSON object to the phone. That object is the
action's *result* - the window list, the volume level, the list of audio
sessions - and it travels back over the same feature bus the acknowledgement
already uses. No new connection, no new port, no polling.

The rules this module enforces are the same rules the request side enforces,
seen from the other end:

  * **Small.** A result is capped by its serialised size, not by the number of
    items in it, because size is what actually reaches the phone.
  * **Shallow.** A result may nest a few levels, no more. A deeply nested
    structure is a sign that the handler is building a tree it should have
    flattened.
  * **Plain.** Only JSON types are allowed. No objects, no bytes, no sets -
    a handler that returns one of those has a bug, and the bug must not
    reach the wire.
  * **Finite.** NaN and Infinity are rejected even though Python's JSON
    encoder would happily emit them: they are not valid JSON, and one of
    them would make the phone's `JSON.parse` reject the whole frame.

The payload is built by the server, not by the phone, so this is a hygiene
layer rather than a security boundary: it keeps a careless handler from
flooding a phone's queue or emitting a frame the phone cannot parse. The
security boundary is still the capability check, the schema check and the
approval nonce, all of which happen before the handler ever runs.

The validator never raises and never coerces. It returns the payload, or a
short refusal code plus a detail string that is safe to put in the audit log
(every detail here is a fixed, server-written phrase - never anything the
handler put in the payload).
"""

from __future__ import annotations

import json
import math

# The largest result, in UTF-8 bytes, that may be sent to a phone. This is
# the real limit: the per-connection outbound queue is bounded in frames,
# but a single frame can be as large as the payload allows.
MAX_RESULT_BYTES = 4096

# How deep a result may nest. A dict is depth 1.
MAX_RESULT_DEPTH = 6

# How many nodes (object entries plus array items) a result may contain.
MAX_RESULT_NODES = 512

# How many entries one object may have.
MAX_RESULT_KEYS = 64

# The longest key in an object.
MAX_RESULT_KEY_CHARS = 64

# The longest string value.
MAX_RESULT_STRING_CHARS = 1024

# The refusal code for a result that cannot be sent.
ERR_BAD_RESULT = "bad_result"


def _walk(value, depth, counter):
    """Check one value. Returns `(ok, detail)`.

    `counter` is a one-element list used as a mutable node counter, so the
    walk stays allocation-free apart from the tuple it returns.
    """
    if depth > MAX_RESULT_DEPTH:
        return False, "result nested too deeply"
    counter[0] += 1
    if counter[0] > MAX_RESULT_NODES:
        return False, "result has too many entries"

    # bool before int: bool is a subclass of int, and both are valid JSON
    # scalars, so the order only matters for clarity.
    if value is None or isinstance(value, bool):
        return True, ""
    if isinstance(value, int):
        # Any magnitude is fine here - the byte cap is what bounds it.
        return True, ""
    if isinstance(value, float):
        if not math.isfinite(value):
            # json.dumps would write a bare NaN, which is not valid JSON.
            return False, "result contains a non-finite number"
        return True, ""
    if isinstance(value, str):
        if len(value) > MAX_RESULT_STRING_CHARS:
            return False, "result contains an over-long string"
        return True, ""
    if isinstance(value, list):
        for item in value:
            ok, detail = _walk(item, depth + 1, counter)
            if not ok:
                return False, detail
        return True, ""
    if isinstance(value, dict):
        if len(value) > MAX_RESULT_KEYS:
            return False, "result object has too many keys"
        for key, item in value.items():
            if not isinstance(key, str):
                # json.dumps would silently coerce a non-string key into
                # one; refuse instead of changing what the handler meant.
                return False, "result object key is not a string"
            if not key or len(key) > MAX_RESULT_KEY_CHARS:
                return False, "result object key is out of range"
            ok, detail = _walk(item, depth + 1, counter)
            if not ok:
                return False, detail
        return True, ""
    return False, "result contains an unsupported value"


def validate_result(value, max_bytes=MAX_RESULT_BYTES):
    """Check a handler's return value.

    Returns `(payload, error, detail)`:

      * `payload` - the value to send, or None when `error` is set;
      * `error`  - None on success, else `ERR_BAD_RESULT`;
      * `detail` - a short, server-written reason for the audit log.

    Nothing raises and nothing is coerced. A result must be a JSON object:
    the phone reads named fields out of it, and an object is the only shape
    that stays readable as the action grows.
    """
    if not isinstance(value, dict):
        return None, ERR_BAD_RESULT, "result must be an object"

    ok, detail = _walk(value, 1, [0])
    if not ok:
        return None, ERR_BAD_RESULT, detail

    try:
        encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
        # Measure the bytes that actually go on the wire, not the
        # characters: a non-ASCII title is more than one byte each.
        size = len(encoded.encode("utf-8"))
    except Exception:
        # A circular reference, a lone surrogate, a value the encoder
        # cannot handle. All of them mean "do not send this".
        return None, ERR_BAD_RESULT, "result could not be encoded"

    if size > max_bytes:
        return None, ERR_BAD_RESULT, "result is too large"
    return value, None, None
