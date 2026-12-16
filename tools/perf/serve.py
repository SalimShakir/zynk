"""Test-only server process for the M1 harness.

It imports the real `server.py`, installs the recording stubs, binds the real
aiohttp app to 127.0.0.1 on an ephemeral port, and runs until the measurement
window ends. It deliberately does NOT call `start_background()`: that would
register the machine with the vendor API and start Let's Encrypt issuance,
neither of which belongs in a benchmark run. Everything else -- routes,
handler, slot model, watchdog, protocol -- is the production code path.

The process writes one JSON document with the loop-lag samples, handler
durations and process counters. `run.py` reads it after exit.

Never run this on a machine where input injection matters: it is only safe
because `ZYNK_PERF_STUB=1` makes the injection layer a counter. Without that
variable it exits non-zero.
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import platform
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tools.perf import guard, local, stub as stub_mod  # noqa: E402

READY_PREFIX = "PERF_READY "
FAIL_PREFIX = "PERF_FAIL "


# --------------------------------------------------------------------- process
class _FileTime(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class _MemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _cpu_seconds():
    """Total user+kernel CPU time of this process, in seconds."""
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            handle = kernel32.GetCurrentProcess()
            created, exited, kern, user = (_FileTime() for _ in range(4))
            kernel32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [
                ctypes.POINTER(_FileTime)
            ] * 4
            kernel32.GetProcessTimes.restype = ctypes.c_int
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(created), ctypes.byref(exited),
                ctypes.byref(kern), ctypes.byref(user),
            ):
                return None
            total = ((kern.dwHighDateTime << 32) | kern.dwLowDateTime) + (
                (user.dwHighDateTime << 32) | user.dwLowDateTime
            )
            return total / 1e7
        except Exception:
            return None
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF)
        return usage.ru_utime + usage.ru_stime
    except Exception:
        return None


def _memory():
    """(working set bytes, peak working set bytes) or (None, None)."""
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            handle = kernel32.GetCurrentProcess()
            counters = _MemoryCounters()
            counters.cb = ctypes.sizeof(_MemoryCounters)
            fn = None
            for dll_name, fn_name in (
                ("kernel32", "K32GetProcessMemoryInfo"),
                ("psapi", "GetProcessMemoryInfo"),
            ):
                try:
                    dll = getattr(ctypes.windll, dll_name)
                    fn = getattr(dll, fn_name)
                    break
                except AttributeError:
                    continue
            if fn is None:
                return None, None
            fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MemoryCounters), ctypes.c_uint32]
            fn.restype = ctypes.c_int
            if not fn(handle, ctypes.byref(counters), counters.cb):
                return None, None
            return counters.WorkingSetSize, counters.PeakWorkingSetSize
        except Exception:
            return None, None
    try:
        with open("/proc/self/statm", "r", encoding="ascii") as fh:
            pages = int(fh.read().split()[1])
        rss = pages * os.sysconf("SC_PAGE_SIZE")
        return rss, None
    except Exception:
        return None, None


# ----------------------------------------------------------------------- loop
_TIMER_PERIOD_HELD = False


def _timer_resolution_start(enabled=True):
    """Ask Windows for 1 ms sleeps.

    Without this the stall ticker cannot resolve anything finer than the
    default ~15.6 ms scheduler tick, which would make the p99 meaningless.
    The request is process-scoped but system-wide while held, so it is
    released on exit and reported in the results. Every scenario gets the same
    treatment, so the A/B comparison is unaffected either way.
    """
    global _TIMER_PERIOD_HELD
    if os.name != "nt" or not enabled:
        return None
    try:
        rc = ctypes.windll.winmm.timeBeginPeriod(1)
        _TIMER_PERIOD_HELD = rc == 0
        return rc
    except Exception:
        return -1


def _timer_resolution_stop():
    global _TIMER_PERIOD_HELD
    if not _TIMER_PERIOD_HELD:
        return
    try:
        ctypes.windll.winmm.timeEndPeriod(1)
    except Exception:
        pass
    _TIMER_PERIOD_HELD = False


async def _ticker(interval, out, thread_samples):
    """Scheduling lag of the server's own event loop.

    `lag` is how much later than requested the sleep woke up. The idle floor of
    that number is a property of the platform timer, not of Zynk, so the report
    always shows an idle run next to a loaded one.
    """
    count = 0
    while True:
        started = time.perf_counter()
        await asyncio.sleep(interval)
        ended = time.perf_counter()
        count += 1
        out.append((started, ended - started - interval))
        if count % 100 == 0:
            thread_samples.append(threading.active_count())


async def _serve(args):
    import server as zynk

    stub = stub_mod.install(zynk)
    if not stub.selftest_result["ok"]:
        print(FAIL_PREFIX + json.dumps(stub.selftest_result), flush=True)
        return 3

    started = await local.start_app(zynk, pin=args.pin, port=args.port)
    port = started["port"]
    tmp = started["tmpdir"]

    stalls = []
    thread_samples = [threading.active_count()]
    timer_rc = _timer_resolution_start(enabled=not args.no_timer_res)
    cpu0, mem0 = _cpu_seconds(), _memory()
    ready_at = time.perf_counter()

    print(
        READY_PREFIX
        + json.dumps(
            {
                "port": port,
                "pid": os.getpid(),
                "t_ready": ready_at,
                "perf_enabled": bool(zynk.PERF_ENABLED),
                "stub_ok": stub.selftest_result["ok"],
                "timer_resolution": timer_rc,
            }
        ),
        flush=True,
    )

    ticker = asyncio.create_task(_ticker(args.interval, stalls, thread_samples))
    try:
        await asyncio.sleep(args.duration)
    finally:
        ticker.cancel()
        try:
            await ticker
        except (asyncio.CancelledError, Exception):
            pass

    ended_at = time.perf_counter()
    cpu1, mem1 = _cpu_seconds(), _memory()

    # Let the last close frames land before the port disappears.
    await asyncio.sleep(args.linger)
    await started["runner"].cleanup()
    _timer_resolution_stop()

    elapsed = ended_at - ready_at
    cores = None
    if cpu0 is not None and cpu1 is not None and elapsed > 0:
        cores = (cpu1 - cpu0) / elapsed

    handlers = list(getattr(zynk, "PERF_SAMPLES", ()))
    payload = {
        "mode": "serve",
        "perf_enabled": bool(zynk.PERF_ENABLED),
        "port": port,
        "t_ready": ready_at,
        "t_end": ended_at,
        "elapsed": elapsed,
        "interval": args.interval,
        "timer_resolution": timer_rc,
        "stalls": stalls,
        "handlers": handlers,
        "threads": {
            "initial": thread_samples[0],
            "max": max(thread_samples),
            "samples": len(thread_samples),
        },
        "cpu": {"cores": cores, "seconds": None if cpu0 is None else cpu1 - cpu0},
        "memory": {
            "working_set_start": None if not mem0 else mem0[0],
            "working_set_end": None if not mem1 else mem1[0],
            "peak_working_set": None if not mem1 else mem1[1],
        },
        "stub": stub.proof(),
        "guard": guard.run(),
        "env": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "machine": platform.machine(),
            "executable": sys.executable,
            "perf_stub": os.environ.get(stub_mod.STUB_ENV),
            "server_sha": None,
            "tmpdir": tmp,
        },
        "phone_count_at_end": zynk.phone_count(),
        "slots_busy_at_end": sum(1 for s in zynk._SLOTS if s.ws is not None),
    }

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Zynk M1 test server (stubbed input)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--duration", type=float, default=20.0)
    ap.add_argument("--linger", type=float, default=0.5)
    ap.add_argument("--interval", type=float, default=0.001, help="stall ticker period, seconds")
    ap.add_argument("--pin", default="246810")
    ap.add_argument("--no-timer-res", action="store_true", help="do not raise the Windows timer resolution")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    if os.environ.get(stub_mod.STUB_ENV) != "1":
        print(
            FAIL_PREFIX
            + json.dumps({"error": f"{stub_mod.STUB_ENV}=1 is required"}),
            flush=True,
        )
        return 3

    try:
        return asyncio.run(_serve(args))
    except Exception as exc:  # surface the failure to run.py instead of a bare traceback
        import traceback

        traceback.print_exc()
        print(FAIL_PREFIX + json.dumps({"error": repr(exc)}), flush=True)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
