"""Protected components of the real-time input engine.

This file is the machine-readable version of section 3.10 of
docs/M0_FEASIBILITY_AUDIT.md. It exists because the cheapest way to destroy
this product is an innocent-looking `await something_blocking()` added to
`ws_handler`, and no unit test would notice until a phone felt it.

How the check works (see guard.py):

  * Every call inside `ws_handler` whose callee is a bare name must appear in
    ALLOWED_BARE_CALLS. Adding `do_new_thing()` to the handler therefore fails
    CI until someone deliberately registers it here, next to a note about
    whether it is safe on the loop.
  * Any callee in FORBIDDEN_EXACT or under a FORBIDDEN_PREFIX is rejected
    outright, bare or dotted.
  * Every `run_in_executor` call must pass `None` (the default pool) or an
    explicit executor; the argument is checked structurally.
  * The signatures of the frozen helpers and the module constants that the
    protocol depends on are asserted.

What this check CANNOT do, and does not claim to do:

  * It cannot see inside an allowed helper. `press_key` really does call
    SendInput synchronously; that is the design, not an oversight.
  * It cannot resolve chained calls such as
    `asyncio.get_running_loop().run_in_executor(...)` to a name, so those are
    checked by their attribute (`run_in_executor`) instead.
  * It cannot see hand-built dispatch: getattr, a dict of callables, an
    object with __getattr__, or a function passed around by reference.
  * It does not analyse `execute_macro`, which legitimately awaits and sleeps.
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
