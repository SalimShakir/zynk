"""Headless WebSocket phones for the M1 harness.

The client reproduces what `index.html` actually sends: the same `ping` frame
with a `ts` field, the same `s` / `m` / `b` input shapes, the same 1.5 s ping
period, and the same auth messages (`?pin=` for a fresh pair, `?token=` for a
returning phone).

Two things it deliberately does NOT reproduce, because they would make the
number look better than reality:

  * the browser's droppable-frame policy (`index.html:2142`), which throws away
    stale motion frames when the socket backs up. The headless client awaits
    every send, so it is stricter than a real phone.
  * the phone's own frame scheduling (`requestAnimationFrame`, usually 60 Hz).
    To hit 120 Hz and above the client sleeps until the next frame is due and
    replays up to MAX_BURST frames if a wake was late, which is what a phone
    that missed a frame does; the number of dropped backlogs is reported as
    `frames_skipped`.

What it measures is WebSocket round-trip time, not input latency. The probe
frame travels client -> server -> handler -> `pong` -> client, so the number
includes two network hops and the handler. It is never an end-to-end figure.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time

import aiohttp

PING_PERIOD = 1.5  # index.html:2312 - used by the profiles that send no input
RTT_PROBE_HZ = 10.0  # statistical power: 20 s x 10 Hz = 200 samples per phone
MAX_BURST = 32     # frames replayed in one wake before the backlog is dropped
CONNECT_TIMEOUT = 10.0
SETTLE = 0.25

PROFILES = {
    # name: phones, frames per second per phone (0 = pings only), seconds, sends input
    "transport": {"phones": 1, "hz": 0, "duration": 15.0, "input": False},
    "transport4": {"phones": 4, "hz": 0, "duration": 15.0, "input": False},
    "idle": {"phones": 1, "hz": 0, "duration": 10.0, "input": False},
    "single120": {"phones": 1, "hz": 120, "duration": 20.0, "input": True},
    "quad120": {"phones": 4, "hz": 120, "duration": 20.0, "input": True},
    "stress": {"phones": 4, "hz": 400, "duration": 10.0, "input": True},
}

INPUT_PROFILES = frozenset(n for n, p in PROFILES.items() if p["input"])


def _input_frame(i):
    """Cycle the three dominant frame kinds so both the pad and mouse paths run."""
    slot = i % 3
    if slot == 0:
        return '{"t":"s","x":0.42,"y":-0.31}'
    if slot == 1:
        return '{"t":"m","dx":7,"dy":-3}'
    return '{"t":"b","b":"A","d":%s}' % ("true" if (i // 3) % 2 == 0 else "false")


def _ws_url(base, pin=None, token=None):
    sep = "&" if "?" in base else "?"
    if token:
        return f"{base}{sep}token={token}"
    if pin:
        return f"{base}{sep}pin={pin}"
    return base


async def _connect(session, url, timeout=CONNECT_TIMEOUT):
    """Connect and read until `hello`. Returns (ws, info) or raises."""
    t0 = time.perf_counter()
    ws = await asyncio.wait_for(
        session.ws_connect(url, heartbeat=None, timeout=CONNECT_TIMEOUT), timeout
    )
    token = None
    slot = None
    ar = None
    while True:
        msg = await asyncio.wait_for(ws.receive(), timeout)
        if msg.type != aiohttp.WSMsgType.TEXT:
            raise RuntimeError(f"unexpected frame before hello: {msg.type}")
        data = json.loads(msg.data)
        kind = data.get("t")
        if kind == "auth":
            if not data.get("ok"):
                raise RuntimeError(f"auth rejected: {data.get('reason')}")
            token = data.get("tok") or token
            continue
        if kind == "hello":
            if data.get("full"):
                raise RuntimeError("server rejected the connection: all slots in use")
            slot = data.get("slot")
            ar = data.get("ar")
            break
        raise RuntimeError(f"unexpected frame before hello: {kind!r}")
    return ws, {
        "token": token,
        "slot": slot,
        "ar": ar,
        "connect_ms": (time.perf_counter() - t0) * 1000.0,
    }


async def _drive(ws, hz, duration, rtts, counters):
    """Send for `duration` seconds at `hz`, probe RTT throughout.

    With input flowing the RTT probe runs at RTT_PROBE_HZ so a p99 means
    something; the idle and transport profiles keep the real client's 1.5 s
    period, because there the ping *is* the only traffic.
    """
    interval = 1.0 / hz if hz else 0.25
    ping_interval = 1.0 / RTT_PROBE_HZ if hz else PING_PERIOD
    deadline = time.perf_counter() + duration
    next_ping = time.perf_counter()
    next_send = time.perf_counter()
    i = 0
    while True:
        now = time.perf_counter()
        if now >= deadline:
            break

        if now >= next_ping:
            ts = time.perf_counter() * 1000.0
            await ws.send_str(json.dumps({"t": "ping", "ts": ts}))
            counters["pings_sent"] += 1
            next_ping = now + ping_interval

        if hz:
            # A scheduler wake can be up to one platform tick late, so several
            # frames may be due at once. Send them back to back rather than
            # silently dropping them: without this the client is capped at one
            # frame per wake (~130 Hz here) and a "400 Hz" profile would quietly
            # measure 120 Hz. The burst is bounded so a long stall cannot turn
            # into an unbounded flood.
            burst = 0
            while next_send <= now and burst < MAX_BURST:
                await ws.send_str(_input_frame(i))
                counters["input_sent"] += 1
                i += 1
                burst += 1
                next_send += interval
            if burst == MAX_BURST:
                # Fell further behind than we are willing to replay: give up on
                # the lost frames instead of accelerating for the rest of the run.
                counters["frames_skipped"] += 1
                next_send = time.perf_counter()
            wait_until = next_send
        else:
            wait_until = now + 0.25

        delay = wait_until - time.perf_counter()
        if delay > 0:
            await asyncio.sleep(delay)


async def _read(ws, rtts, counters):
    try:
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except Exception:
                continue
            if data.get("t") == "pong":
                ts = data.get("ts")
                if isinstance(ts, (int, float)):
                    rtts.append(time.perf_counter() * 1000.0 - ts)
                    counters["pongs"] += 1
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # a closed socket is normal at the end of a run
        counters["errors"].append(f"reader: {exc!r}")


async def run_profile(target, profile="single120", pin=None, token=None,
                      duration=None, phones=None, allow_input=False, warmup=0.0):
    spec = PROFILES[profile]
    duration = spec["duration"] if duration is None else duration
    phones = spec["phones"] if phones is None else phones
    sends_input = bool(spec["input"])

    if sends_input and not allow_input:
        raise PermissionError(
            "this profile sends input frames; pass allow_input=True only against "
            "the harness's own stubbed server"
        )

    timeout = aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT)
    connector = aiohttp.TCPConnector(limit=0, force_close=False)
    result = {
        "profile": profile,
        "phones": phones,
        "requested_hz": spec["hz"],
        "duration": duration,
        "sends_input": sends_input,
        "target": target,
        "connect_ms": [],
        "slots": [],
        "rtt_ms": [],
        "pings_sent": 0,
        "pongs": 0,
        "input_sent": 0,
        "errors": [],
    }

    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        connections = []
        tok = token
        for index in range(phones):
            use_pin = pin if index == 0 or not tok else None
            url = _ws_url(target, pin=use_pin, token=None if use_pin else tok)
            ws, info = await _connect(session, url)
            if info["token"]:
                tok = info["token"]
            result["connect_ms"].append(round(info["connect_ms"], 3))
            result["slots"].append(info["slot"])
            connections.append(ws)

        rtts = []
        counters = {
            "pings_sent": 0,
            "pongs": 0,
            "input_sent": 0,
            "frames_skipped": 0,
            "errors": result["errors"],
        }
        if warmup:
            # Let the freshly spawned server finish importing, let Windows
            # finish scanning it, and let the connections settle: the first
            # seconds of a new process are not representative and would
            # otherwise dominate p99.
            await asyncio.sleep(warmup)
        readers = [asyncio.create_task(_read(ws, rtts, counters)) for ws in connections]
        t_start = time.perf_counter()
        try:
            await asyncio.gather(
                *(_drive(ws, spec["hz"], duration, rtts, counters) for ws in connections)
            )
        finally:
            t_end = time.perf_counter()
            await asyncio.sleep(SETTLE)  # let in-flight pongs land
            for ws in connections:
                try:
                    await ws.close()
                except Exception:
                    pass
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

        result.update(
            {
                "t_start": t_start,
                "t_end": t_end,
                "elapsed": t_end - t_start,
                "rtt_ms": rtts,
                "pings_sent": counters["pings_sent"],
                "pongs": counters["pongs"],
                "input_sent": counters["input_sent"],
                "frames_skipped": counters["frames_skipped"],
                "dropped_probe": counters["pings_sent"] - counters["pongs"],
                "achieved_hz": round(
                    counters["input_sent"] / max(1e-9, t_end - t_start) / phones, 2
                ),
                "duplicate_slots": len(set(result["slots"])) != len(result["slots"]),
            }
        )
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description="Zynk headless WebSocket phone")
    ap.add_argument("--target", required=True, help="ws://host:port/ws")
    ap.add_argument("--profile", default="transport", choices=sorted(PROFILES))
    ap.add_argument("--pin")
    ap.add_argument("--token")
    ap.add_argument("--duration", type=float)
    ap.add_argument("--warmup", type=float, default=2.0)
    ap.add_argument("--phones", type=int)
    ap.add_argument("--out", help="write the raw result JSON here")
    ap.add_argument(
        "--unsafe-input",
        action="store_true",
        help="allow an input profile against a real build (sends real input!)",
    )
    args = ap.parse_args(argv)

    if args.profile in INPUT_PROFILES and not args.unsafe_input:
        print(
            f"refusing profile {args.profile!r}: it sends input frames, which "
            "would reach the operating system on a real build.\n"
            "Use --profile transport against a running Zynk, or --unsafe-input "
            "if you really mean it.",
            file=sys.stderr,
        )
        return 2

    result = asyncio.run(
        run_profile(
            args.target,
            profile=args.profile,
            pin=args.pin,
            token=args.token,
            duration=args.duration,
            phones=args.phones,
            allow_input=args.unsafe_input or args.profile not in INPUT_PROFILES,
            warmup=args.warmup,
        )
    )
    text = json.dumps({k: v for k, v in result.items() if k != "rtt_ms"}, indent=2)
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
