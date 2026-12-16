"""Percentiles and report rendering for the M1 harness.

Percentiles use the nearest-rank definition on the sorted sample:

    rank = ceil(p / 100 * n) - 1

so p99 of 100 samples is the 99th smallest, not an interpolation. With a few
thousand samples the difference from linear interpolation is under one
microsecond, but the definition is stated so a future reader can reproduce the
numbers exactly.
"""

from __future__ import annotations

import json
import math
import os

PERCENTILES = (("p50", 50.0), ("p95", 95.0), ("p99", 99.0), ("p99.9", 99.9))


def percentile(sorted_values, p):
    if not sorted_values:
        return None
    n = len(sorted_values)
    if n == 1:
        return float(sorted_values[0])
    rank = math.ceil(p / 100.0 * n) - 1
    rank = max(0, min(n - 1, rank))
    return float(sorted_values[rank])


def summarize(values):
    """min/p50/p95/p99/p99.9/max/mean of a sample list."""
    if not values:
        return {"n": 0}
    ordered = sorted(float(v) for v in values)
    out = {"n": len(ordered), "min": ordered[0], "max": ordered[-1], "mean": sum(ordered) / len(ordered)}
    for label, p in PERCENTILES:
        out[label] = percentile(ordered, p)
    return out


def in_window(samples, t0, t1):
    """Keep (timestamp, value) pairs whose timestamp is inside [t0, t1]."""
    if t0 is None or t1 is None:
        return list(samples), False
    kept = [value for stamp, value in samples if t0 <= stamp <= t1]
    if not kept:
        return [value for _, value in samples], False
    return kept, True


def _handler_stats(raw, t0, t1):
    """Split recorded (start, duration) pairs into durations and arrival gaps.

    The gap between consecutive handler starts is a stall measure that does not
    depend on a timer: if the loop went 40 ms without touching any frame while
    480 frames/s were arriving, something blocked it for 40 ms.
    """
    pairs = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            pairs.append((float(item[0]), float(item[1])))
        else:
            pairs.append((None, float(item)))
    if t0 is not None and t1 is not None:
        windowed = [(start, dur) for start, dur in pairs
                    if start is not None and t0 <= start <= t1]
        if windowed:
            pairs = windowed
    durations = [dur * 1000.0 for _, dur in pairs]
    starts = [start for start, _ in pairs if start is not None]
    gaps = [(starts[i + 1] - starts[i]) * 1000.0 for i in range(len(starts) - 1)]
    return len(pairs), durations, gaps


def scenario_summary(name, probe_result, serve_result, cleanup_result=None):
    """Merge one probe run and one server run into a single report row."""
    rtt = summarize(probe_result.get("rtt_ms") or [])
    stalls_raw = serve_result.get("stalls") or []
    stalls, aligned = in_window(stalls_raw, probe_result.get("t_start"), probe_result.get("t_end"))
    stall_ms = summarize([v * 1000.0 for v in stalls])

    handlers, durations, gaps = _handler_stats(
        serve_result.get("handlers") or [],
        probe_result.get("t_start"),
        probe_result.get("t_end"),
    )
    handler_ms = summarize(durations)
    gap_ms = summarize(gaps)

    sent = int(probe_result.get("input_sent", 0)) + int(probe_result.get("pings_sent", 0))
    received = int(probe_result.get("pongs", 0))
    cpu = serve_result.get("cpu") or {}
    mem = serve_result.get("memory") or {}

    return {
        "name": name,
        "profile": probe_result.get("profile"),
        "phones": probe_result.get("phones"),
        "requested_hz": probe_result.get("requested_hz"),
        "achieved_hz": probe_result.get("achieved_hz"),
        "duration_s": round(float(probe_result.get("elapsed") or 0.0), 2),
        "perf_enabled": serve_result.get("perf_enabled"),
        "rtt_ms": rtt,
        "stall_ms": stall_ms,
        "stall_aligned": aligned,
        "handler_ms": handler_ms,
        "frame_gap_ms": gap_ms,
        "frames": {
            "sent": sent,
            "input": int(probe_result.get("input_sent", 0)),
            "pings": int(probe_result.get("pings_sent", 0)),
            "pongs": received,
            "probe_lost": int(probe_result.get("dropped_probe", 0)),
            "skipped": int(probe_result.get("frames_skipped", 0)),
            "handled": handlers or None,
            "unaccounted": (sent - handlers) if handlers else None,
            "throughput_per_s": round(sent / max(1e-9, float(probe_result.get("elapsed") or 1.0)), 1),
        },
        "process": {
            "cpu_cores": None if cpu.get("cores") is None else round(cpu["cores"], 4),
            "cpu_seconds": None if cpu.get("seconds") is None else round(cpu["seconds"], 3),
            "working_set_mb": None if mem.get("working_set_end") is None else round(mem["working_set_end"] / 1e6, 1),
            "peak_working_set_mb": None if mem.get("peak_working_set") is None else round(mem["peak_working_set"] / 1e6, 1),
            "threads_max": (serve_result.get("threads") or {}).get("max"),
        },
        "connect_ms": scenario_connect(probe_result),
        "stub_ok": bool((serve_result.get("stub") or {}).get("ok")),
        "os_input_calls": (serve_result.get("stub") or {}).get("os_calls") or {},
        "duplicate_slots": bool(probe_result.get("duplicate_slots")),
        "errors": (probe_result.get("errors") or [])[:10],
        "cleanup": cleanup_result,
    }


def scenario_connect(probe_result):
    values = probe_result.get("connect_ms") or []
    if not values:
        return {"n": 0}
    return summarize(values)


def _fmt(value, digits=2):
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def render_markdown(summary):
    lines = []
    lines.append("# Zynk M1 harness output")
    lines.append("")
    env = summary.get("env") or {}
    lines.append(f"- Generated: {summary.get('generated')}")
    lines.append(f"- Python: {env.get('python')} ({env.get('executable')})")
    lines.append(f"- Platform: {env.get('platform')} / {env.get('machine')}")
    lines.append(f"- server.py SHA-256: {env.get('server_sha')}")
    lines.append(f"- Guard: {'pass' if (summary.get('guard') or {}).get('ok') else 'FAIL'}")
    lines.append("")
    lines.append("## WebSocket RTT (ms) - not input latency")
    lines.append("")
    lines.append("| scenario | n | p50 | p95 | p99 | max |")
    lines.append("|---|---|---|---|---|---|")
    for row in summary.get("scenarios", []):
        rtt = row["rtt_ms"]
        lines.append(
            "| {name} | {n} | {p50} | {p95} | {p99} | {mx} |".format(
                name=row["name"], n=rtt.get("n", 0), p50=_fmt(rtt.get("p50")),
                p95=_fmt(rtt.get("p95")), p99=_fmt(rtt.get("p99")), mx=_fmt(rtt.get("max")),
            )
        )
    lines.append("")
    lines.append("## Event-loop scheduling lag (ms)")
    lines.append("")
    lines.append(
        "This ticker asks the loop to wake every 1 ms while `timeBeginPeriod(1)` "
        "is held. The measured floor is still ~13-16 ms: Windows coalesces timer "
        "expirations, so the number is a property of the platform, not of Zynk. "
        "`excess` is measured against the idle run, which has the same ticker and "
        "no phone traffic. Treat this table as a coarse platform view and use the "
        "frame-gap table below as the gate signal."
    )
    lines.append("")
    lines.append("| scenario | n | p50 | p95 | p99 | p99.9 | max | p99 excess vs idle |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for row in summary.get("scenarios", []):
        s = row["stall_ms"]
        lines.append(
            "| {name} | {n} | {p50} | {p95} | {p99} | {p999} | {mx} | {exc} |".format(
                name=row["name"], n=s.get("n", 0), p50=_fmt(s.get("p50"), 3),
                p95=_fmt(s.get("p95"), 3), p99=_fmt(s.get("p99"), 3),
                p999=_fmt(s.get("p99.9"), 3), mx=_fmt(s.get("max"), 3),
                exc=_fmt(s.get("p99_excess_over_idle"), 3),
            )
        )
    lines.append("")
    lines.append("## Handler duration (ms)")
    lines.append("")
    lines.append(
        "Only available when instrumentation is on. The `baseline-*` scenarios run "
        "with `ZYNK_PERF=0`, so they have no handler samples and no frame-gap data "
        "by construction - that absence is the treatment, not a failed measurement."
    )
    lines.append("")
    lines.append("| scenario | n | p50 | p95 | p99 | max |")
    lines.append("|---|---|---|---|---|---|")
    for row in summary.get("scenarios", []):
        h = row["handler_ms"]
        lines.append(
            "| {name} | {n} | {p50} | {p95} | {p99} | {mx} |".format(
                name=row["name"], n=h.get("n", 0), p50=_fmt(h.get("p50"), 3),
                p95=_fmt(h.get("p95"), 3), p99=_fmt(h.get("p99"), 3), mx=_fmt(h.get("max"), 3),
            )
        )
    lines.append("")
    lines.append("## Frame gap (ms) - timer-free stall measure")
    lines.append("")
    lines.append(
        "Gap between consecutive handler starts while frames are arriving. This "
        "is the signal G3 should use: it does not depend on a timer, so it is "
        "not distorted by Windows timer coalescing. For `single120` the frame "
        "interval is 8.33 ms, for `quad120` about 2.08 ms and for `stress` "
        "about 0.63 ms aggregate, so compare a scenario only with its own floor. "
        "Rows for `baseline-*` are empty by construction (instrumentation off); "
        "`noinput-*` and `idle-*` rows show the probe's own ping period, not a "
        "stall."
    )
    lines.append("")
    lines.append("| scenario | n | p50 | p95 | p99 | p99.9 | max |")
    lines.append("|---|---|---|---|---|---|---|")
    for row in summary.get("scenarios", []):
        g = row.get("frame_gap_ms") or {}
        lines.append(
            "| {name} | {n} | {p50} | {p95} | {p99} | {p999} | {mx} |".format(
                name=row["name"], n=g.get("n", 0), p50=_fmt(g.get("p50"), 3),
                p95=_fmt(g.get("p95"), 3), p99=_fmt(g.get("p99"), 3),
                p999=_fmt(g.get("p99.9"), 3), mx=_fmt(g.get("max"), 3),
            )
        )
    lines.append("")
    lines.append("## Frames and process")
    lines.append("")
    lines.append("| scenario | sent | input | pongs | probe lost | handled | unaccounted | f/s | achieved Hz | cores | WS MB | threads | seen |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for row in summary.get("scenarios", []):
        f = row["frames"]
        p = row["process"]
        lines.append(
            f"| {row['name']} | {f['sent']} | {f['input']} | {f['pongs']} | {f['probe_lost']} | "
            f"{_fmt(f['handled'], 0)} | {_fmt(f['unaccounted'], 0)} | {f['throughput_per_s']} | "
            f"{_fmt(row.get('achieved_hz'), 1)} | "
            f"{_fmt(p['cpu_cores'], 3)} | {_fmt(p['working_set_mb'], 1)} | {_fmt(p['threads_max'], 0)} | "
            f"{'under-paced' if row.get('under_paced') else 'ok'} |"
        )
    lines.append("")
    lines.append("## Instrumentation overhead")
    lines.append("")
    overhead = summary.get("overhead") or {}
    lines.append(f"- microbenchmark: {overhead.get('micro_ns_per_message')} ns per message")
    lines.append(f"- at 480 msg/s: {overhead.get('micro_pct_of_core_at_480')} % of one core")
    lines.append(f"- rtt p99 delta (instrumented - baseline): {overhead.get('rtt_p99_delta_ms')} ms")
    lines.append(f"- stall p99 delta: {overhead.get('stall_p99_delta_ms')} ms")
    lines.append(f"- throughput delta: {overhead.get('throughput_delta_pct')} %")
    lines.append("")
    lines.append("## Run-to-run spread (min-max across repetitions)")
    lines.append("")
    lines.append("This machine is a normal desktop, not a lab: the repo lives in a synced OneDrive folder.")
    lines.append("Read the spread before treating a single scenario difference as real.")
    lines.append("")
    lines.append("| scenario | reps | rtt p50 | rtt p99 | stall p99 | frames/s |")
    lines.append("|---|---|---|---|---|---|")
    for row in summary.get("scenarios", []):
        spread = row.get("spread") or {}

        def rng(key):
            value = spread.get(key) or {}
            if not value:
                return "-"
            return f"{_fmt(value['min'])} - {_fmt(value['max'])}"

        lines.append(
            f"| {row['name']} | {row.get('repetitions', 1)} | {rng('rtt_p50')} | "
            f"{rng('rtt_p99')} | {rng('stall_p99')} | {rng('throughput')} |"
        )
    lines.append("")
    lines.append("## Cold start")
    lines.append("")
    cold = summary.get("cold_start_ms") or {}
    lines.append(
        f"- spawn -> listening, {cold.get('n', 0)} runs: "
        f"min {_fmt(cold.get('min'))} ms, median {_fmt(cold.get('p50'))} ms, "
        f"max {_fmt(cold.get('max'))} ms (includes interpreter start and imports)"
    )
    lines.append("")
    lines.append("## Safety")
    lines.append("")
    lines.append(f"- stubbed in every run: {summary.get('all_stubbed')}")
    lines.append(f"- OS input calls observed: {summary.get('os_input_calls_total')}")
    lines.append(f"- cleanup: {json.dumps(summary.get('cleanup') or {}, separators=(',', ':'))}")
    lines.append("")
    return "\n".join(lines)


def write_outputs(summary, outdir):
    os.makedirs(outdir, exist_ok=True)
    json_path = os.path.join(outdir, "summary.json")
    md_path = os.path.join(outdir, "summary.md")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(render_markdown(summary))
    return json_path, md_path
