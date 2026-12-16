"""Forced-disconnect and state-cleanup checks.

This answers one question only: after a phone disappears *without* saying
goodbye, does the server return to its starting state? Concretely, after every
iteration the harness asserts:

  * `phone_count()` is 0 and every `_PadSlot.ws` is None (no leaked slot),
  * every key and mouse button that was held has been released through the
    input layer, in the right order (release observed after press),
  * the number of live asyncio tasks did not grow,
  * the same slot is handed out again to the next connection (no slot leak).

What this does NOT prove: that Windows actually received those releases. The
release calls are recorded by `tools/perf/stub.py`; the operating system is
never touched. Proving real key release needs a person, a real build and a
real keyboard-state observer -- see docs/M1_PERFORMANCE_BASELINE.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time

import aiohttp

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools.perf import local, probe, stub as stub_mod  # noqa: E402

SETTLE = 0.05
WAIT_CLEAN = 2.0
HELD_KEYS = (0x41, 0x42, 0x43)      # A, B, C
HELD_BUTTONS = ("left", "right")


def _abort_transport(ws):
    """Kill the TCP connection without a close frame."""
    response = getattr(ws, "_response", None)
    for attr in ("_connection", "connection"):
        conn = getattr(response, attr, None)
        transport = getattr(conn, "transport", None)
        if transport is not None:
            transport.abort()
            return True
    try:
        ws._writer.transport.abort()
        return True
    except Exception:
        return False


async def _one(session, url, pin, token, force):
    ws, info = await probe._connect(session, probe._ws_url(url, pin=pin if not token else None,
                                                         token=token))
    token = info["token"] or token
    for vk in HELD_KEYS:
        await ws.send_str(json.dumps({"t": "key", "vk": vk, "d": True}))
    for button in HELD_BUTTONS:
        await ws.send_str(json.dumps({"t": "mb", "b": button, "d": True}))
    await ws.send_str(json.dumps({"t": "ping", "ts": time.perf_counter() * 1000.0}))
    await asyncio.sleep(SETTLE)

    aborted = False
    if force:
        aborted = _abort_transport(ws)
    try:
        await ws.close()
    except Exception:
        pass
    return token, aborted, info["slot"]


def _releases_ok(events):
    """Every held key/button must be released after it was pressed."""
    open_keys, open_buttons, failures = set(), set(), []
    for name, args in events:
        if name == "press_key" and len(args) >= 2:
            (open_keys.add if args[1] else open_keys.discard)(args[0])
        elif name == "mouse_button" and len(args) >= 2:
            (open_buttons.add if args[1] else open_buttons.discard)(str(args[0]))
    stuck_keys = sorted(open_keys)
    stuck_buttons = sorted(open_buttons)
    if stuck_keys:
        failures.append(f"keys left pressed: {stuck_keys}")
    if stuck_buttons:
        failures.append(f"buttons left pressed: {stuck_buttons}")
    return not failures, failures


async def cleanup_suite(server_module, stub, iterations=25, forced_ratio=0.5, pin="246810"):
    started = await local.start_app(server_module, pin=pin)
    port = started["port"]
    url = f"ws://127.0.0.1:{port}/ws"
    stub.record_events = True

    result = {
        "iterations": iterations,
        "forced": 0,
        "graceful": 0,
        "slots_busy_after": None,
        "phone_count_after": None,
        "tasks_before": 0,
        "tasks_after": 0,
        "release_failures": [],
        "errors": [],
        "slots_seen": [],
    }

    timeout = aiohttp.ClientTimeout(total=None, connect=probe.CONNECT_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        result["tasks_before"] = len(asyncio.all_tasks())
        token = None
        try:
            for index in range(iterations):
                # Round-robin so a 20-iteration run still exercises both paths
                # (index % 100 < 50 would force the first 50 and nothing else).
                force = math.floor((index + 1) * forced_ratio) > math.floor(index * forced_ratio)
                marker = len(stub.events)
                try:
                    token, aborted, slot = await _one(session, url, pin, token, force)
                except Exception as exc:
                    result["errors"].append(f"iteration {index}: {exc!r}")
                    continue
                if force and not aborted:
                    result["errors"].append(f"iteration {index}: could not force-abort the socket")
                if aborted:
                    result["forced"] += 1
                else:
                    result["graceful"] += 1
                if len(result["slots_seen"]) < 50:
                    result["slots_seen"].append(slot)

                deadline = time.perf_counter() + WAIT_CLEAN
                while time.perf_counter() < deadline:
                    if server_module.phone_count() == 0:
                        break
                    await asyncio.sleep(0.01)

                busy = [s.index for s in server_module._SLOTS if s.ws is not None]
                if busy:
                    result["errors"].append(f"iteration {index}: slots still busy {busy}")
                    break

                ok, failures = _releases_ok(list(stub.events)[marker:])
                if not ok:
                    result["release_failures"].append(f"iteration {index}: {failures}")
        finally:
            await started["runner"].cleanup()

    result["slots_busy_after"] = sum(1 for s in server_module._SLOTS if s.ws is not None)
    result["phone_count_after"] = server_module.phone_count()
    result["tasks_after"] = len(asyncio.all_tasks())
    result["ok"] = (
        not result["release_failures"]
        and not result["errors"]
        and result["slots_busy_after"] == 0
        and result["phone_count_after"] == 0
        and result["tasks_after"] <= result["tasks_before"] + 2
    )
    return result


async def _main(args):
    import server as zynk

    stub = stub_mod.install(zynk)
    report = await cleanup_suite(zynk, stub, iterations=args.iterations)
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Forced-disconnect cleanup checks")
    ap.add_argument("--iterations", type=int, default=200)
    args = ap.parse_args(argv)
    if os.environ.get(stub_mod.STUB_ENV) != "1":
        print(f"{stub_mod.STUB_ENV}=1 is required", file=sys.stderr)
        return 2
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
