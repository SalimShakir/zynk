# Zynk M3.0 — Feature Plane Architecture Audit

**Status:** READ-ONLY audit. No source file was modified; this report is the only file written.
**Date:** 2026-12-16
**Builds on:** `docs/M0_FEASIBILITY_AUDIT.md` (§5 architecture, §7.3 controls, §9 feature matrix, §10 roadmap), `docs/M1_PERFORMANCE_BASELINE.md` (measured baseline), `docs/M2_5B_CORRECTIONS.md` (current pairing posture).

---

## 0. Summary

Zynk is currently a **single-purpose product with a single-purpose server**: one process, one
aiohttp event loop, one WebSocket protocol whose entire vocabulary exists to move *input* from a
phone to a PC. Everything the product does beyond that — Now Playing, brightness, the pairing QR,
certificate issuance, DNS registration — is a side effect bolted onto that loop.

Expanding it into an all-in-one control centre is **architecturally feasible without touching the
input engine**, but only if the feature plane is attached through exactly two additive seams and
is never allowed to become a second product sharing the first one's thread.

| Question | Answer |
|---|---|
| Can features ship without changing pairing/networking/DNS/certs? | **Yes.** The two hooks in §3.3 touch none of them. |
| Can features ship with no new dependencies? | **Yes.** Every first-wave feature is reachable through `ctypes` + `aiohttp`, both already required. |
| Does the input path need to change? | **No.** But the M1 guard must be extended first — see **R1** in §6. It does not currently catch the hook it is supposed to police. |
| Is the current architecture the right base? | **Yes.** M0 §5.4's Option A is confirmed by the measured baseline; the promotion trigger to Option B is restated in §3.2. |
| What is the single biggest risk? | **Not** latency or memory — it is that a feature subsystem becomes a *second* ungoverned control surface with the same authority the input path has today (M0 finding S5). |

**Recommendation:** adopt the in-process `features/` supervisor (M0 §5.5 layout, unchanged), land
the two hooks plus the guard extension in one milestone, and make **capability grants a
precondition of the first user-visible feature**, not a follow-up.

---

## 1. Scope and method

Read-only inspection of: `server.py` (3650 lines), `zynk_gui.py` (851), `zynk.py` (924),
`updater.py` (267), `index.html` (351 KB), `sw.js` (56), `manifest.json` (17),
`requirements.txt`, `zynk.spec`, `msix/AppxManifest.xml`, `tools/perf/guard.py`,
`tools/perf/protected_symbols.py`, `.github/workflows/ci.yml`, and the M0/M1/M2.5 audit documents.

One executable experiment was run, against a **copy** of `server.py` in the temp directory: the
M1 guard was pointed at a variant with `await FEATURES.dispatch(data)` added to the hot path, to
establish what the guard does and does not catch. The copy was deleted. No repository file was
modified and no server was started for this audit.

---

## 2. Current architecture

### 2.1 Process and thread model

**One process, two entry points.** `zynk.py:main()` (L867) picks:

- **GUI mode** → `zynk_gui.run()` (L899) → `server.start_background()` (L830) starts the aiohttp
  loop on a **background thread** (`zynk-server`, `server.py:3545`) and the Tk mainloop stays on
  the main thread. This is the shipped desktop/MSIX path.
- **Console mode** → `server.main()` (L896) → `asyncio.run(_serve_forever(...))` on the **main
  thread**. No Tk.

Either way there is exactly **one event loop**, and it is the loop that injects input.

Threads that exist today:

| Thread | Where | What it does | Blocking? |
|---|---|---|---|
| `zynk-server` | `server.py:3545` | The aiohttp loop (GUI mode) | — |
| `zynk-smtc` | `server.py:1606` | WinRT SMTC / Now Playing, own event loop | Yes, but off-loop |
| `zynk-device-reg` | `server.py:328` | POSTs the device IP to the DNS worker | Yes, off-loop |
| `zynk-acme` | `server.py:526` | ACME certificate issuance | Yes, off-loop |
| `zynk-tsdns` | `server.py:3282` | Tailscale MagicDNS name discovery | Yes, off-loop |
| *(unnamed)* | `server.py:3639` | PIN rotation → QR refresh (console only) | Yes, off-loop |
| default executor | `asyncio` | `host_guard` allowlist read, brightness, clipboard, `type_text` | Yes, off-loop |

**The pattern is already correct.** Every blocking operation already lives off the event loop, and
`_NowPlaying` (`server.py:1575`) is a complete, working template for exactly the shape the feature
plane needs: a dedicated daemon thread with its own event loop, a cached snapshot, and per-client
queues the server loop only ever touches with `put_nowait`.

### 2.2 The real-time input path (frozen)

`ws_handler` (`server.py:2652`) is the single function every frame passes through. Its structure:

```
auth (query or first frame)  → slot acquire → media_q + media_pump task
  → async for msg in ws:  → json.loads → if/elif dispatch chain (L2846–3068)
    → finally: release_everything / cancel_macro / _release_slot
```

Protections already in place:

- **Watchdog**: no data for 5 s → release all held inputs (`WATCHDOG_TIMEOUT`, L2614).
- **Cleanup in `finally`**: `release_everything()`, `cancel_macro()`, `_release_slot()`
  (L3086–3088) — enforced by the guard's `REQUIRED_HOT_PATH_CALLS`.
- **Paused / co-op gates**: `if paused: continue` (L2916) and the co-op type blocklist (L2919)
  run *before* most of the dispatch chain, so a co-op pad cannot send keyboard/mouse.
- **Off-loop blocking work**: `run_in_executor(None, ...)` for brightness (L2911), text (L3042),
  clipboard (L3054), `sys_state_snapshot` (L2901).
- **Bounded media queue**: `asyncio.Queue(maxsize=4)` (L2830) + a dedicated `_media_pump`
  (L2833), so a media burst never blocks the input loop.

### 2.3 HTTP surface

`make_app()` (`server.py:3286`) is small and deliberate — nine routes:

```
/  /index.html  /manifest.json  /ws  /qr.png  /qr  /jsqr.min.js  /sw.js  /icons/*
```

Every request passes `host_guard` (L2420), which evaluates the Host allowlist in the executor.
`/qr` and `/qr.png` are additionally restricted to loopback (`is_local_client`, L2491/L2517) —
fixed by M2.5B. **There is no REST API.** The PWA makes **zero `fetch()` calls**; every byte of
server data arrives over the WebSocket. This is an asset: there is no second, weaker auth path to
secure.

### 2.4 WebSocket protocol

**Client → server** (22 types): `ping`, `cfg`, `p`, `r`, `sys`, `sysbright`, `macro`, `m`, `s`,
`rs`, `b`, `ax`, `mb`, `mouse_down`, `mouse_up`, `double_click`, `pen`, `w`, `key`, `combo`, `txt`,
`clip`, `k`.

**Server → client** (8 types): `auth`, `hello`, `pong`, `rumble`, `clip_ack`, `sysack`, `sysstate`,
`media`.

The split is already clean and is the template the feature plane should copy:

- **Hot/continuous** (`m`, `s`, `rs`, `ax`, `pen`, `w`, `b`, `key`): high frequency, coalesced
  client-side, dropped client-side when the socket buffer backs up (`isDroppable`, `index.html:2128`).
- **Slow/rare** (`sys`, `sysbright`, `clip`, `macro`, `txt`): request/response, executor-backed.

`sys`/`sysbright` (L2884–2914) is the **existing precedent for a system capability**: it is
explicitly allowed to run while input is paused, refused for co-op pads (L2894), executed in the
executor, and answered with a typed `sysack`. A feature plane should look exactly like this.

### 2.5 State and storage

| Store | Location | Contents |
|---|---|---|
| Trusted devices | `%LOCALAPPDATA%\Zynk\trusted_devices.json` | 16 max, token → `{created, last_seen}` (`server.py:549-598`) |
| Allowed hostnames | `%LOCALAPPDATA%\Zynk\allowed_hosts.json` | Exact-name set (M2.5B) |
| Certificates | `%LOCALAPPDATA%\Zynk\certs\` | Per-user TLS, git-ignored |
| PWA settings | `localStorage` | `gp2_settings`, `gp2_layouts`, `gp2_mode`, `gp2_profiles`, `zynk_token`, `zynkHudCollapsed` |
| PWA session | `sessionStorage` | `zynkAlive`, `zynkPin`, `zynkRemoteIp` |

Note: the PWA has **no schema version** on `gp2_settings` — `merge()` (`index.html:1744`) merges
over defaults and tolerates unknown keys. A feature plane must not assume a versioned schema
exists on the phone.

### 2.6 GUI (Tk)

`ZynkApp` (`zynk_gui.py:139`) is a single window: brand row, status pill, QR card, PIN, address
labels, the "ALLOWED HOSTNAMES" block (L259), and (MSIX only) the ViGEmBus banner.

Two patterns to reuse:

- **Polling into the UI thread**: `after(700, self._poll_status)` (L541) — Tk timers, no threads.
- **Thread → UI queue**: `_post(func)` / `_drain_events` (L560/L564) — a `queue.Queue` drained on
  the Tk thread. This is how a background feature thread reports to the GUI without touching Tk
  from another thread.

### 2.7 PWA

`index.html` is a **single 351 KB file**: one inline `<style>` block (L16–1375) and one inline
`<script>` block (L1733–6072), plus a dynamically loaded `/jsqr.min.js` for the QR fallback
(L5803). There is **no bundler, no module system, no `fetch()`**.

It is nonetheless already built on **declarative registries**, which is the most important fact for
M3:

- `ACTIONS`/`GROUPS`/`defA()` (L1876–1912) — an action registry, interpreted by `doPress()` /
  `doRelease()` (L2543) and `radialTrigger()` (L5641).
- `SCHEMA` (L4598–4691) + `buildRow()` (L5217) — a declarative settings schema with row types
  `toggle | seg | slider | select | btn | swatch`.
- `LAY` + `renderEls()` (L2705) with `buildBtn` / `buildSlide` / `buildStick` / `buildDpad`
  (L2727–2917) — a widget type registry with per-type builders.

**A widget system already exists.** M8a does not need to invent one; it needs to generalise these
three.

Service worker (`sw.js`): cache `zynk-v2` (L6), 8-entry `SHELL` list (L7), stale-while-revalidate
for same-origin GET (L42–54), explicit bypass for `/ws` and `/qr` (L39–40), **no push and no
background sync**. Manifest: `display: fullscreen`, `orientation: landscape`, no `display_override`,
no `launch_handler`, no `shortcuts`, no `share_target`, no `permissions`.

### 2.8 Background-task precedents already in the codebase

These are the templates a feature plane should copy rather than reinvent:

| Precedent | Location | Why it is the right shape |
|---|---|---|
| `_NowPlaying` | `server.py:1575` | Own thread + own event loop; cached snapshot; per-client bounded queues; server loop only does `dict` copy / `set.add` / `put_nowait` |
| `MEDIA.attach/detach` | `server.py:1610/1620` | Subscribe/unsubscribe a client's queue without touching the loop's blocking paths |
| `sys_state_snapshot` | `server.py:1493` | One blocking probe → one cached dict; returns `None` for "unavailable" instead of raising |
| `sys_brightness_state` | `server.py:1371` | WMI via `ctypes` with a `_wmi_*` helper layer and a graceful "no such display" answer |
| `_device_reg` | `server.py:292` | Fire-and-forget background work that never blocks a request |
| `updater.py` | `updater.py:108/214` | Download → atomic replace → launch installer, off the loop |

---

## 3. Recommended design

### 3.1 Shape: one supervisor, many services, one bus

Adopt **M0 §5.4 Option A** unchanged. One process, one event loop, one new supervisor, one new
**dedicated** thread pool, zero new work in the input loop.

```
features/
  __init__.py       supervisor: start/stop, registry, capability checks
  bus.py            snapshot store + bounded per-client queues + drop-oldest
  registry.py       ACTION registry: id → handler, risk, args schema, timeout
  capabilities.py   per-device grants, persisted, default-deny
  approvals.py      single-use nonce + expiry for destructive actions
  audit.py          append-only JSONL audit log (own thread, bounded)
  errors.py         feature failure isolation
  sysinfo.py        CPU/RAM/disk/net via ctypes/PDH, 1 s, own thread
  gpu.py            NVML/D3DKMT probes, optional, degrade to "unavailable"
  audio.py  windows.py  processes.py  power.py
  notifications.py  automations.py
  integrations/     obs.py  homeassistant.py  webhooks.py
```

Each subsystem declares `start()` / `stop()`, an interval class, a bounded output queue, and a
`snapshot()` that only reads cached values. **A feature never polls on the request path.**

### 3.2 Why not Option B (separate process)

M0 §5.4 already decided this; the M1 measurements reinforce it. Four phones at 120 Hz cost
**0.056 cores** and 4×400 Hz costs **0.062 cores** — the loop is essentially idle, so there is no
CPU pressure to relieve. A second process would cost a second interpreter (~40–80 MB), a
second signing target, a manifest change, and a new authenticated loopback listener, to solve a
crash-isolation problem the first three milestones do not have.

**Promotion trigger to Option B** (restated from M0 §5.4, to be re-checked at each milestone):
a native crash or hang in feature code attributable to a shipped integration; G3 failing at
p99.9 > 5 ms attributable to features; a feature that must run elevated while input must not; or
a mandatory SDK that blocks longer than 50 ms.

### 3.3 The two additive hooks in `server.py`

These are the **only** changes to the product code. Everything else lives in `features/`.

**Hook 1 — the dispatch tail.** One call at the end of the `if/elif` chain, after every known
type has had its chance, so an unknown `t` falls through to it:

```python
# server.py, inside ws_handler, after the final `elif t == "k"` branch (~L3068)
                else:
                    await FEATURES.dispatch(data)
```

Properties that must hold:

- `FEATURES.dispatch` **must not block**. It may only look up a handler in a dict and enqueue.
  Every actual call runs on the feature executor.
- It **must not raise**. A malformed or unknown frame must be ignored exactly as today.
- It **must not change the shape of the existing chain.** The `else:` is appended; no existing
  branch moves.

**Hook 2 — the per-connection feature pump.** A clone of the media pattern (L2830–2837):

```python
feat_q = asyncio.Queue(maxsize=8)
FEATURES.attach(feat_q)
feat_pump = asyncio.create_task(_feature_pump())   # awaits feat_q.get(), ws.send_str(...)
```

with `FEATURES.detach(feat_q)` and `feat_pump.cancel()` added to the existing `finally` block
(L3080–3084) so a disconnecting phone cannot leak a queue or a task.

**These two hooks touch none of:** pairing, the PIN, device tokens, Host/Origin validation, the
DNS worker, certificate issuance, TLS, or the input injection functions.

### 3.4 Typed actions and capability-based security

**No arbitrary shell execution.** This is the single most important rule for the whole M4+ surface
(M0 §7.3 item 2). Concretely:

**Action registry** (`features/registry.py`). A phone sends `{"t": "act", "id": "<action-id>",
"args": {...}}`. The id is looked up in a **static dict**; an unknown id is refused and audited.

```python
ACTION = {
    "power.shutdown": Action(handler=..., cap="power", risky=True,
                             args={"delay_s": (int, 0, 60)}, timeout=2.0),
    "sys.brightness": Action(handler=..., cap="monitor",
                             args={"pct": (int, 0, 100)}, timeout=2.0),
}
```

Rules:

- **No shell.** No action handler ever passes a phone-supplied string to `subprocess`, `shell=True`,
  `eval`, `exec`, or `os.system`. The registry maps an id to a **Python callable**; the phone
  never names a program.
- **Typed, bounded args.** Every argument is validated against a declared `(type, min, max)` tuple
  *before* the handler runs. No free-form dicts, no unbounded strings, no paths chosen by the phone.
- **Fixed timeout** per action; a slow handler is abandoned, not allowed to block the executor
  forever.
- **Unknown id → refuse + audit**, never an exception reaching the loop.

**Capability grants** (`features/capabilities.py`). Per-device, default-deny:

| Capability | Grants | Default |
|---|---|---|
| `input` | the existing input message set | **on** (legacy behaviour) |
| `monitor` | CPU/RAM/disk/net/GPU snapshots | off |
| `pc` | window list/focus, process list | off |
| `audio` | devices, per-app mixer, mic | off |
| `power` | lock/sleep/restart/shutdown | off |
| `automation` | create/edit rules | off |
| `notify` | PC→phone notification mirroring | off |
| `devactivity` | developer activity events (sessions, projects, progress) | off |

`notify` and `devactivity` are deliberately separate. `notify` mirrors operating system
notifications; `devactivity` carries *developer* content — session titles, project paths and
error summaries. A phone trusted with the first has not been trusted with the second.

Grants are stored per device id (the `trusted_devices.json` key) and are changed **on the PC**
(the Tk window), never from the phone. M0 §7.3 requires confirmation on the PC for `power` and
`processes`; that is the right call and should be kept.

**Approval nonces** (`features/approvals.py`). Destructive actions are two-step:

1. Phone requests `power.shutdown` → server replies with a **single-use nonce**, valid 6 s.
2. Phone confirms with the nonce → server executes.

A minimum 1.5 s arm delay before a nonce becomes usable prevents a double-tap from confirming, and
a 64-pending-nonce cap prevents a nonce pile-up. This is the PhoneBox `PowerConfirmations` shape
(M0 §7.3 item 3).

**Audit log** (`features/audit.py`). Append-only JSONL at `%LOCALAPPDATA%\Zynk\audit.log`, written
on its own thread: device id, action id, result, duration, timestamp. No notification content, no
tokens, no clipboard text. This closes M0 finding S6 for the new surface.

**Reuse, don't reinvent.** The existing precedents cover most of this already: device tokens
(`issue_device_token`/`check_device_token`, L571/L586), the 16-device cap (L540), the PIN throttle
and 5-minute TTL (L2084, L2199–2207), `host_guard` (L2420), `origin_allowed` (L2396), and the
executor-offload discipline.

### 3.5 Feature bus

`features/bus.py` is a **read-only** view of cached snapshots for phones:

- One snapshot dict per subsystem, replaced atomically; readers never see a partial update.
- A **version counter** per snapshot so a phone can tell "changed" from "same" without diffing.
- **Drop-oldest** bounded queues per client (the `MEDIA` pattern, L1610).
- **A phone may only read channels it has the capability for.** The bus carries no secret and no
  unrestricted channel. *(M5-P0: implemented.)* Each connection carries the **device id** it
  belongs to, and a publish may name the capability it is gated on: the frame then reaches only
  the connections whose device holds that grant, and the cached value of that channel is only
  readable by a device that holds it. The gate is checked at delivery time, so a grant the owner
  revokes stops the next event, and the bus **fails closed** — a connection with no device id, or
  a bus with no authorizer, receives nothing gated.

The phone already has a working precedent for consuming pushed state: the `media` frame and the
`sysstate`/`sysack` pair. A feature frame should look like `{"t": "feat", "k": "<channel>",
"v": {...}, "n": <version>}`.

### 3.6 GUI and PWA surfaces

**PC (Tk).** Add one card to `ZynkApp._build_ui` (L196) for capabilities, following the
"ALLOWED HOSTNAMES" block (L259) exactly: a list of capabilities with checkboxes, and any
confirmation dialog for `power`/`processes`. Background feature threads report through the
existing `_post`/`_drain_events` queue (L560/L564) — never Tk calls from another thread.

**Phone.** Reuse the System panel's structure (`index.html:1594–1636`) for a first monitoring
panel: an overlay + sheet + a poll/refresh, driven by the same `sys`-style request/response
pattern. Widgets should extend the **existing** `LAY`/`renderEls()`/`buildRow()` registries
rather than introduce a parallel widget system (M8a).

**Service worker.** Any new JS file must be added to `sw.js`'s `SHELL` list (L7) **and** the
cache name bumped (`zynk-v2` → `zynk-v3`), or phones will keep serving the old shell. Since
`index.html` is served `no-store` (L2479) but the SW caches it, **the SW cache version is the
real update mechanism** — a bump is mandatory for every PWA-visible change.

### 3.7 Sources

`features/sources/` holds the things Zynk *watches*. A source observes an external tool and turns
what it sees into feature events; it never writes to the tool it watches.

The contract every source keeps:

- **Read-only.** A source sees that a tool is asking for permission. It cannot answer, approve or
  change anything. Putting Zynk in another agent's control loop is a separate milestone.
- **Dormant by default.** A source runs only while a connected phone holds the capability that asks
  for its events. With nobody waiting there is no thread and no connection.
- **Event-driven.** A source learns from a push — a stream, not a poll. No timer asks "has anything
  changed?".
- **Quiet about content.** A source reports the *shape* of what happened — an id, a kind, a project
  name — and never the content that came with it.
- **Local only.** A source that talks to a local service refuses any address that is not loopback,
  so a tampered discovery file cannot point Zynk at somebody else's machine.

**M5-P1: the OpenCode source** (`features/sources/opencode.py`) is the first one. It discovers the
local OpenCode service through its registration file (`$XDG_STATE_HOME/opencode/service.json`),
reads the URL and the password from it, and subscribes to `GET /api/event` with a fixed allowlist of
the event types that describe activity. The password stays in memory. The project is published as a
*basename*, never a path; session titles, prompts, error messages and provider response bodies are
never read, let alone published. Events travel on `dev.activity`, gated on `devactivity`.

---

## 4. Performance and resource budget

### 4.1 The measured baseline (from M1)

| Metric | Value |
|---|---|
| Handler duration p99 (1 phone) | 0.245 ms |
| Handler duration p99 (4 phones) | 0.183 ms |
| Handler duration p99 (4×400 Hz) | 0.131 ms |
| CPU, 4 phones @120 Hz | 0.056 cores |
| CPU, idle | 0.011 cores |
| Working set | 65.1–67.6 MB (flat) |
| Thread count in the harness | 1 |
| Cold start (spawn → listening) | median 1365 ms |
| Run-to-run spread (RTT p50) | 0.86–0.92 ms |

**Any future comparison smaller than these spreads is not a result** (M1 §7.7). A feature-plane
measurement must therefore use the same `tools/perf/run.py` harness, the same median-of-3 method,
and the same stubbed-input safety, and must compare against a **same-code control run** — exactly
as M2.5B did.

### 4.2 Budget for the feature plane

| Item | Budget | Rationale |
|---|---|---|
| Supervisor overhead (0 features enabled) | ≤ 1 extra thread, ≤ 10 MB, zero measurable change to G1–G8 | M0 M2 acceptance #4 |
| Wake-ups | exactly one additional 1 Hz timer for the supervisor tick | M0 M2 acceptance |
| Per-subsystem | its own thread, declared interval, cached snapshot | `_NowPlaying` pattern |
| Fan-out | one `call_soon_threadsafe` wake-up per delivered frame | bounded by the queue |
| Blocking calls | **dedicated** executor, never the default pool, never the loop | the default pool already carries brightness/text/clipboard; M0 §4.1 risk 2 |
| Phone-side | ≤ 1 rAF loop for the whole dashboard; offscreen widgets suspended | M0 §4.1 risk 3 |
| `index.html` growth | G11: ≤ +150 ms parse/exec on a mid-range phone | M0 §4.3 |

**The honest statement is "bounded and measured", never "zero impact"** (M0 §4.2). One extra OS
thread per subsystem, one `call_soon_threadsafe` per delivered event, shared GIL time for
Python-level work, and one extra bounded queue are all real costs. The gates prove they are
acceptable; they do not make them zero.

### 4.3 The measurement plan

Reuse `tools/perf/run.py` unchanged. Add **two** scenarios:

- `features-idle-1p` — supervisor running, **zero** features enabled → must match `idle-1p`.
- `features-on-4p` — supervisor + all enabled features, 4 phones at 120 Hz → must match
  `baseline-4p` within the run-to-run spread.

A features-on run that shows G2/G3 drift, or that cannot be reproduced against a same-code
control, is a failed milestone, not a finding to be explained away.

---

## 5. Windows and Store compatibility

### 5.1 What already works

The MSIX package declares `runFullTrust` only (`msix/AppxManifest.xml:45–48`), one `Application`,
x64, `Windows.Desktop` 10.0.17763–10.0.26100. It therefore runs **outside the AppContainer** with
the same Win32/COM/WMI reach as the desktop build (M0 §6.2). Concretely, for the first wave of
features:

- `ctypes` → `GetSystemTimes`, `GlobalMemoryStatusEx`, `GetDiskFreeSpaceEx`, `GetIfTable2` — no
  admin, no new capability declaration, no new dependency.
- Core Audio (`IAudioSessionManager2`, `IMMDeviceEnumerator`), `EnumWindows`, Toolhelp32 — all
  reachable under `runFullTrust` without elevation.
- `LockWorkStation` / `SetSuspendState` / `InitiateSystemShutdownEx` — `SE_SHUTDOWN_NAME` is
  granted to `Users` by default; no admin needed.

**No manifest change is required for M3/M4.** That is the single strongest argument for Option A.

### 5.2 The one hard platform split

**PC → phone notification mirroring is not equally available.** `UserNotificationListener` needs
package identity plus user consent; the unpackaged/portable build cannot support it (M0 §6.2,
row "PC → phone notification capture"). This must ship as **packaged-only, feature-detected**, with
the portable build reporting "unavailable" — never as a broken control.

### 5.3 What to exclude

- **Temperatures.** Real coverage needs a kernel driver (LibreHardwareMonitor/WinRing0) + admin.
  Deferred to external tools (M0 §9 row 3).
- **Elevation.** No feature may require elevation to *start* or to serve its default path
  (M0 §6.4). Elevation stays confined to the existing firewall fixer and the ViGEmBus driver
  install — both user-initiated with a visible consequence.

### 5.4 Packaging impact of a new `features/` package

`zynk.spec` lists `hiddenimports` explicitly (L23–43) and `datas` for static files (L13–21). A new
`features/` package must be added to `hiddenimports`, and any new front-end asset to `datas` — in
**both** `zynk.spec` and `zynk_portable.spec`, plus the MSIX staging script. This is a small,
mechanical change but it **must not be missed**: a packaged build that silently omits a submodule
fails at runtime, not at build time, and the Store build is not built by CI (M0 §6.3 item 3).

---

## 6. Risks

| # | Risk | Severity | Mitigation |
|---|---|---|---|
| **R1** | **The M1 guard does not catch the feature hook.** Verified experimentally: `await FEATURES.dispatch(data)` added to `ws_handler` still reports `RESULT: hot path unchanged` (22 checks). `ALLOWED_BARE_CALLS` governs **bare-name calls only**; dotted calls are checked solely against the forbidden lists, and `FEATURES.dispatch` is neither forbidden nor attribute-banned. | **High** | **Extend the guard before landing the hooks.** Add an explicit allowlist of permitted *dotted* calls in the hot path, and require `FEATURES.dispatch` to be registered with a note. Until then the tripwire is decorative for exactly the change M3 introduces. |
| **R2** | **A second ungoverned control surface.** Today a paired phone has unlimited input authority (M0 S5). Adding power/process/mixer actions without capability grants converts a gamepad utility into a remote-administration tool. | **High** | Capability grants and approval nonces ship **with** the first user-visible feature, not after. Default-deny; PC-side confirmation for `power`/`processes`. |
| **R3** | **The default executor is already contended.** Brightness, `type_text`, clipboard and the `host_guard` allowlist read all use `run_in_executor(None, ...)`. A 1 Hz WMI monitor on the default pool starves those (M0 §4.1 risk 2). | **High** | A **dedicated** feature executor. Never the default pool. |
| **R4** | **Feature code crashes the product.** `features/` runs in the input process; an unhandled exception in a feature thread or in the dispatch tail could take down the server. | **High** | The dispatch tail must never raise; wrap feature calls; one feature failing must not stop the others or the input path (M0 M2 acceptance #3). |
| **R5** | **SW cache staleness.** The service worker is cache-first; the cache name is a literal (`zynk-v2`). A new front-end file without a `SHELL` entry + cache bump means phones never receive it. | Medium | Bump the cache name and extend `SHELL` in the same commit as any PWA change. The server already serves `index.html`/`sw.js` `no-store`; the SW is the effective update channel, so this is a PWA-release checklist item. |
| **R6** | **Phone-side growth.** `index.html` is 351 KB in one inline script with no module boundary; every feature adds to it, and `/` is `no-store` while the SW caches it. | Medium | Put feature front-end in a **second JS file** (M0 §5.5), not more lines in `index.html`. Watch G11. |
| **R7** | **Packaged-build divergence.** New `features/` submodules must be added to both spec files and the MSIX staging; the Store build is not built by CI. | Medium | Add the submodules to `hiddenimports`/`datas` explicitly; add a packaging smoke test. |
| **R8** | **Notification content is sensitive.** It routinely contains 2FA codes, names and addresses. | Medium | Never send to a device without the `notify` grant; redact by default; never write notification content to the audit log or to disk. |
| **R9** | **Unbounded fan-out.** A per-phone coroutine per widget scales phones × widgets (M0 §4.1 risk 3). | Medium | One shared feature pump per connection, bounded queue, drop-oldest, a hard cap on live widgets per page. |
| **R10** | **Measurement discipline erodes.** M1 warns that a comparison smaller than the run-to-run spread is not a result. | Medium | Every milestone reuses `tools/perf/run.py` with a same-code control run, as M2.5B did. |

---

## 7. Phased implementation plan

Each phase is independently shippable and independently revertible. **No phase changes the input
engine, pairing, networking, DNS or certificates**, and no phase adds a dependency.

### Phase 0 — M3.0: guard extension *(this report's only code change, in a later milestone)*

Extend `tools/perf/guard.py` / `protected_symbols.py` to cover dotted calls in the hot path and to
require the feature hook to be registered (R1). Add the two-hook shape as a *known* allowlisted
entry with a comment. **No product behaviour changes.**

**Acceptance:** the guard fails when an unregistered dotted call is added to `ws_handler`; the
existing 22 checks still pass; CI green.

### Phase 1 — M2: feature-service foundation *(no user-visible feature)*

The supervisor, the bus, the snapshot cache, the per-connection feature pump, and the two hooks.
No feature is enabled.

- **New modules:** `features/{__init__,bus,errors}.py`.
- **Dependencies:** none.
- **Performance:** zero measurable change to G1–G8 with the supervisor running and zero features
  enabled; one additional 1 Hz wake-up; ≤ 1 thread, ≤ 10 MB.
- **Store:** no packaging change beyond adding `features` to `hiddenimports`; verify the feature
  loop starts and stops cleanly in the packaged app and `stop_background` still returns < 5 s.

**Acceptance:** (1) feature frames arrive on a second per-connection queue; input frames keep
their order and latency; (2) a feature raising 1000×/s does not affect G1/G3; (3) killing a
subsystem leaves input fully functional; (4) G9 shows ≤ 1 thread and ≤ 10 MB.

### Phase 2 — M2.5: capability model, registry, approvals, audit

`features/{registry,capabilities,approvals,audit}.py`, plus the Tk grants card.

- **Dependencies:** none (DPAPI via `ctypes` `crypt32` if secrets are needed).
- **Security:** this phase *is* the security work. Default-deny; PC-side confirmation for
  `power`/`processes`; nonces single-use with 6 s expiry; audit written off-loop.
- **Existing posture to preserve:** M2.5A/B already fixed S1/S2/S3/S8 (Host allowlist, PIN
  throttle + 5-minute TTL, Origin/`Sec-Fetch-Site`, executor-offloaded allowlist) and M2.5B fixed
  the hostname wildcard. **Do not regress those.**

**Acceptance:** a freshly paired device can only send the existing input set; an unregistered
action id is refused and audited with no exception reaching the loop; a power-style action without
a valid nonce is refused; `audit.log` contains device id, action, result and duration for every
non-input action.

### Phase 3 — M3: monitoring and the first dashboard

`features/sysinfo.py` (CPU/RAM/disk/net at 1 Hz via `ctypes`/PDH) and optional `features/gpu.py`;
one new phone panel; `sw.js` cache bump.

- **Dependencies:** none — `ctypes` only. **Do not add `psutil`** unless the ctypes path proves
  insufficient; if it is added, it must be pinned and added to both spec files.
- **Security:** gated behind the `monitor` capability, off by default.
- **Performance:** 1 Hz, own thread, cached snapshot; the phone gets a frame only when a value
  changes beyond a deadband, plus a 5 s keepalive. **Never compute disk/network deltas on the
  loop.**
- **Store:** pure Win32/PDH; verify PDH counters are readable from the packaged process.

**Acceptance:** G2/G3 unchanged vs the Phase-1 baseline; four phones on the dashboard add ≤ 1 %
CPU; a missing GPU/PDH counter yields "unavailable" and no error; the SW cache version is bumped
so phones actually update.

### Phase 4 — M4: PC controls

`features/{audio,windows,processes,power}.py` and `integrations/obs.py` — all as registry actions.

- **Dependencies:** none (ctypes COM + `aiohttp` for obs-websocket).
- **Security:** grants + allowlists + nonces; process termination restricted to a user-curated
  allowlist; power behind a nonce; OBS credentials in DPAPI.
- **Performance:** all blocking Win32/COM → **dedicated executor**, 2 s timeout per action. G1 must
  stay flat while a sound-device enumeration runs.

**Acceptance:** every action refused without its grant; audit entries for all; 1000 mixer calls in
60 s leave G3 clean; a non-allowlisted process kill is refused; shutdown requires the nonce and is
logged; OBS down → "unavailable", not an error.

### Phase 5 — M5: notifications

`features/notifications.py`. **Ship phone → PC first.** PC → phone mirroring is packaged-only and
feature-detected (§5.2).

**Acceptance:** each build reports its actual capability at runtime; a denied consent leaves the
rest of the app untouched; G3 clean at 50 notifications/min; no notification content in the audit
log.

### Phase 6 — M6: automation

`features/{automations,scheduler}.py` + `integrations/{webhooks,homeassistant}.py`. A rule is a
**stored capability**: it may only use action ids already granted to the authoring device, and an
edit re-checks the grants.

**Acceptance:** 100 rules evaluate in ≤ 2 ms; a rule cannot fire an action the device lacks;
disabling a rule undoes "while active" effects; a 1 MB webhook body is refused without touching
the loop; SSRF tests (metadata IP, redirects, `file:`) refused.

### Phase 7 — M8a/M8b: widget registry and dashboard editor

Generalise the **existing** `LAY` / `renderEls()` / `buildRow()` registries rather than building a
parallel system. The frontend moves to a **second JS file** (M0 §5.5) to stop `index.html` growing.

**Acceptance:** a 30-widget page at 60 fps on a mid-range phone; a layout referencing a missing
widget type degrades to a placeholder and never deletes the layout; an unknown widget type
survives save/load as a placeholder; import/export round-trips byte-stable.

### Phase 8 — M9: third-party extensions (declarative only)

Manifest + declared reads + sandboxed iframe **on the phone**. **No PC-side execution** — that
would force Option B plus a signing/trust story, and M0 §9 marks PC-side plugins as out of scope.

---

## 8. What this audit does **not** claim

- **No code was written.** The design in §3 is a proposal; Phase 0 through Phase 8 are unimplemented.
- **No performance figure for the feature plane has been measured.** Every number in §4.2 is a
  *budget*, not a result. The only measured numbers quoted (handler p99, CPU cores, working set,
  cold start, run-to-run spread) come from `docs/M1_PERFORMANCE_BASELINE.md`.
- **The R1 guard finding was verified experimentally** on a temporary copy of `server.py`, not
  inferred from reading the guard's source. The copy was deleted; no repository file was modified.
- **No packaged (MSIX) build was created or installed.** All Store statements are read from
  `msix/AppxManifest.xml` and `docs/M0_FEASIBILITY_AUDIT.md` §6.
- **The PWA map was produced by static reading only.** No real iPhone or Android device was
  exercised; `display: fullscreen` + `orientation: landscape` standalone behaviour on iOS remains
  unverified here, as it did in M2.5B.
- **No feature was prototyped**, so the cost estimates inherited from M0 §9 are engineering
  estimates, not measurements.
- **M2.5A/M2.5B pairing work is assumed intact and out of scope** for this audit; nothing in this
  plan touches it.

---

## 9. Verdict

The architecture supports the expansion. The reason is specific and not just reassuring: **the
input path is already isolated by discipline and by a mechanical gate, the background-task pattern
(`_NowPlaying`) is already a working template for the feature plane, and the PWA already has
declarative registries that a widget system can grow out of.**

Three things must be true before the first user-visible feature ships, and all three are cheap
now and expensive later:

1. **R1 is fixed.** The guard must cover the hook it is meant to police, or the tripwire is
   decorative for the exact change M3 introduces.
2. **Capabilities ship with features**, not after. A paired phone today has unlimited input
   authority; adding power and process control without grants turns the product into something
   its current security posture does not support.
3. **The feature plane gets its own executor.** The default pool already carries brightness,
   text, clipboard and the Host-allowlist read.

Nothing here requires a new dependency, a manifest change, a second process, or a single edit to
the input injection engine. The input path stays exactly as frozen.
