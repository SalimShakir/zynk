"""M1 suite orchestrator.

Runs each measurement window as two processes so the numbers mean something:

    serve.py  (stubbed input, real server)   <- measured here
    probe.py  (headless phones)              <- runs in this process

If the client ran inside the server process, both event loops would share one
GIL and the RTT percentiles would report GIL hand-offs, not Zynk. Keeping them
apart costs nothing and removes a whole class of false result.

Every scenario is validated before it is allowed into the report: the stubs
must have installed, the startup self-test must have passed, and no Win32
input entry point may have been touched. If any of that fails the suite exits
non-zero and no baseline is written.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import hashlib
import json
import os
import platform
import queue
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools.perf import cleanup as cleanup_mod  # noqa: E402
from tools.perf import guard, probe, report, serve as serve_mod, stub as stub_mod  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SERVE = os.path.join(HERE, "serve.py")

# Seconds discarded after connecting, before the measurement window opens.
WARMUP = 2.0

SUITE = (
    # name, profile, perf instrumentation, repetitions
    ("baseline-1p", "single120", False, 3),
    ("instrumented-1p", "single120", True, 3),
    ("baseline-4p", "quad120", False, 3),
    ("instrumented-4p", "quad120", True, 3),
    ("noinput-4p", "transport4", True, 2),
    ("idle-1p", "idle", True, 2),
    ("stress-4p", "stress", True, 2),
)


class _Stream:
    """Read a child's stdout on a thread so nothing blocks forever."""

    def __init__(self, proc):
        self.proc = proc
        self.lines = []
        self.queue = queue.Queue()
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _pump(self):
        try:
            for line in self.proc.stdout:
                text = line.rstrip("\r\n")
                self.lines.append(text)
                self.queue.put(text)
        except Exception:
            pass

    def wait_for(self, prefix, timeout):
        deadline = time.perf_counter() + timeout
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise TimeoutError(
                    f"no {prefix!r} from child in {timeout}s; output was:\n"
                    + "\n".join(self.lines[-40:])
                )
            try:
                line = self.queue.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                if self.proc.poll() is not None and self.queue.empty():
                    raise TimeoutError(
                        f"child exited ({self.proc.returncode}) before {prefix!r}; "
                        "output was:\n" + "\n".join(self.lines[-40:])
                    )
                continue
            if line.startswith(prefix):
                return line


def _spawn(duration, perf_enabled, interval=0.001, timer_res=True):
    env = dict(os.environ)
    env[stub_mod.STUB_ENV] = "1"
    env["ZYNK_PERF"] = "1" if perf_enabled else "0"
    env["PYTHONUNBUFFERED"] = "1"
    # Outside the synced repo: a file watcher uploading results mid-run is a
    # measurable interference source on this machine.
    out = os.path.join(tempfile.mkdtemp(prefix="zynk-perf-run-"), "serve.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    started = time.perf_counter()
    cmd = [sys.executable, SERVE, "--port", "0", "--duration", f"{duration:.2f}",
           "--interval", str(interval), "--out", out]
    if not timer_res:
        cmd.append("--no-timer-res")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
        cwd=ROOT,
    )
    stream = _Stream(proc)
    try:
        line = stream.wait_for("PERF_READY ", timeout=60)
    except Exception:
        proc.kill()
        raise
    ready_at = time.perf_counter()
    info = json.loads(line[len("PERF_READY "):])
    return {
        "proc": proc,
        "stream": stream,
        "out": out,
        "port": info["port"],
        "t_ready": info["t_ready"],
        "spawn_to_ready": ready_at - started,
        "perf_enabled": info["perf_enabled"],
        "timer_resolution": info.get("timer_resolution"),
    }


def _finish(handle):
    try:
        handle["proc"].wait(timeout=120)
    except subprocess.TimeoutExpired:
        handle["proc"].kill()
        handle["proc"].wait(timeout=10)
    handle["stream"].thread.join(timeout=5)
    with open(handle["out"], "r", encoding="utf-8") as fh:
        data = json.load(fh)
    try:
        os.remove(handle["out"])
    except OSError:
        pass
    return data


def _microbenchmark(iterations=200_000, rounds=5):
    """Cost of exactly what ZYNK_PERF=1 adds to one message, in nanoseconds.

    A shared desktop can interrupt a 200k-iteration loop at any point, which
    only ever makes a round look *slower*. The reported figure is therefore the
    minimum of `rounds` rounds: the least-interrupted measurement is the best
    available estimate of the added cost, and the spread across rounds is
    reported too so the noise is visible rather than hidden.
    """
    import collections

    sink = collections.deque(maxlen=100_000)
    per_round = []
    controls = []
    for _ in range(rounds):
        # Control: the loop itself, with neither timestamp nor append.
        t0 = time.perf_counter()
        i = 0
        for _ in range(iterations):
            i += 1
        control = time.perf_counter() - t0

        t0 = time.perf_counter()
        for _ in range(iterations):
            a = time.perf_counter()
            b = time.perf_counter()
            if True:
                sink.append(b - a)
        instrumented = time.perf_counter() - t0

        controls.append(control)
        per_round.append((instrumented - control) / iterations * 1e9)

    per_message = min(per_round)
    return {
        "iterations": iterations,
        "rounds": rounds,
        "control_s": min(controls),
        "instrumented_s": min(controls) + per_message * iterations / 1e9,
        "ns_per_message": per_message,
        "ns_per_message_rounds": [round(v, 1) for v in per_round],
        "pct_of_one_core_at_480_msg_s": per_message * 480 / 1e7,
    }


def _cold_start(rounds=5):
    samples = []
    for _ in range(rounds):
        handle = _spawn(0.05, True)
        samples.append(handle["spawn_to_ready"] * 1000.0)
        _finish(handle)
    return report.summarize(samples)


def _run_cleanup(iterations):
    import server as zynk

    stub = stub_mod.install(zynk)
    try:
        return asyncio.run(cleanup_mod.cleanup_suite(zynk, stub, iterations=iterations))
    finally:
        # Leave the module as close to how it was imported as possible.
        for name, original in stub.originals.items():
            if name.startswith("user32."):
                setattr(zynk.user32, name.split(".", 1)[1], original)


def _median(values):
    ordered = sorted(values)
    if not ordered:
        return None
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _median_merge(rows):
    """Element-wise median of structurally identical report rows."""
    first = rows[0]
    out = {}
    for key, value in first.items():
        if isinstance(value, dict):
            out[key] = _median_merge([row[key] for row in rows])
        elif isinstance(value, bool) or value is None:
            out[key] = value
        elif isinstance(value, (int, float)):
            numbers = [
                row[key] for row in rows
                if isinstance(row.get(key), (int, float)) and not isinstance(row.get(key), bool)
            ]
            median = _median(numbers)
            out[key] = round(median, 4) if median is not None else None
        else:
            out[key] = value
    return out


def _spread(rows, path):
    values = []
    for row in rows:
        cur = row
        try:
            for key in path:
                cur = cur[key]
        except (KeyError, TypeError):
            continue
        if isinstance(cur, (int, float)) and not isinstance(cur, bool):
            values.append(round(float(cur), 3))
    if not values:
        return None
    return {"min": min(values), "max": max(values), "n": len(values)}


def _run_scenario(name, profile, perf_enabled, args, repeats):
    spec = probe.PROFILES[profile]
    duration = spec["duration"] * args.scale
    runs = []
    for attempt in range(repeats):
        print(
            f"[scenario] {name} ({profile}, {spec['phones']} phone(s), {duration:.0f}s"
            f", run {attempt + 1}/{repeats})",
            flush=True,
        )
        handle = _spawn(duration + WARMUP + 3.0, perf_enabled, timer_res=not args.no_timer_res)
        try:
            probe_result = asyncio.run(
                probe.run_profile(
                    f"ws://127.0.0.1:{handle['port']}/ws",
                    profile=profile,
                    pin="246810",
                    duration=duration,
                    allow_input=True,
                    warmup=WARMUP,
                )
            )
        except Exception as exc:
            handle["proc"].kill()
            print(f"  probe failed: {exc!r}", file=sys.stderr)
            return None

        serve_result = _finish(handle)
        serve_result["spawn_to_ready_ms"] = handle["spawn_to_ready"] * 1000.0

        proof = serve_result.get("stub") or {}
        if not proof.get("ok") or proof.get("os_calls"):
            print(f"  INVALID: input stubs were bypassed: {proof}", file=sys.stderr)
            return None
        if not (serve_result.get("guard") or {}).get("ok"):
            print("  INVALID: guard failed in the child process", file=sys.stderr)
            return None
        if not probe_result.get("rtt_ms"):
            print("  WARNING: no RTT samples", file=sys.stderr)
        if probe_result.get("duplicate_slots"):
            print("  WARNING: two phones were given the same slot", file=sys.stderr)

        row = report.scenario_summary(name, probe_result, serve_result)
        row["serve"] = {
            "elapsed": serve_result.get("elapsed"),
            "interval": serve_result.get("interval"),
            "stall_samples": len(serve_result.get("stalls") or []),
            "handler_samples": len(serve_result.get("handlers") or []),
            "spawn_to_ready_ms": round(serve_result["spawn_to_ready_ms"], 1),
            "timer_resolution": serve_result.get("timer_resolution"),
            "phone_count_at_end": serve_result.get("phone_count_at_end"),
            "slots_busy_at_end": serve_result.get("slots_busy_at_end"),
            "stub_calls": proof.get("calls"),
        }
        runs.append(row)
        print(
            f"  rtt p50 {row['rtt_ms'].get('p50')} ms / p99 {row['rtt_ms'].get('p99')} ms, "
            f"stall p99 {row['stall_ms'].get('p99')} ms, "
            f"{row['frames']['throughput_per_s']} frames/s, "
            f"{row['process']['cpu_cores']} cores",
            flush=True,
        )

    merged = _median_merge(runs)
    merged["repetitions"] = len(runs)
    # The client cannot always hold its target rate on a shared desktop. Below
    # 90% of the requested rate the run is under-paced: the numbers are still
    # valid, but they describe a lighter load than the profile name claims.
    merged["under_paced"] = bool(
        merged.get("achieved_hz")
        and merged["achieved_hz"] < (spec["hz"] or 1) * 0.90
    )
    merged["spread"] = {
        "rtt_p50": _spread(runs, ("rtt_ms", "p50")),
        "rtt_p99": _spread(runs, ("rtt_ms", "p99")),
        "stall_p99": _spread(runs, ("stall_ms", "p99")),
        "handler_p99": _spread(runs, ("handler_ms", "p99")),
        "throughput": _spread(runs, ("frames", "throughput_per_s")),
        "cpu_cores": _spread(runs, ("process", "cpu_cores")),
    }
    merged["runs"] = [
        {
            "rtt_p50": r["rtt_ms"].get("p50"),
            "rtt_p99": r["rtt_ms"].get("p99"),
            "stall_p99": r["stall_ms"].get("p99"),
            "throughput": r["frames"]["throughput_per_s"],
            "cpu_cores": r["process"]["cpu_cores"],
            "achieved_hz": r["achieved_hz"],
        }
        for r in runs
    ]
    return merged


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run the Zynk M1 performance suite")
    ap.add_argument("--outdir", default=os.path.join(HERE, "results"))
    ap.add_argument("--scale", type=float, default=1.0, help="multiply every duration")
    ap.add_argument("--cleanup-iterations", type=int, default=200)
    ap.add_argument("--skip-coldstart", action="store_true")
    ap.add_argument("--no-timer-res", action="store_true", help="leave the Windows timer at its default")
    ap.add_argument("--repeats", type=int, default=0, help="override runs per scenario (0 = suite default)")
    ap.add_argument("--only", nargs="*", help="scenario names to run")
    args = ap.parse_args(argv)

    guard_result = guard.run()
    if not guard_result["ok"]:
        print("guard failed; refusing to benchmark an unfrozen hot path", file=sys.stderr)
        for violation in guard_result["violations"]:
            print(f"  {violation}", file=sys.stderr)
        return 2

    # This process runs the cleanup suite, which installs the same stubs. The
    # harness entry point is the opt-in; serve.py still refuses without the
    # variable, which is checked separately in _spawn().
    os.environ[stub_mod.STUB_ENV] = "1"
    print("input stubs: enabled - no simulated frame can reach the OS")

    # The probe lives in this process. Without 1 ms timers its own send pacing
    # is quantised to ~15.6 ms, which silently turns a "400 Hz" profile into a
    # ~64 Hz one. Applied to every scenario, including the idle reference.
    client_timer_rc = serve_mod._timer_resolution_start(enabled=not args.no_timer_res)
    try:
        return _suite(args, guard_result, client_timer_rc)
    finally:
        serve_mod._timer_resolution_stop()


def _suite(args, guard_result, client_timer_rc):
    with open(os.path.join(ROOT, "server.py"), "rb") as fh:
        server_sha = hashlib.sha256(fh.read()).hexdigest()

    scenarios = []
    failed = False

    for name, profile, perf_enabled, repeats in SUITE:
        if args.only and name not in args.only:
            continue
        row = _run_scenario(name, profile, perf_enabled, args, args.repeats or repeats)
        if row is None:
            failed = True
            continue
        scenarios.append(row)

    by_name = {row["name"]: row for row in scenarios}

    # The stall floor is the platform's sleep granularity (1 ms after
    # timeBeginPeriod, ~15.6 ms without it), not Zynk. Report the excess over
    # the idle run so a loaded scenario is compared with the same floor.
    idle_p99 = (by_name.get("idle-1p", {}).get("stall_ms") or {}).get("p99")
    idle_max = (by_name.get("idle-1p", {}).get("stall_ms") or {}).get("max")
    for row in scenarios:
        stalls = row.get("stall_ms") or {}
        stalls["p99_excess_over_idle"] = (
            None if idle_p99 is None or stalls.get("p99") is None
            else round(stalls["p99"] - idle_p99, 3)
        )
        stalls["max_excess_over_idle"] = (
            None if idle_max is None or stalls.get("max") is None
            else round(stalls["max"] - idle_max, 3)
        )

    def _delta(base, test, path, digits=3):
        a, b = by_name.get(base), by_name.get(test)
        if not a or not b:
            return None
        try:
            cur, ref = b, a
            for key in path[:-1]:
                cur = cur[key]
                ref = ref[key]
            value = cur[path[-1]] - ref[path[-1]]
            return None if value is None else round(value, digits)
        except (KeyError, TypeError):
            return None

    micro = _microbenchmark()
    overhead = {
        "micro_ns_per_message": round(micro["ns_per_message"], 1),
        "micro_pct_of_core_at_480": round(micro["pct_of_one_core_at_480_msg_s"], 4),
        "rtt_p99_delta_ms": _delta("baseline-1p", "instrumented-1p", ("rtt_ms", "p99")),
        "rtt_p50_delta_ms": _delta("baseline-1p", "instrumented-1p", ("rtt_ms", "p50")),
        "stall_p99_delta_ms": _delta("baseline-1p", "instrumented-1p", ("stall_ms", "p99")),
        "stall_max_delta_ms": _delta("baseline-1p", "instrumented-1p", ("stall_ms", "max")),
        "handler_p50_instrumented_ms": (by_name.get("instrumented-1p", {}).get("handler_ms") or {}).get("p50"),
        "throughput_delta_pct": None,
    }
    base_tp = by_name.get("baseline-1p", {}).get("frames", {}).get("throughput_per_s")
    test_tp = by_name.get("instrumented-1p", {}).get("frames", {}).get("throughput_per_s")
    if base_tp and test_tp:
        overhead["throughput_delta_pct"] = round((test_tp - base_tp) / base_tp * 100.0, 2)
    overhead["stall_p99_excess_over_idle_ms"] = (
        by_name.get("instrumented-1p", {}).get("stall_ms") or {}
    ).get("p99_excess_over_idle")

    cold = {"n": 0} if args.skip_coldstart else _cold_start()
    print("[cleanup] forced disconnects...", flush=True)
    cleanup_result = _run_cleanup(args.cleanup_iterations)
    print(f"  cleanup ok={cleanup_result['ok']} forced={cleanup_result['forced']}", flush=True)

    env = {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "cpu_count": os.cpu_count(),
        "server_sha": server_sha,
        "client_timer_resolution": client_timer_rc,
    }

    all_stubbed = all(row["stub_ok"] and not row["os_input_calls"] for row in scenarios) and bool(scenarios)
    summary = {
        "generated": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "env": env,
        "guard": guard_result,
        "scenarios": scenarios,
        "overhead": overhead,
        "microbenchmark": {k: (round(v, 9) if isinstance(v, float) else v) for k, v in micro.items()},
        "cold_start_ms": cold,
        "cleanup": cleanup_result,
        "all_stubbed": all_stubbed,
        "os_input_calls_total": sum(sum((r["os_input_calls"] or {}).values()) for r in scenarios),
        "suite_failed": failed or not all_stubbed or not cleanup_result.get("ok"),
    }

    json_path, md_path = report.write_outputs(summary, args.outdir)
    print(f"\nreport: {md_path}")
    print(f"data:   {json_path}")
    print(f"safety: all_stubbed={summary['all_stubbed']} os_input_calls={summary['os_input_calls_total']}")
    if summary["suite_failed"]:
        print("SUITE FAILED", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
