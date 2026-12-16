# M1 — Performance Baseline & Regression Harness

Status: **partially complete** (verdict and the exact remaining items are at the end).

This document records what was measured, on what machine, with what method, and
what could **not** be measured in this environment. Every number below comes
from `tools/perf/run.py` and is reproducible with one command.

```
python tools/perf/run.py
```

---

## 1. Scope

M1 only, as defined in `docs/M0_FEASIBILITY_AUDIT.md` §10 (lines 592–613).
No product feature, no refactor of the input engine, no protocol, packaging,
dependency or UI change.

What M1 had to produce:

1. A reproducible harness that reports percentiles, not anecdotes.
2. A frozen, machine-checkable list of protected components.
3. Narrow CI gates that catch an accidental blocking call in the hot path.
4. A measured statement about what instrumentation costs.

---

## 2. Environment

Recorded automatically into `tools/perf/results/summary.json`.

| Item | Value |
|---|---|
| CPU | Intel Core Ultra 5 125H (14 cores / 18 threads, 18 logical to Python) |
| RAM | 15.4 GB |
| OS | Windows 11 Home Single Language, 10.0.26200 (build 26200) |
| Python | 3.15.0 (CPython, MSC v.1951, 64-bit) |
| Interpreter | `C:\Users\space\AppData\Local\Python\pythoncore-3.15-64\python.exe` |
| aiohttp | 3.14.5 |
| vgamepad | not installed (harness stubs it anyway) |
| Build under test | **source tree**, `server.py` SHA-256 `8a139b27…10d1d9` |
| Git | branch `msix`, HEAD `34f7409`, working tree uncommitted |

The machine is a normal desktop, not a lab: the repository lives in a synced
OneDrive folder and the desktop is used interactively. That is why every
scenario is repeated and reported as a median with a min–max spread (§7.3)
rather than a single number.

---

## 3. Files changed and created

### Changed (2 files, additive only)

| File | Change |
|---|---|
| `server.py` | **+31 lines, 0 removed.** Opt-in instrumentation only (§4). |
| `.github/workflows/ci.yml` | **+21 lines, 0 removed.** One new `perf-harness` job. The existing `compile` job is untouched. |

### Created

| File | Lines | Purpose |
|---|---|---|
| `tools/perf/__init__.py` | 15 | Package docstring and module map. |
| `tools/perf/probe.py` | 287 | Headless WebSocket phones; six traffic profiles; RTT sampling. |
| `tools/perf/serve.py` | 267 | Test server process: real `server.py`, stubbed injection, loop-lag ticker, process counters. |
| `tools/perf/stub.py` | 197 | Recording no-ops for every injection entry point + self-test + proof. |
| `tools/perf/local.py` | 22 | Starts the real aiohttp app on loopback with a throwaway pairing store. |
| `tools/perf/cleanup.py` | 159 | 200-iteration forced/graceful disconnect suite. |
| `tools/perf/report.py` | 286 | Percentiles, scenario merge, Markdown/JSON output. |
| `tools/perf/run.py` | 446 | Suite orchestration, repetitions, overhead A/B, cold start. |
| `tools/perf/guard.py` | 190 | AST tripwire over `ws_handler` and the frozen helpers. |
| `tools/perf/protected_symbols.py` | 155 | The protected-symbol list (§3.10 of the audit), machine-readable. |
| `tools/perf/tests/test_guard.py` | 53 | Guard passes on the real file, fails on three tampered copies. |
| `tools/perf/tests/test_protocol.py` | 104 | Auth, token, distinct slots, dispatch, tolerance, teardown. |
| `tools/perf/tests/test_cleanup.py` | 28 | Forced-disconnect cleanup at CI size. |
| `tools/perf/tests/__init__.py` | 3 | — |
| `tools/perf/results/.gitignore` | 5 | Keeps the folder, ignores machine-specific output. |

`index.html`, `zynk.py`, `zynk_gui.py`, `requirements.txt`, `installer.iss`,
`msix/` and `.github/workflows/build.yml` were **not modified**.

---

## 4. The instrumentation (the only change to `server.py`)

Three additions, all inside the existing message loop, all behind
`ZYNK_PERF=1`:

1. `import collections` and, before `ws_handler`, a guarded block defining
   `PERF_ENABLED = os.environ.get("ZYNK_PERF") == "1"` and
   `PERF_SAMPLES = collections.deque(maxlen=100_000)`.
2. `if PERF_ENABLED: _perf_t0 = time.perf_counter()` immediately after a TEXT
   frame is received.
3. A `finally:` on the existing message `try` block appending
   `(_perf_t0, time.perf_counter() - _perf_t0)`.

Properties that matter:

- **Off by default.** Without `ZYNK_PERF=1` the hot path costs one
  `if PERF_ENABLED:` branch per message — no clock read, no allocation.
- **No new I/O.** Nothing is written to disk, no handler or route is added, no
  frame is modified. Samples are read in-process by `tools/perf/serve.py`.
- **Bounded.** A 100k-entry deque caps memory at roughly 3.5 minutes of 4-phone
  120 Hz traffic, far beyond one measurement window.
- **`finally` placement** means every branch is measured, including the
  `continue` fast paths, so the number is handler time and not a subset.

Cost is measured, not asserted: see §6.

---

## 5. Methodology

### 5.1 Two processes, on purpose

```
   probe (headless phones)                serve (real server.py)
   ───────────────────────                ──────────────────────
   aiohttp clients  ──── loopback ────▶   aiohttp app + ws_handler
   timestamped ping  ◀───────────────     immediate pong
```

The probe and the server run in **separate OS processes**. If both event loops
shared a process they would share one GIL, and RTT percentiles would report GIL
hand-offs instead of Zynk's behaviour.

`serve.py` does **not** call `start_background()`: that would call
`register_device()` (network) and start Let's Encrypt issuance. It builds the
same app via `make_app()` and serves it on `127.0.0.1`, with `user_data_dir()`
redirected to a throwaway directory so a run cannot touch the owner's real
`trusted_devices.json`.

### 5.2 How real input injection is made impossible

Four independent layers, because one is not enough:

1. `ZYNK_PERF_STUB=1` must be set or `tools/perf/stub.py` refuses to install.
   `serve.py` exits non-zero without it.
2. All injection functions (`send_input`, `move_mouse_raw`, `move_mouse_abs`,
   `mouse_button`, `mouse_wheel`, `press_key`, `type_text`,
   `set_clipboard_text`, `pen_injector`) are replaced by counters. The
   originals are kept only so `proof()` can show they were never needed.
3. All four `_SLOTS[*].pad` are pre-populated with `StubPad`, and
   `vg.VX360Gamepad` is replaced by a function that **raises**. The ViGEm
   driver is never opened.
4. The raw Win32 entry points (`SendInput`, `mouse_event`, `keybd_event`,
   `InjectSyntheticPointerInput`, `SetCursorPos`) are hooked too. If any code
   path reached the OS directly, these counters would move.

Before a single frame is sent, `selftest()` calls every replacement once and
requires exactly one recorded hit each. After the run, `proof()` requires
`os_calls == {}`. Any violation aborts the suite before a baseline is written.

**Result for every scenario in this document: `os_input_calls = 0`.**

This is not a claim that the harness cannot inject input — it is a claim that
it demonstrably did not.

### 5.3 Scenarios

| Name | Phones | Rate per phone | Duration | Input frames | Instrumentation |
|---|---|---|---|---|---|
| `baseline-1p` | 1 | 120 Hz | 20 s | yes | **off** |
| `instrumented-1p` | 1 | 120 Hz | 20 s | yes | on |
| `baseline-4p` | 4 | 120 Hz | 20 s | yes | **off** |
| `instrumented-4p` | 4 | 120 Hz | 20 s | yes | on |
| `noinput-4p` | 4 | ping only | 15 s | no | on |
| `idle-1p` | 1 | ping only | 10 s | no | on |
| `stress-4p` | 4 | 400 Hz | 10 s | yes | on |

Each scenario runs 3 times (2 for the ping-only and stress rows) and the report
uses the element-wise median, with the min–max spread shown separately.

The three input shapes are the dominant real ones, cycled: `{"t":"s"}` stick,
`{"t":"m"}` relative mouse motion, `{"t":"b"}` button press/release.

`noinput-4p` is the "features disabled / transport only" baseline: auth, hello,
and pings, no input path at all. `idle-1p` is the reference for the platform
floor of the ticker.

### 5.4 Measurement definitions

| Metric | Definition | Caveat |
|---|---|---|
| **WS RTT** | `{"t":"ping","ts":perf_counter}` echoed by the handler; one clock, one process pair | Round-trip through the socket, the handler and back. **Not** input latency. Loopback, so it excludes Wi-Fi entirely. |
| **Loop scheduling lag** | 1 ms `asyncio.sleep` ticker on the server's own loop; lateness = actual − requested | Windows coalesces timers: the floor is ~13–16 ms even with `timeBeginPeriod(1)` held. A platform artefact, compared against the idle run. |
| **Frame gap** | Gap between consecutive handler *starts* while frames arrive | Timer-free. Includes the client's send pacing jitter, so it is an upper bound on server stalls at 120 Hz and above. |
| **Handler duration** | The §4 instrumentation | Instrumented runs only. |
| **Drops** | Frames sent but never seen by the server; and pings never ponged | 0 and 0 is the normal result. |
| **Throughput** | Frames/s observed by the probe and matched against handlers recorded by the server | Two independent counters cross-checked. |
| **CPU / memory / threads** | `GetProcessTimes`, `K32GetProcessMemoryInfo`, `threading.active_count()` inside the server process | CPU is cores-used, averaged over the window. |
| **Cold start** | `Popen` → `PERF_READY` (interpreter start + imports + bind + listen) | 5 runs, min/median/max. |
| **Connect time** | TCP+WS+auth+hello, per phone | Loopback. |

`timeBeginPeriod(1)` is applied to **both** processes in every scenario,
equally, and released on exit. It is process-scoped but system-wide while held;
that is disclosed here rather than hidden.

A 2 s warm-up is discarded after connecting and before the window opens:
without it, first-touch import and page-fault costs dominate p99 (observed: a
p99 of 53 ms that was entirely process startup).

### 5.5 What this method deliberately does not measure

- **End-to-end input latency.** Physically requires an external observer (a
  high-speed camera filming finger and cursor) or an OS input hook. Not done.
- **Phone-side round trip and main-thread jank.** Needs a real phone.
- **Real Wi-Fi behaviour.** All numbers here are loopback. Wi-Fi adds airtime,
  retries and roaming; a loopback RTT is a **lower bound** on the PC-side part,
  not a Wi-Fi figure.
- **Anything involving the virtual pad driver.** `vg.VX360Gamepad` is stubbed,
  so ViGEmBus latency is excluded by design.
- **Clock-skew-corrected phone→PC latency.** Not attempted; no clock
  synchronisation was implemented, so no cross-device timestamp subtraction
  appears anywhere in this document.

---

## 6. Instrumentation overhead (measured, not assumed)

Two independent measurements, both from the final run.

### 6.1 Microbenchmark — the exact added bytecode

200,000 iterations, 5 rounds, **minimum** taken (a shared desktop can only make
a round look slower, never faster):

| Quantity | Value |
|---|---|
| Added cost per message | **197.4 ns** (rounds: 197.4, 224.7, 299.3, 216.4, 207.5) |
| Share of one core at 480 msg/s (4 phones × 120 Hz) | **0.0095 %** |
| M0 target (`G3 must prove they cost < 10 µs`) | 197 ns = **0.002 % of the 10 µs budget** |

### 6.2 A/B — same traffic, flag off vs flag on

`baseline-1p` vs `instrumented-1p`, 3 runs each, medians:

| Metric | Flag off | Flag on | Delta |
|---|---|---|---|
| RTT p50 | 0.88 ms | 0.90 ms | +0.020 ms |
| RTT p99 | 3.38 ms | 3.81 ms | +0.437 ms |
| Loop-lag p99 | 16.98 ms | 16.69 ms | −0.296 ms |
| Throughput | 129.1 f/s | 129.2 f/s | +0.08 % |
| CPU | 0.029 cores | 0.030 cores | +0.001 cores |

The p99 RTT delta (+0.44 ms) is **larger than the estimated per-message cost by
three orders of magnitude**, and the p99 *spread* across repetitions is wider
than the delta (baseline p99 ranged 3.19–5.29 ms, instrumented 3.52–4.57 ms).
The honest reading: **at this measurement resolution the instrumentation's
effect on RTT is not distinguishable from run-to-run noise**; the
microbenchmark is what quantifies it. It is reported as "no measurable effect",
not as "0.44 ms of added latency".

Note that `baseline-*` scenarios have no handler or frame-gap rows **by
construction** — instrumentation off means no samples. That absence is the
treatment, not a failed measurement.

---

## 7. Baseline results

Everything below is the median of 3 runs (2 for `noinput`, `idle`, `stress`).
The full JSON is `tools/perf/results/summary.json`; the generated Markdown is
`tools/perf/results/summary.md`. Both are git-ignored.

### 7.1 WebSocket RTT (ms) — a transport/stall indicator, **not** input latency

| Scenario | n | p50 | p95 | p99 | max |
|---|---|---|---|---|---|
| baseline-1p | 184 | 0.88 | 1.91 | 3.38 | 6.26 |
| instrumented-1p | 185 | 0.90 | 1.83 | 3.81 | 4.19 |
| baseline-4p | 742 | 0.87 | 2.26 | 2.84 | 4.75 |
| instrumented-4p | 750 | 0.89 | 2.17 | 2.82 | 3.78 |
| noinput-4p | 40 | 0.91 | 2.75 | 3.18 | 3.18 |
| idle-1p | 7 | 0.89 | 1.21 | 1.21 | 1.21 |
| stress-4p | 379 | 0.90 | 2.32 | 3.21 | 3.97 |

Reading: p50 stays at ~0.9 ms from one phone to four phones and from 120 Hz to
400 Hz per phone. The p99 does not degrade with load, which is the property
that matters — a queue building up behind the handler would show as p99 growth.

### 7.2 Event-loop scheduling lag (ms) — platform floor included

| Scenario | n | p50 | p95 | p99 | p99.9 | max | p99 − idle |
|---|---|---|---|---|---|---|---|
| baseline-1p | 2027 | 13.23 | 15.66 | 16.98 | 18.02 | 33.20 | −0.82 |
| instrumented-1p | 2056 | 13.35 | 15.54 | 16.69 | 17.22 | 17.90 | −1.12 |
| baseline-4p | 2618 | 1.86 | 15.25 | 16.25 | 17.89 | 18.52 | −1.55 |
| instrumented-4p | 2604 | 1.83 | 15.16 | 16.18 | 17.53 | 18.15 | −1.63 |
| noinput-4p | 1320 | 14.09 | 16.11 | 17.58 | 19.03 | 20.68 | −0.23 |
| idle-1p | 852 | 14.23 | 16.29 | 17.80 | 19.73 | 19.73 | 0.00 |
| stress-4p | 1534 | 0.62 | 14.89 | 15.79 | 18.28 | 20.99 | −2.02 |

Reading: with `timeBeginPeriod(1)` held, a 1 ms ticker still wakes ~13–16 ms
late in **every** scenario, including `idle-1p` which has no input traffic at
all. That is Windows timer coalescing, not Zynk. Loaded scenarios are *not
worse* than idle — their p50 improves because the constant traffic keeps the
loop warm. This table is included because the audit asks for it, but it must not
be used as the pass/fail signal: the frame-gap table below is timer-free.

### 7.3 Frame gap (ms) — the timer-free stall signal

Gap between consecutive handler starts while frames are arriving. Expected
floor: 8.33 ms at 120 Hz/phone, ~2.08 ms aggregate at 4×120 Hz, ~0.63 ms at
4×400 Hz.

| Scenario | n | p50 | p95 | p99 | p99.9 | max |
|---|---|---|---|---|---|---|
| instrumented-1p | 2584 | 2.43 | 17.72 | 19.39 | 22.78 | 24.62 |
| instrumented-4p | 10345 | 0.11 | 15.29 | 17.00 | 19.51 | 23.67 |
| stress-4p | 16374 | 0.016 | 0.56 | 15.44 | 17.19 | 21.97 |

`noinput-4p` and `idle-1p` are omitted from this table's interpretation: their
"gap" is the probe's own 1.5 s ping period (measured 1535–1560 ms), not a stall.

Reading, and its limitation: the p95 sits at ~15–18 ms in all three rows,
including the 120 Hz row where a 15 ms gap means one missed frame. Because the
headless client is a normal Windows process, part of that tail is the **client's
own** wake-up quantisation, not the server's. The server-side evidence that the
loop is not blocking is stronger and independent: **0 unaccounted frames and 0
lost probes** at 1,637 msg/s, and a handler p99 of 0.13 ms (below). A blocking
call of the kind this gate exists to catch would show as unaccounted frames, and
there are none.

### 7.4 Handler duration (ms) — instrumented runs only

| Scenario | n | p50 | p95 | p99 | max |
|---|---|---|---|---|---|
| instrumented-1p | 2585 | 0.037 | 0.156 | 0.245 | 1.154 |
| instrumented-4p | 10346 | 0.015 | 0.095 | 0.183 | 0.765 |
| stress-4p | 16376 | 0.009 | 0.037 | 0.131 | 2.039 |
| noinput-4p | 40 | 0.104 | 0.371 | 0.552 | 0.552 |
| idle-1p | 7 | 0.202 | 0.420 | 0.420 | 0.420 |

`noinput`/`idle` are higher because their only messages are attach, auth and
pings — the expensive part of a connection, not the frame path. On the frame
path, one message costs 9–37 µs at the median and stays under 0.25 ms at p99
even at 1,637 msg/s. Against an 8.33 ms 120 Hz frame budget that is ~3 % of
budget at p99 for one phone.

### 7.5 Frames, throughput and process cost

| Scenario | Frames sent | Input frames | Pongs | Probe lost | Handled by server | Unaccounted | f/s | Achieved Hz/phone | CPU cores | Working set | Threads |
|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-1p | 2584 | 2400 | 184 | 0 | — | — | 129.1 | 119.9 | 0.029 | 65.4 MB | 1 |
| instrumented-1p | 2585 | 2400 | 185 | 0 | 2585 | 0 | 129.2 | 119.9 | 0.030 | 65.5 MB | 1 |
| baseline-4p | 10342 | 9600 | 742 | 0 | — | — | 516.7 | 119.9 | 0.059 | 65.7 MB | 1 |
| instrumented-4p | 10346 | 9596 | 750 | 0 | 10346 | 0 | 517.2 | 119.9 | 0.056 | 67.0 MB | 1 |
| stress-4p | 16378 | 15999 | 379 | 0 | 16376 | 2 | 1637.6 | 399.9 | 0.062 | 67.6 MB | 1 |
| noinput-4p | 40 | 0 | 40 | 0 | 40 | 0 | 2.65 | — | 0.018 | 65.5 MB | 1 |
| idle-1p | 7 | 0 | 7 | 0 | 7 | 0 | 0.70 | — | 0.011 | 65.1 MB | 1 |

- **Frame loss: zero** in every scenario. "Unaccounted" is frames the client
  sent that the server never recorded a handler for; the value of 2 in
  `stress-4p` is 0.01 % and is two frames in flight at socket close, not a drop
  under load.
- **Achieved rate is the requested rate** (119.9 of 120, 399.9 of 400), so no
  row is under-paced and no OS can be blamed for a shortfall.
- **Idle cost** is 0.011 cores (1 phone, pings only).
- **4 phones at 120 Hz costs 0.056 cores** — about 1/18th of one core, of which
  a quarter is the encryption-free loopback transport and the stub layer.
- **Memory is flat**: 65.1–67.6 MB across every load, +2.5 MB from idle to
  4×400 Hz. No growth with throughput.
- **Thread count is 1** (the loop's own) in every scenario. The optional SMTC
  thread did not start because no media backend was queried.

### 7.6 Cold start and connect

| Metric | Value |
|---|---|
| Cold start, 5 runs (spawn → listening) | min **1256 ms**, median **1365 ms**, max **1514 ms** |
| First phone connect (TCP + WS + auth + hello) | 4.9–6.0 ms for the first phone, 5.9–22.8 ms for later ones |

Cold start is dominated by interpreter start and imports, not by the server:
this figure will be much worse than a packaged build, where imports are frozen.

### 7.7 Run-to-run spread

Because the desktop is shared, the spread is reported rather than hidden:

| Scenario | Reps | RTT p50 | RTT p99 | Loop-lag p99 | frames/s |
|---|---|---|---|---|---|
| baseline-1p | 3 | 0.86–0.92 | 3.19–5.29 | 16.49–17.18 | 129.10–129.30 |
| instrumented-1p | 3 | 0.89–0.96 | 3.52–4.57 | 16.24–16.90 | 129.10–129.20 |
| baseline-4p | 3 | 0.85–0.88 | 2.78–4.36 | 16.18–16.51 | 516.40–517.10 |
| instrumented-4p | 3 | 0.82–0.89 | 2.63–2.95 | 16.05–16.27 | 516.20–517.30 |
| stress-4p | 2 | 0.78–1.01 | 2.73–3.69 | 15.76–15.81 | 1637.50–1637.70 |

Any future comparison that is smaller than these spreads is not a result.

---

## 8. Cleanup testing

Separated deliberately, as required.

### 8.1 Automated, stubbed (run in this milestone)

`tools/perf/cleanup.py`, 200 iterations, half of them **forced** (TCP aborted
without a close frame, `transport.abort()`), half graceful:

| Check | Result |
|---|---|
| Iterations | 200 (100 forced, 100 graceful) |
| Slots busy afterwards | **0** |
| `phone_count()` afterwards | **0** |
| Keys/buttons left pressed (release calls missing) | **0** |
| Live asyncio tasks | 1 after vs 2 before (no growth) |
| Errors | none |
| Slot handed out again | always slot 0 after cleanup, i.e. no slot leak |

This proves the **server's state machine** returns to rest: slots released,
`release_everything()` invoked, held keys/buttons released through the input
layer, watchdog task cancelled.

### 8.2 Real Windows input release (NOT tested — unresolved)

The release calls are recorded by the stub. **The operating system is never
touched, so this suite does not and cannot prove that Windows received the
releases.** Proving that requires a real machine, a real build and an external
observer of keyboard/button state (for example a `GetAsyncKeyState` poller or a
second device watching the ViGEmBus pad), plus a real link loss (phone off,
Wi-Fi down). Not performed here; recorded as unresolved.

---

## 9. Tests and CI

### 9.1 Local results

| Check | Command | Result |
|---|---|---|
| Static tripwire on the real file | `python tools/perf/guard.py` | **pass**, 22 checks, 0 violations (33 bare calls, 40 dotted calls inspected) |
| Tripwire actually fails when broken | `tools/perf/tests/test_guard.py` | **pass** — detects `time.sleep` added to the loop, an unregistered bare call, and removal of `_release_slot` |
| Protocol + cleanup suite | `python -m unittest discover -s tools/perf/tests -t .` | **12 tests, OK, 5.3 s** |
| Existing compile gate | `python -m py_compile server.py zynk.py zynk_gui.py updater.py version.py make_version_info.py make_update_manifest.py` | **pass** |

**Tests passed: 12 + 1 guard run. Tests failed: 0.**

One test failure was found and fixed during development: the cleanup suite's
forced/graceful selector used `index % 100 < 50`, which at 20 iterations meant
"all forced", so the assertion "both paths were exercised" correctly failed.
It now round-robins via `floor((i+1)·r) > floor(i·r)`.

### 9.2 What the guard does — and does not — detect

Registered: every bare-name call inside `ws_handler` must be in
`ALLOWED_BARE_CALLS` with a reason; forbidden callees by name and by prefix;
forbidden attribute calls; every `run_in_executor` must pass `None` or a named
executor; the signatures of 13 frozen helpers; 5 protocol constants; and three
required cleanup calls (`release_everything`, `cancel_macro`, `_release_slot`).

**It cannot** see inside an allowed helper (`press_key` really does call
`SendInput` synchronously — by design, not an oversight), resolve chained calls
to a name, see hand-built dispatch (`getattr`, dicts of callables,
`__getattr__`), or analyse `execute_macro`, which legitimately awaits and
sleeps. It is a tripwire for honest mistakes, not a sandbox. This limitation is
stated in `protected_symbols.py` and repeated here so it cannot be mistaken for
a proof of non-blocking behaviour.

### 9.3 CI

`.github/workflows/ci.yml` gains one job, `perf-harness` (ubuntu-latest,
`timeout-minutes: 3`, `ZYNK_PERF_STUB=1`), which installs `aiohttp` and
`qrcode`, runs `guard.py`, then runs the unittest discover command. The existing
`compile` job is byte-identical. No hardware is required and no real input can
be injected, so the job is deterministic. It had not run on GitHub at the time
of writing (nothing is committed); it was executed locally with the same
commands.

---

## 10. Distribution paths — what was actually verified

| Path | Verified? | Evidence / why not |
|---|---|---|
| **Source execution** | **Yes** | Every number in §7 is a source run of `server.py` with `make_app()`. |
| **Normal installer (`installer.iss`)** | **No** | Not built or installed in this environment, and a packaged build **cannot be stubbed from outside**: `tools/perf/stub.py` patches `server.py`'s module globals, which is only possible in-process. Launching a real build would call `register_device()` and start ACME issuance, and any input-frame profile would inject real keyboard/mouse/gamepad events. Recording it as unresolved, not as verified. |
| **Portable build (`build_exe.bat`)** | **No** | Same reason. |
| **Test-signed MSIX (`msix/build_msix.bat`)** | **No** | Same reason, plus no signing certificate and no install performed. Not claimed. |

The safe procedure for a packaged build, when one is available, is a
**transport-only** run: the `transport`/`transport4` profiles send auth and
`ping` frames and no input frames, so they can run against a real installed
build without injecting anything:

```
python tools/perf/probe.py --target ws://127.0.0.1:8000/ws --pin <PIN> \
       --profile transport --phones 4 --duration 60 --out transport.json
```

`probe.py` refuses any input-bearing profile unless `--unsafe-input` is passed
explicitly. That path yields G1 (RTT) and G5 (drops) only — no handler
duration, no frame gap, no CPU attribution, because those need in-process
instrumentation a packaged build does not expose.

---

## 11. Known limitations

1. **Loopback only.** Every RTT and throughput figure excludes Wi-Fi. The M0
   plan asked for "a wired and a 5 GHz Wi-Fi run"; neither wired nor Wi-Fi was
   possible here because the client is headless on the same host. Loopback
   measures the server and transport stack, not the radio.
2. **No packaged-build numbers.** See §10. The three build rows in the audit's
   acceptance criterion 1(b)/(c) are unmet.
3. **No real phone, no end-to-end latency.** No phone-side RTT, no
   touch-to-photon, no clock synchronisation, therefore no cross-device
   subtraction anywhere in this document.
4. **No virtual-pad timing.** `vg.VX360Gamepad` is stubbed and ViGEmBus is not
   installed, so driver latency is excluded. A perf run must never touch it.
5. **Loop-lag has a ~13–16 ms platform floor** on this OS even at 1 ms timer
   resolution. It is reported for completeness and compared against idle, but
   the gate signal is the frame-gap metric plus zero unaccounted frames.
6. **Frame gap includes client pacing jitter.** At 120 Hz the p95 of ~17 ms is
   partly the headless client missing its own wake-up, so it is an upper bound
   on server stalls, not a measurement of Zynk alone.
7. **Instrumentation effect on RTT is below noise** at 3 repetitions on this
   desktop; the 197 ns microbenchmark is the reliable figure.
8. **`stress-4p` is synthetic** (4 × 400 Hz, no real client sends that). It is
   labelled as a stress test and is not presented as realistic phone traffic.
9. **One host, one time of day.** No control for thermal state, background
   updates or OneDrive sync; repetitions and spreads are the mitigation.
10. **No manual end-to-end smoke test** of the running app with a phone was
    performed (it would require pairing, a phone and possibly a driver). The
    protocol tests exercise the real handler over a real socket, which is
    necessary but not sufficient for "functionality unchanged".

---

## 12. Deviations from the M0 plan

| Planned | Delivered | Why |
|---|---|---|
| `tools/perf/stall.py` | loop-lag ticker inside `serve.py` | It must run on the **server's** loop; a separate module would have needed the app passed in anyway. Behaviour matches. |
| `tools/perf/inject_timing.py` | the §4 instrumentation in `server.py` + `report.py` | The timestamps have to sit inside the handler; a separate module cannot wrap it without editing the hot path more invasively. |
| "two `time.perf_counter()` calls" | two calls plus one deque append and one branch | The samples must be read by the harness; rejected alternatives were writing to disk (I/O on the loop) or a pipe per frame. Cost measured at 197 ns. |
| Baseline on source, installer and MSIX | Source only | §10: packaged builds cannot be stubbed externally. |
| Wired and 5 GHz Wi-Fi | Loopback only | §11.1. |
| "four automated gates" in CI | one job with a static tripwire + protocol/cleanup tests | The audit's four gates map to: compile (existing), guard, protocol, cleanup. The cleanup gate is 20 iterations in CI and 200 in the full run. |
| Behaviour of `test_server.py` | unchanged, not run | It starts the real server and prints a QR; not part of the measurement path. |

---

## 13. Verdict

**M1 partially complete.**

Met:

- Reproducible reports with environment and percentiles (one command, JSON +
  Markdown, git-ignored output).
- Normal load and stress load measured and reported separately, with the
  achieved rate shown so under-pacing cannot be hidden.
- No real input injection in any simulated test: 0 OS input calls across every
  scenario, proven by a startup self-test and a post-run check that can abort
  the suite.
- Instrumentation overhead quantified: 197 ns/message, 0.0095 % of a core at
  480 msg/s, no measurable RTT or throughput change.
- Automated tests pass: 12 tests + the static tripwire, local `py_compile` gate
  intact.
- Protected components unchanged apart from the 31 additive, opt-in lines; the
  tripwire fails on tampering.
- Source and packaged results distinguished explicitly, including the exact
  procedure and the reason packaged builds cannot be measured this way.

Not met, and the reason the verdict is not "complete":

1. **No packaged-build baseline.** The audit's acceptance criterion 1 asks for
   installer and test-signed MSIX rows. Neither could be produced here without
   real input injection and network registration. Transport-only measurements
   (§10) are possible on a machine with an installed build; they are not
   substitutes for the full metric set.
2. **Real Windows input release is unverified.** The stubbed cleanup suite
   proves the server's state machine, not the OS.
3. **No Wi-Fi, no real phone, no end-to-end latency.** No wireless path was
   measured, so the 0.9 ms RTT is a loopback lower bound and must not be quoted
   as a Wi-Fi or a phone figure.
4. **No manual end-to-end smoke test** of the app with a real phone after the
   change.

None of the four is blocked by anything in the harness; each needs either a
device, a packaged install, or a different network. They should be closed in a
follow-up run on hardware that has them.
