"""Protected components of the real-time input engine.

This file is the machine-readable version of section 3.10 of
docs/M0_FEASIBILITY_AUDIT.md. It exists because the cheapest way to destroy
this product is an innocent-looking `await something_blocking()` added to
`ws_handler`, and no unit test would notice until a phone felt it.

How the check works (see guard.py):

  * Every call inside a protected function must be registered. A bare-name
    callee must appear in that function's `bare` set, a dotted callee in its
    `dotted` set, a chained callee in its `chained` set. Adding
    `do_new_thing()` to the handler therefore fails CI until someone
    deliberately registers it here, next to a note about whether it is safe on
    the loop. Adding `FEATURES.dispatch(data)` fails the same way.
  * Every attribute expression that is *read* rather than called must appear
    in that function's `attributes` set. Dunder attributes are rejected
    outright, everywhere.
  * Any callee in FORBIDDEN_EXACT or under a FORBIDDEN_PREFIX is rejected
    outright, bare or dotted.
  * Every `run_in_executor` call must pass `None` (the default pool) or an
    explicit executor; the argument is checked structurally.
  * The signatures of the frozen helpers and the module constants that the
    protocol depends on are asserted.

What this check CANNOT do, and does not claim to do:

  * It cannot see inside an allowed helper. `press_key` really does call
    SendInput synchronously; that is the design, not an oversight.
  * It cannot resolve a call whose target is computed at runtime: getattr, a
    dict of callables, an object with __getattr__, or a function passed
    around by reference. Such a call is reported as unresolvable instead of
    being silently accepted, but a determined author can still hide a call
    behind one.
  * It is a tripwire for honest mistakes, not a sandbox. A determined change
    can always bypass it, which is why the runtime gates exist too.
"""

# The single function every input frame passes through.
HOT_PATH = "ws_handler"

# Functions the hot path calls by bare name today. Each entry is a decision.
# Entries marked "known blocking" are pre-existing findings from the M0 audit
# and are listed so the check cannot hide them; removing them is M2.5 work
# (finding S8), not M1 work, because M1 must not change product behaviour.
ALLOWED_BARE_CALLS = frozenset({
    # -- the injection layer itself (synchronous by design) -----------------
    "press_key",
    "mouse_button",
    "mouse_wheel",
    "move_mouse_raw",
    "move_mouse_abs",
    "set_pad_button",
    "execute_macro",          # wrapped in asyncio.create_task, never awaited inline
    # -- cheap protocol / pure helpers --------------------------------------
    "_stick",
    "_clamp_pct",
    "_send_auth",
    "_acquire_slot",
    "_release_slot",
    "_notify_status",
    "refresh_screen_size",
    "release_everything",
    "cancel_macro",
    "_watchdog_wd",           # coroutine object handed to create_task
    "_media_pump",            # coroutine object handed to create_task
    "print",
    # -- builtins ------------------------------------------------------------
    "bool",
    "float",
    "int",
    "isinstance",
    "len",
    "list",
    "max",
    "min",
    "reversed",
    "round",
    "set",
    "str",
    # -- known blocking, pre-existing, tracked ------------------------------
    # S8 (M0 audit 7.2): a trust check that reads and rewrites a JSON file on
    # the loop. It runs once per connection during auth, not per input frame.
    "check_device_token",
    "issue_device_token",
    # -- M2.5A pairing security (auth time only, all in memory) -------------
    # S1/S2/S3 fixes. None of these touch the disk, a socket or a subprocess:
    # an Origin/Host string compare, an address string read, a lock-protected
    # dict/deque, a constant-time PIN compare, and one coroutine that sends the
    # existing 4003 auth rejection. Each runs once per connection, before the
    # message loop starts.
    "origin_allowed",
    "_client_ip",
    "pin_is_valid",
    "pin_attempt_blocked",
    "pin_attempt_failed",
    "pin_attempt_ok",
    "_reject_pin",
    # -- the feature plane (M2) ---------------------------------------------
    # The per-connection feature pump, a clone of the media pump: it waits
    # on a bounded queue and writes to the websocket, so feature frames
    # never interleave with the traffic the input loop writes itself.
    "_feature_pump",
})

# --- M3 Phase 0 (audit R1): the dotted-call and attribute-read allowlists ----
#
# ALLOWED_BARE_CALLS only ever governed *bare* names. A dotted callee such as
# `FEATURES.dispatch(data)` was checked solely against the forbidden lists, so
# it slipped through the tripwire unnoticed. Every dotted call and every
# attribute read inside ws_handler is therefore registered explicitly below.
# The lists are derived from the real repository, not from a guess.

# Dotted calls permitted inside ws_handler today. Each entry is a decision:
# adding a new dotted call to the hot path must fail CI until it is listed
# here with a note about whether it is safe on the loop.
ALLOWED_DOTTED_CALLS = frozenset({
    # -- the websocket itself -------------------------------------------------
    "ws.prepare",
    "ws.receive",
    "ws.send_str",
    "ws.close",
    "web.WebSocketResponse",
    "web.Response",
    # -- protocol decoding ----------------------------------------------------
    "json.loads",
    "json.dumps",
    "data.get",
    "request.rel_url.query.get",
    "request.transport.get_extra_info",
    # -- asyncio plumbing (all non-blocking) ----------------------------------
    "asyncio.Queue",
    "asyncio.create_task",
    "asyncio.get_running_loop",
    "asyncio.sleep",           # yields the loop; time.sleep is not allowed
    "media_q.get",
    "media_pump.cancel",
    "task.cancel",
    "task.done",
    "wd_task.cancel",
    "wd_task.done",
    # -- held-input bookkeeping (plain set operations) ------------------------
    "held_keys.add",
    "held_keys.clear",
    "held_keys.discard",
    "held_mouse.add",
    "held_mouse.clear",
    "held_mouse.discard",
    # -- gamepad surface ------------------------------------------------------
    "pad.left_joystick",
    "pad.left_trigger",
    "pad.right_joystick",
    "pad.right_trigger",
    "pad.update",
    # -- pen / stylus ----------------------------------------------------------
    "pen_injector.send",
    "pen_injector.release",
    # -- media (Now Playing) subscriber ---------------------------------------
    "MEDIA.attach",
    "MEDIA.detach",
    "MEDIA.request_refresh",
    "MEDIA.seek",              # only stores a position + wakes the SMTC thread
    # -- slot / socket / timer plumbing ---------------------------------------
    "slot.reset",
    "sock.setsockopt",
    "time.monotonic",
    "time.perf_counter",
    # -- perf harness sample list ---------------------------------------------
    "PERF_SAMPLES.append",
    # -- the feature plane (M2/M2.5) ----------------------------------------
    # FEATURES.dispatch is the ONLY way a feature frame reaches the feature
    # plane, and it runs on the input loop: it looks the action up in a dict,
    # checks the owner's capability grant, validates the arguments against
    # the registered schema, checks the approval nonce and only then hands
    # the action to the feature executor. It never blocks, never raises,
    # and runs no handler here. Registering it is deliberate - if the hook
    # is ever removed or moved, the guard says so.
    "FEATURES.dispatch",
    "FEATURES.attach",     # subscribe this connection's outbound queue
    "FEATURES.detach",     # unsubscribe it again on disconnect
    "FEATURES.device_id",  # fingerprint of the device token, for the grants
    "feat_q.get",          # the feature pump's bounded outbound queue
    "feat_pump.cancel",    # the feature pump's task, cancelled on disconnect
})

# Attribute expressions read (not called) inside ws_handler today. A read of
# an unregistered attribute is a violation: it is how a new subsystem reaches
# into the hot path without appearing in any call list.
ALLOWED_ATTRIBUTE_READS = frozenset({
    "asyncio.CancelledError",  # caught by the cleanup handlers
    # The two `held_*` method objects are *selected* by a conditional
    # expression and then called: `(held_mouse.add if down else
    # held_mouse.discard)(b)`. Selecting them is an attribute read.
    "held_mouse.add",
    "held_mouse.discard",
    "held_keys.add",
    "held_keys.discard",
    "msg.type",                # websocket frame type
    "msg.data",                # websocket frame payload
    "request.rel_url",         # query string, read for the PIN token
    "request.rel_url.query",
    "request.transport",
    "slot.index",
    "slot.pad",
    "slot.device_id",
    "pen_injector.available",
    "socket.IPPROTO_TCP",      # constants only; socket.* calls stay forbidden
    "socket.TCP_NODELAY",
    "web.WSMsgType",
    "web.WSMsgType.TEXT",
})

# Chained calls: the callee is an attribute on the result of another call, so
# it has no plain dotted name. The receiver is spelled out, with "()" marking
# the call, e.g. "asyncio.get_running_loop().run_in_executor".
ALLOWED_CHAINED_CALLS = frozenset({
    "asyncio.get_running_loop().run_in_executor",
})

# --- execute_macro: the second real-time input function ---------------------
#
# M1 deliberately skipped execute_macro. It is a real-time input function all
# the same - it presses keys and buttons on the loop - so M3 Phase 0 brings it
# under the same discipline. It legitimately awaits and sleeps; `asyncio.sleep`
# is allowed here exactly as it is in ws_handler.
MACRO_PATH = "execute_macro"

MACRO_ALLOWED_BARE_CALLS = frozenset({
    # -- the injection layer itself -------------------------------------------
    "press_key",
    "mouse_button",
    "mouse_wheel",
    "set_pad_button",
    # Known blocking, pre-existing: the macro's "txt" step types straight into
    # the focused window on the loop (server.py, execute_macro). The ws_handler
    # "txt" frame offloads the same call to the executor; this one never has.
    # Listed so the check cannot hide it, not because it is good.
    "type_text",
    # -- local cleanup helper, defined in the function ------------------------
    "release_pressed",
    # -- cheap protocol / pure helpers ---------------------------------------
    "print",
    "float",
    "int",
    "isinstance",
    "list",
    "max",
    "min",
    "reversed",
    "set",
    "str",
})

MACRO_ALLOWED_DOTTED_CALLS = frozenset({
    "asyncio.sleep",           # the macro's own pacing; yields the loop
    "step.get",                # macro step fields
    "vks.append",
    "pressed_keys.append",
    "pressed_mouse.add",
    "pressed_mouse.clear",
    "pressed_mouse.discard",
    "pressed_pad.add",
    "pressed_pad.clear",
    "pressed_pad.discard",
})

MACRO_ALLOWED_ATTRIBUTE_READS = frozenset({
    "asyncio.CancelledError",  # re-raised so the finally block still runs
})

MACRO_ALLOWED_CHAINED_CALLS = frozenset({
    "str().upper",             # normalises the pad button code
})

# Callees that must never appear inside the hot path, bare or dotted.
FORBIDDEN_EXACT = frozenset({
    "open",
    "send_input",
    "time.sleep",
    "json.load",
    "json.dump",
    "build_pairing",
    "print_pairing_info",
    "register_device",
    "ensure_user_cert",
    "issue_user_cert",
    "revoke_trusted_devices",
    "user_cert_dir",
    "trusted_devices_path",
    "sys_state_snapshot",
    "sys_set_brightness",
    "get_local_ip",
    "get_tailscale_ip",
    "lan_urls",
    "make_ssl_context",
})

# Anything under these receivers is blocking or has no business on the loop.
FORBIDDEN_PREFIXES = (
    "os.",
    "io.",
    "pathlib.",
    "subprocess.",
    "shutil.",
    "socket.",
    "urllib.",
    "ssl.",
    "ctypes.",
    "winreg.",
    "importlib.",
    "qrcode.",
    "vg.",
    "threading.",
)

# Attribute names that must not appear as the callee of a call in the handler.
FORBIDDEN_ATTRS = frozenset({
    "communicate",
    "wait",
    "join",
    "acquire",
    "recv",
    "sendall",
    "read",
    "write",
    "flush",
})

# `await asyncio.sleep` is allowed: it yields the loop. `time.sleep` is not,
# and is covered by FORBIDDEN_EXACT.

# Signature of every frozen helper: name -> required positional parameter list.
CHECKED_SIGNATURES = {
    "send_input": ["itype", "ii"],
    "move_mouse_raw": ["dx", "dy"],
    "move_mouse_abs": ["nx", "ny"],
    "mouse_button": ["btn", "down"],
    "mouse_wheel": ["amount", "horizontal"],
    "press_key": ["vk", "down"],
    "type_text": ["text"],
    "set_clipboard_text": ["text"],
    "set_pad_button": ["pad", "code", "down"],
    "_stick": ["v"],
    "_acquire_slot": ["ws", "loop"],
    "_release_slot": ["slot"],
    "execute_macro": ["steps", "pad", "allow_pointer"],
}

# Module constants the protocol and the slot model depend on.
CHECKED_CONSTANTS = {
    "MAX_PLAYERS": 4,
    "MAX_TRUSTED_DEVICES": 16,
    "WATCHDOG_TIMEOUT": 5.0,
    "WS_AUTH_TIMEOUT": 12.0,
    "PORT": 8000,
}

# Calls that must still be present inside ws_handler. Deleting any of these
# silently leaks a held key, a held button or a pad slot.
REQUIRED_HOT_PATH_CALLS = ("release_everything", "cancel_macro", "_release_slot")

# The same guarantee for execute_macro: without release_pressed() in its
# finally block, a cancelled macro leaves a key or a button held down.
MACRO_REQUIRED_CALLS = ("release_pressed",)

# The functions the guard polices, and the allowlists that apply to each.
#
# `bare` / `dotted` / `chained` are the callee allowlists, keyed by the shape
# of the call target. `attributes` are the attribute expressions that may be
# read. `required` are the callees that must still be present. The guard
# walks each of these functions, including its nested defs.
PROTECTED_FUNCTIONS = {
    HOT_PATH: {
        "bare": ALLOWED_BARE_CALLS,
        "dotted": ALLOWED_DOTTED_CALLS,
        "chained": ALLOWED_CHAINED_CALLS,
        "attributes": ALLOWED_ATTRIBUTE_READS,
        "required": REQUIRED_HOT_PATH_CALLS,
        "requires_receive_loop": True,
    },
    MACRO_PATH: {
        "bare": MACRO_ALLOWED_BARE_CALLS,
        "dotted": MACRO_ALLOWED_DOTTED_CALLS,
        "chained": MACRO_ALLOWED_CHAINED_CALLS,
        "attributes": MACRO_ALLOWED_ATTRIBUTE_READS,
        "required": MACRO_REQUIRED_CALLS,
        "requires_receive_loop": False,
    },
}
