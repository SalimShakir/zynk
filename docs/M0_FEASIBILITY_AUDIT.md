# Zynk M0 — Architecture, Safety & Feasibility Audit

**Scope:** audit only. No source, config, packaging or dependency changes were made. This document is the only artifact created.

**Branches audited:** `main` and `msix` (currently checked out, `34f7409` "Merge branch 'main' into msix"), plus read-only inspection of `origin/feat/webrtc-spike` for prior transport work.

**Method:** direct reading of `server.py`, `index.html`, `zynk.py`, `zynk_gui.py`, `updater.py`, `sw.js`, `manifest.json`, `zynk.spec`, `zynk_portable.spec`, `installer.iss`, `msix/*`, `.github/workflows/*`, `test_server.py`, `requirements.txt`, plus the live PhoneBox repository. Every claim below is tagged:

- **[V]** verified by reading the cited file/line.
- **[C]** reasonable conclusion drawn from verified facts (not directly tested).
- **[U]** unresolved — needs a measurement, a device, a packaged install, or an owner decision.

---

## 1. Executive verdict

**Feasible with constraints.**

The existing input engine is small, readable, and architecturally well-positioned for extension: one `aiohttp` app, one event loop, one WebSocket entry point (`ws_handler`), explicit offloading of blocking work to executors/threads, and a per-connection state model with no shared input locks. Nothing in the planned capability list requires rewriting it.

The constraints that make this "with constraints" rather than "feasible":

1. **No performance baseline exists.** The 2–20 ms figure is an owner observation, not a measurement. There is no latency harness, no event-loop stall monitor, no drop counter, and CI only runs `py_compile` (`.github/workflows/ci.yml:14-19`). **Any claim of "no impact" is unsupported until M1 exists.** [V]
2. **The input handler is the hottest path in the product and currently does blocking Win32/ViGEm calls inline** (`server.py:2459-2596`). New features must not add a single call to that block. [V]
3. **The pairing model provides no real LAN access control.** `GET /qr` returns the live pairing PIN to any unauthenticated LAN client (`server.py:2083-2111`, PIN rendered at `:2106`), and there is no attempt throttling on the 6-digit PIN (`:2217`, `:2243`). Today this only grants input control; after M4 it would grant power and process control. This must be fixed **before** capabilities expand. [V]
4. **Third-party code must never execute in this process.** The input loop, the virtual pad and the Win32 injection path are in the same process as everything else. `[C]` from the process model.
5. **The Microsoft Store build is a full-trust Win32 MSIX** (`msix/AppxManifest.xml:47`, `:50-65`) that already excludes the kernel driver and all elevation (`zynk.py:875`). Several planned features (temperatures via a hardware monitor driver, PC→phone toast capture) do **not** fit that envelope. [V for the packaging facts; U for the feature fit]
6. **Two distribution paths exist and diverge at runtime**, not in source: same `server.py`, different build flags and a `msix_mode` marker (`msix/build_msix.bat:122-139`). Two behaviours to verify for every feature. [V]

Everything else on the list — monitoring, mixer, devices, windows, processes, power, OBS, notifications out, automation, Home Assistant, developer companion, widget registry — is technically reachable with today's dependencies plus a small, allowlisted set of Windows APIs. The hard parts are **permissions, Store parity and proving no latency regression**, not capability.

---

## 2. Actual existing architecture

### 2.1 Process and thread model

One process. One Tk main thread, one asyncio loop on a dedicated thread, plus short-lived daemon threads. [V]

| Thread | Created at | Runs | Touches input? |
|---|---|---|---|
| Tk main | process start | `zynk_gui.py` window, 700 ms status poll (`zynk_gui.py:502-519`), 120 ms UI event drain (`:525-537`) | No |
| `zynk-server` | `server.start_background` (`server.py:2969`) | the whole aiohttp app + all WebSocket handlers + all input injection | **Yes — everything** |
| default executor (`run_in_executor(None, …)`) | first use | `sys_state_snapshot`, `sys_set_brightness`, `type_text`, `set_clipboard_text` (`:2429`, `:2439`, `:2570`, `:2582`) | No (but shares one pool) |
| `zynk-smtc` | `MEDIA.start` (`:1578`) | own event loop, WinRT SMTC, artwork decode (`:1617-1657`) | No |
| `zynk-acme` | `ensure_user_cert` (`:501`) | Let's Encrypt DNS-01 issuance (`:397-462`) | No |
| `zynk-device-reg` | `register_device` (`:303`) | one HTTPS POST per (device, IP) | No |
| ViGEm notification | vgamepad internal (`:1857-1876`) | rumble callback → `call_soon_threadsafe` | No (hands off) |

`main()` (console) runs the loop with `asyncio.run` (`:3009`); the GUI path runs it in `start_background` (`:2929-2976`). Both share `_serve_forever` (`:2907`). [V]

### 2.2 HTTP surface

`make_app` registers exactly nine routes (`server.py:2726-2739`): `/`, `/index.html`, `/manifest.json`, `/ws`, `/qr.png`, `/qr`, `/jsqr.min.js`, `/sw.js`, `/icons/` static. All bind `0.0.0.0:8000` (`:2896`, `:2912`) with optional TLS. There is no REST API, no auth middleware, no origin check, and no rate limiting anywhere. [V]

`_tls_swap_watcher` (`:2856-2904`) rebinds the listener when a better certificate appears, calls `ensure_user_cert()` hourly (`:2878`) and `register_device(get_local_ip())` every 30 s (`:2886`). [V]

### 2.3 Protocol

One WebSocket, JSON text frames, `t` as the discriminator. Full message set, all handled in `ws_handler`: [V]

| `t` | Purpose | Input injection |
|---|---|---|
| `auth`, `ping`, `cfg`, `p`, `r` | control/lifecycle | no |
| `sys`, `sysbright` | system panel (brightness snapshot/set) | no (executor) |
| `m` | relative mouse delta | `SendInput` inline |
| `s`, `rs`, `b`, `ax` | gamepad sticks/buttons/triggers/analog axis | vgamepad inline |
| `mb`, `mouse_down`, `mouse_up`, `double_click` | mouse buttons | `SendInput` inline |
| `pen` | absolute pen/touch with pressure, tilt, hover | `InjectSyntheticPointerInput` inline |
| `w` | wheel / horizontal wheel / pinch | `SendInput` inline |
| `key`, `combo`, `k` | keyboard, chords, legacy ESC | `keybd_event` inline |
| `txt` | type unicode text | executor |
| `clip` | phone → PC clipboard | executor |
| `macro` | validated macro step list | new task, injection inline |

Server → phone: `auth`, `hello`, `pong`, `sysstate`, `sysack`, `clip_ack`, `media`, `rumble`.

### 2.4 State and storage

All mutable input state is **per connection**, held in locals inside `ws_handler` (`:2289-2301`): `rem_x/rem_y`, `rem_wx/rem_wx`, `paused`, `coop`, `held_keys`, `held_mouse`, `last_pen_*`, `macro_task`, `wd_task`, `media_q`, `last_activity`. This is the single best property of the current design — there is no shared input dict to contend on. [V]

Genuine globals (and the only possible contention points): `_SLOTS` (4 × `_PadSlot`, `:1892`), `pen_injector` (one global pen device, `:899`), `MEDIA` (`:1810`), `PAIRING_PIN` (`:1912`), `_TRUSTED_LOCK` + the trusted-device JSON file (`:516-543`), `_DEVICE_ID_LOCK` (`:99`), `_TS_CACHE` (`:2684`), `_CERT_CACHE` (`:178`), `_USER_CERT_CACHE` (`:243`), `_TLS_SWAP` (`:248`). [V]

Persistent files all live in `%LOCALAPPDATA%\Zynk` (`user_data_dir`, `:60-68`): `device.json`, `trusted_devices.json`, `certs/`, `qr.png`, `qr_remote.png`. [V]

### 2.5 Frontend

A single 351,007-byte `index.html` with one inline `<script>` block (`index.html:1733-6072`, ~4,340 lines of JS) and one inline `<style>`. No framework, no modules, no bundler, no JS tests. Five modes (`game`, `pad`, `desk`, `drive`, `canvas`), persisted settings in `localStorage` under `S`, per-mode layout objects in `LAY`, pointer-driven controls, a single global rAF loop (`flush`, `:2492-2504`) plus per-widget rAF loops for canvas/pop positioning. [V]

PWA: `manifest.json` (fullscreen, landscape), `sw.js` cache-first shell with stale-while-revalidate, `zynk-v2` cache, `/ws` and `/qr*` explicitly bypassed (`sw.js:31-33`). `index.html` is served `no-store` (`server.py:2053-2057`). [V]

### 2.6 Dependencies and licensing

`requirements.txt` uses **no version pins at all** — builds are not reproducible, and CI (`py3.12`) and local development (`__pycache__` shows cpython-315) can resolve different versions. [V]

| Package | Role | License [V via PyPI metadata] |
|---|---|---|
| `aiohttp` | server, WebSocket | Apache-2.0 AND MIT |
| `vgamepad` | virtual Xbox 360 pad (Win/Linux) | MIT |
| `qrcode[pil]` | pairing QR | BSD |
| `pillow` (via `qrcode[pil]`, and used directly for artwork) | imaging | MIT-CMU |
| `acme` + `josepy` | Let's Encrypt ACME | Apache-2.0 |
| `cryptography` | keys, X.509 | Apache-2.0 OR BSD-3-Clause |
| `pynput` | keyboard/mouse on Linux/macOS only | **LGPLv3** |
| `pyinstaller` (build only) | packaging | GPLv2+ with linking exception |
| `winrt-runtime` / `winrt-Windows.Media.Control` / `winrt-Windows.Storage.Streams` (optional, comment-only in `requirements.txt:27-31`) | SMTC | MIT |

Two distribution facts that matter for a Store submission and for a third-party widget ecosystem:

- **The repository has no LICENSE file** (`README.md` "License: No license has been added yet"). `[V]` A Store listing and any third-party extension story need an explicit license decision.
- `pynput` is **LGPLv3**, dynamically imported, and only used off Windows (`server.py:595-609`). `[V]` Static linking via PyInstaller is the usual LGPL concern; it is confined to the non-Windows path, which is out of scope for the Store.

### 2.7 Build, CI and distribution

| Artifact | How | Notes |
|---|---|---|
| `Zynk-Setup.exe` | `installer.iss` via `build_exe.bat`/`release.ps1`; CI `windows-x64` job | Requires **admin** (`installer.iss:31`), installs the ViGEmBus MSI if absent, adds an inbound firewall rule on port 8000, and deletes it on uninstall (`installer.iss:94-116`) |
| Portable ZIP / single exe | `zynk_portable.spec`, `dist-portable` | self-elevates once for the driver (`zynk.py:244-278`) |
| Windows ARM64 | CI builds ViGEmClient from source, patches vgamepad's loader, ships the universal ViGEmBus installer (`.github/workflows/build.yml:64-115`) | |
| Microsoft Store | `msix/build_msix.bat` → `makeappx` → `dist\Zynk-Store.msix`, signed manually | **Not in CI.** No workflow references `msix` — Store builds are hand-built. `[V]` |

`ci.yml` is the only automated check: `py_compile` on six files plus a version print. **There are no tests in CI, no lint, no packaging test, no Store test.** `[V]`

Branch reality: `main` has no `msix/`; `msix` adds `msix/AppxManifest.xml`, `msix/build_msix.bat`, `msix/generate_assets.py`, icon assets, and — importantly — `msix_mode()` in `zynk.py` (`:45-61`), `zynk_gui.py` (`:43-55`) and `updater.py` (`:47-61`), plus a Store-only ViGEmBus banner (`zynk_gui.py:334-419`) and a consented firewall fixer (`zynk_gui.py:74-235`). `server.py` is **identical** on both branches (`git diff --stat main..msix`). `[V]`

---

## 3. Real-time input execution path

### 3.1 The path

```
phone touch/sensor
  → pointer/devicemotion JS handler
  → send()  [index.html:2137]  ── drop guard: bufferedAmount > 60000 and droppable ──╮
  → JSON.stringify + ws.send                                                          │
  → Wi-Fi (TCP, TCP_NODELAY set per socket at server.py:2196-2200)                   │
  → aiohttp WS frame → ws.receive()                                                   │
  → json.loads               [server.py:2372]                                         │
  → last_activity = monotonic [server.py:2373]                                        │
  → if/elif dispatch chain   [server.py:2376-2596]                                    │
  → SendInput / keybd_event / vgamepad update / InjectSyntheticPointerInput           │
```

Two separate send sites on the phone side are worth noting: motion frames are sent **immediately** from the `devicemotion` handler (`index.html:2413`) *and* from the rAF loop (`:2495`). The immediate send is deliberate ("Mouse aim goes out as soon as the sensor reports, not at the next screen frame") and is the highest-frequency path in the product — 60–120 Hz per phone. [V]

### 3.2 What executes inside the handler

Everything in this list runs on the single asyncio loop, inline, with no `await` that suspends: [V]

| Operation | Line | Cost class |
|---|---|---|
| `json.loads` per frame | 2372 | µs |
| `move_mouse_raw` → `SendInput` (`:710-724`) | 2465 | µs–tens of µs |
| `move_mouse_abs` → `SendInput` absolute (`:727-748`) | 2534 | µs |
| `mouse_button` / `mouse_wheel` → `SendInput` (`:914-957`) | 2491-2554 | µs |
| `press_key` → `MapVirtualKeyW` + `keybd_event` (`:1015-1033`) | 2558, 2564 | µs |
| `pad.*` + `pad.update()` → ViGEm client IPC (`:2468-2487`, `:1921-1934`) | per stick/button/axis frame | **dominant** |
| `pen_injector.send` → `InjectSyntheticPointerInput` (`:849-892`) | 2524 | µs–tens of µs |
| `release_everything()` (up to N × `keybd_event` + `pad.reset()`) | 2306-2323, 2342, 2385, 2398, 2408, 2607 | burst |
| `_notify_status()` | 2347, 2609 | no-op today (no callback registered) [V] |
| `refresh_screen_size()` → `GetSystemMetrics` | 2348 | µs |
| `MEDIA.attach/detach` (takes `MEDIA.lock`) | 2361, 2387, 2389, 2601 | µs |
| `ws.send_str` for `pong`/`sysack`/`clip_ack` | 2377, 2424, 2432, 2440, 2578-2590 | network |

### 3.3 What is offloaded (and must stay offloaded)

| Offloaded work | Mechanism | Line |
|---|---|---|
| brightness read/write (WMI, COM, can take 100s of ms) | `run_in_executor(None, …)` | 2429, 2439 |
| typing up to 2,000 chars (up to ~4,000 `SendInput` calls) | executor | 2570 |
| clipboard write (retries `OpenClipboard`) | executor | 2582 |
| WinRT SMTC + artwork decode/JPEG encode | dedicated thread + own loop | 1578, 1617-1657 |
| ACME issuance/renewal | daemon thread | 497-504 |
| device DNS registration | daemon thread | 295-303 |
| rumble fan-in | vgamepad callback thread → `call_soon_threadsafe` | 1869 |
| media fan-out | SMTC thread → `call_soon_threadsafe(_fan)` | 1805 |
| `OK` TLS listener swap | event-driven task | 2856 |

### 3.4 Blocking calls that are *not* offloaded (findings)

These are the concrete risks in the current code, independent of any new feature: [V]

1. **`check_device_token()` performs synchronous file read *and write* on the event loop** (`:2227`, `:2245` → `:561-573`, which rewrites `trusted_devices.json` on every reconnect to update `last_seen`, under `_TRUSTED_LOCK`). On a slow/AV-scanned disk (OneDrive-redirected `%LOCALAPPDATA%` is plausible — the repo itself lives in OneDrive) this is a multi-ms stall on the hot loop, and it is serialised with all input for the duration.
2. **`_acquire_slot()` → `slot.ensure()` → `vg.VX360Gamepad()`** (`:2159`, `:1849`) runs on the loop. First pad creation opens the ViGEm driver; this is per-connection and can block for tens of ms. It happens before the input loop starts, so it delays that phone, but it also delays every other phone's input while it runs.
3. **`slot.reset()` → `pad.reset() + pad.update()`** (`:1882-1889`) runs on the loop at disconnect (`:2608`) and on `r`/`p`/`cfg` resets.
4. **`_tls_swap_watcher` calls `ensure_user_cert()` and `register_device(get_local_ip())` on the loop** (`:2878`, `:2886`). `get_local_ip()` does a UDP `connect` to 8.8.8.8 and a `socket.getaddrinfo(socket.gethostname())` (`:2627-2662`). On a Windows machine with a flaky DNS/name-resolution state that getaddrinfo can block for seconds. It runs hourly / every 30 s — a low-probability, high-impact stall.
5. **`qr_handler` and `qr_page_handler` call `build_pairing()` on the loop** (`:2064-2071`, `:2083-2084` → `:2749`) — that runs `get_local_ip()`, `get_tailscale_ip()` (which can spawn `tailscale.exe` with a **4 s timeout**, `:2704-2710`) and QR encoding. Any unauthenticated LAN client can hit `/qr.png` and provoke it.
6. **Macro `txt` steps are *not* offloaded** (`:2038` → `type_text`), unlike the top-level `txt` message. A 500-char macro step is ~1,000 inline `SendInput` calls on the loop.
7. **`double_click` awaits `asyncio.sleep(0.04)` inside the message loop** (`:2511`) and `combo` awaits 15 ms (`:2565`). These yield to the loop, so they do not starve other connections, but they serialise the issuing phone's own subsequent frames by 40/15 ms. [C] A double-click followed by a fast movement is measurably delayed.
8. **`print()` on every connect/disconnect/reset/error** (`:2225`, `:2355`, `:2390`, `:2598`, …) and `bad message ignored` on any malformed frame (`:2598`). In a console-less GUI build stdout is redirected-ish but still formatted; a hostile phone spamming malformed frames causes unbounded log formatting on the hot loop. [C]

### 3.5 Flood starvation

`async for msg in ws` (`:2368`) with a fully synchronous body means a phone that already has frames buffered never hits a real suspension point: `ws.receive()` completes without yielding to the loop. A misbehaving or malicious client at, say, 10k frames/s therefore monopolises the loop and starves the other three players and the TLS watcher. There is **no per-frame yield budget and no per-connection rate limit**. [C] — strongly implied by the code shape; must be proven by test in M1.

The client-side guard only protects the *phone's* send queue (`bufferedAmount > 60000`, `index.html:2142`), i.e. the honest case. It does nothing about a hostile client.

### 3.6 Gyro and high-frequency messages

Gyro is entirely client-side: `devicemotion` → smoothing/deadzone/curve (`index.html:2347-2414`) → immediate `{t:'m'}` (`:2413`) or accumulated into `{t:'rs'}` once per rAF (`:2496-2503`). The server treats these as ordinary `m`/`rs` frames — there is no batching, no coalescing, and no "latest value wins" logic on the PC side. Each sensor sample is one WebSocket text frame, one JSON parse, one `SendInput` or one `pad.update()`. [V]

Drive-mode tilt is the exception: it sends `{t:'ax'}` only when the smoothed steer value changes by >0.001, with an explicit comment that skipping a frame would leave the PC holding a stale angle (`index.html:2363-2367`). That is the correct pattern and should be the template for any new high-rate feature. [V]

### 3.7 Four-player concurrency

- 4 `_PadSlot`s, first-free allocation (`:2151-2163`), release on disconnect (`:2166-2169`). A full server sends `{"t":"hello","full":true}` and closes (`:2281-2285`). [V]
- All four handler coroutines share **one** event loop and therefore one injection budget. There is no per-player queue, no fair scheduling, no priority. Fairness is "whoever aiohttp wakes first". [V]
- `pen_injector` is a **single global** with mutable `in_contact` state (`:899`, `:849-892`). Two phones drawing simultaneously will interleave DOWN/UP on one synthetic pen pointer. Co-op phones are blocked from `pen` (`:2447`), which avoids the worst case, but a `desk` phone and a `canvas` phone can still collide. [V]
- Held-key state is per connection, but **OS key state is global**: two connections pressing VK 0x41, one releasing, releases the key for both. No reconciliation exists. [V]
- Rumble is routed per slot to that slot's phone (`:1857-1876`), throttled to 60 ms, via `ensure_future(ws.send_str(...))` — unbounded task creation per rumble event. [V]

### 3.8 Watchdog and release safeguards

- App-level `ping` every 1.5 s from the phone (`index.html:2312`); server `heartbeat=20` on the WebSocket itself (`:2193`). [V]
- `last_activity` is updated on **any** text frame, including `ping` (`:2373`). [V]
- `_watchdog_wd` polls at 1 Hz and, after `WATCHDOG_TIMEOUT = 5.0` s of silence, calls `release_everything()` then closes (`:2336-2344`). [V]
- `release_everything()` releases held keys, held mouse buttons, the pen, and resets the pad (`:2306-2323`). It is also called on `cfg`(coop), `p`(pause), `r`(reset) and in the `finally` block on disconnect (`:2607`). [V]
- `execute_macro` has its own `release_pressed()` in a `finally` (`:1947-1966`, `:2044-2045`) — macros cannot leave keys held even on cancellation. [V]
- The phone also zeroes sticks/axes on visibility change and pause (`index.html:2670-2671`). [V]

Assessment: the release discipline is genuinely good and is the single most important thing not to break. Weak points: the 5 s window is long for a game (a stuck key for 5 s), and a phone that keeps sending `ping` but stops sending releases will hold down a key indefinitely (the watchdog only fires on total silence). [C]

### 3.9 Behaviour under pressure

| Pressure | Actual behaviour | Evidence |
|---|---|---|
| CPU saturation | single loop; handler latency grows linearly with frame rate × per-frame cost; no backpressure to the phone other than the client-side `bufferedAmount` guard | [V] `:2368`, `index.html:2142` |
| Memory | bounded: max 4 connections, 4-element media queues, `MEDIA` drops when `qsize() >= 2`, clipboard capped at 100,000 chars, text capped at 2,000 chars, macro at 60 steps | [V] `:2360`, `:1797`, `:1074`, `:2571`, `:1969` |
| Network loss | TCP retransmit stalls the head of the stream (no WebRTC/datagram path on `main`); 5 s watchdog releases everything and closes | [V] `:2174` |
| Slow phone (media) | full state frames are dropped rather than queued | [V] `:1797` |
| Disk stall | token check blocks the loop | [V] `:561-573` |
| DNS/config stall | `get_local_ip`/`get_tailscale_ip` on the loop via `/qr*` and the watcher | [V] `:2627-2723` |

### 3.10 Protected components (do not touch without a regression harness)

Treat all of the following as **frozen** for the duration of M1–M9, except for additive changes proven neutral by the M1 harness:

```
ws_handler                       server.py:2192-2611
_watchdog_wd / WATCHDOG_TIMEOUT  server.py:2336-2344, 2174
release_everything               server.py:2306-2323
_PadSlot.ensure/reset            server.py:1840-1889
_acquire_slot/_release_slot      server.py:2151-2169
set_pad_button                   server.py:1921-1934
execute_macro                    server.py:1937-2045
send_input / move_mouse_raw
  / move_mouse_abs / mouse_button
  / mouse_wheel / press_key      server.py:645-748, 914-1033
PenInjector                      server.py:809-899
_NowPlaying (server-loop side)   server.py:1547-1608, 1785-1807
send() + isDroppable             index.html:2128-2144
onMotion / flush                 index.html:2347-2414, 2492-2504
```

---

## 4. Performance risks and proposed regression gates

### 4.1 Risks, ranked

| # | Risk | Severity | Why |
|---|---|---|---|
| 1 | Any new synchronous Windows API call added to the `if/elif` chain in `ws_handler` | **Critical** | It runs inline, 4× concurrently, on the loop that injects input |
| 2 | A new 1 Hz (or faster) monitoring timer that does WMI/PDH/GPU queries on the loop or on the shared default executor | **High** | Default executor is already used for brightness/text/clipboard; a 300 ms WMI call starves those and, if someone moves it inline, starves input |
| 3 | A new long-lived coroutine per phone (dashboard stream, event feed) sharing the loop | **High** | Fan-out cost scales with phones × widget count; no batching exists today |
| 4 | Growing `index.html` (351 KB, one script) with dashboard/widget code | Medium | Larger parse/compile on every cold start; the SW caches it, but `no-store` on `/` means a reload re-fetches everything |
| 5 | `trusted_devices.json` rewriting on every reconnect | Medium | Already a loop stall; automation/automation-audit writes would make it worse |
| 6 | Logging/printing per event | Medium | Unbounded formatting on the hot loop |
| 7 | File watchers (dev companion reading transcripts, OBS, git status) | Medium | Inotify/ReadDirectoryChangesW callbacks landing on the loop |
| 8 | New threads/executors changing GC and GIL pressure | Low–Medium | Measurable, not theoretical |
| 9 | Webhook/HTTP client traffic | Low | If it uses `run_in_executor(None, …)` it contends with brightness/text |

### 4.2 Is independent background work possible?

**Yes, with a strict rule, and only if it is provably off-loop.** [C]

The existing code already demonstrates the pattern that works: `_NowPlaying` costs the loop almost nothing because the loop only ever does `dict` copy, `set.add/discard`, and `put_nowait` (`:1582-1602`), while all WinRT work happens on its own thread. The same shape can host monitoring, automation and integrations. The cost that *cannot* be eliminated:

- one extra OS thread per subsystem (stack + scheduler),
- one extra `call_soon_threadsafe` wake-up per delivered event (µs, but it is a wake-up),
- shared GIL time for any Python-level work, which competes with the handler coroutine,
- one extra queue and its bounded-memory cost.

Therefore: **no claim of zero impact.** The honest statement is "bounded and measured", and the gates below are how it is proven.

### 4.3 Proposed regression gates

All thresholds are *initial proposals* to be calibrated against a baseline measured in M1 on the reference machine. They are gates, not guarantees.

| Gate | Metric | Instrument | Proposed pass |
|---|---|---|---|
| G1 | Transport RTT (existing `ping`/`pong`, `server.py:2376-2378`) | phone-side `performance.now()` delta, 5 min, 4 phones | p50 ≤ 8 ms, p95 ≤ 20 ms, p99 ≤ 40 ms (LAN, 5 GHz) |
| G2 | End-to-end input latency: phone `pointerdown` timestamp → PC timestamp immediately before `SendInput` | new opt-in instrumentation (M1), `b` + `m` frames | p50 ≤ 20 ms, p95 ≤ 35 ms, p99 ≤ 60 ms; **no more than +2 ms p95 vs baseline** |
| G3 | Event-loop stall | 1 ms ticker task measuring scheduling lateness | p99.9 ≤ 5 ms, max ≤ 20 ms, **zero stalls > 50 ms** over a 10-min 4-phone session |
| G4 | Handler residency | duration histogram around the dispatch chain | p99 ≤ 2 ms per frame |
| G5 | Dropped messages | phone counts `send()` drops per type (`index.html:2142`) | **zero** drops for non-droppable types; droppable drops ≤ 0.5 % at 120 Hz |
| G6 | Input cleanup | 200 forced disconnects (kill socket, suspend app, airplane mode) | **zero** stuck keys/buttons/pad state; `release_everything` runs every time |
| G7 | Watchdog correctness | 200 drop-outs | every socket closed within 5 s + 1 s; slot freed; `phone_count()` returns correctly |
| G8 | Throughput headroom | msgs/s processed at p99 ≤ 2 ms residency | ≥ 500 msgs/s per phone sustained, 4 phones (≥ 2000 total) |
| G9 | Idle cost | CPU %, RSS, thread count, wake-ups/s | features-off baseline vs features-on: **+2 % CPU, +100 MB RSS, +8 threads** absolute, documented per subsystem |
| G10 | Cold start | time to `hello` after process start | +200 ms max vs baseline |
| G11 | Phone load | `index.html` parse/exec time on a mid-range phone | +150 ms max; total transfer unchanged (cached) |

G1/G5/G6/G7 can be automated in CI with a headless client. G2/G3/G11 need a real device (and G2 a real PC) — they belong in a manual-but-scripted release checklist.

---

## 5. Recommended architecture and alternatives

### 5.1 Option A — isolated background services in the existing Python process

One process, one aiohttp loop, one **new** service supervisor, one **new** bounded thread pool, zero new work in the input loop.

- All feature code lives in a new package (`features/…`), imported by `zynk.py` **after** `start_background()` and never by `ws_handler`'s hot branch.
- Each subsystem declares: a `start()`/`stop()`, an interval class (`event`, `1 s`, `5 s`), a bounded output queue, and a snapshot function that only reads cached values.
- The loop touches features through exactly **two** touch points: (a) one `await dispatch(frame)` call placed *after* the input `if/elif` chain has had its chance (i.e. unknown `t` values fall through), and (b) one periodic "publish snapshot to the phone" task per connection that reuses the existing `media_q`/`media_pump` pattern.
- Any blocking call goes to a **dedicated** executor (not the default one, to protect brightness/text/clipboard).

Cost: no IPC, no new process, no new installer work; `msix` and installer paths unchanged; Store parity is free; crash isolation = none.

### 5.2 Option B — separate desktop feature-service process + authenticated local IPC

A second executable (or the same exe with `--feature-service`) owning monitoring, audio, processes, OBS, automation, integrations; the controller server talks to it over loopback (HTTP/WS on 127.0.0.1 with a per-launch token) or a named pipe.

Cost: a second binary or a second entry point; lifecycle/supervision/restart logic; a loopback listener that must be authenticated and Origin-checked (a new attack surface on the same machine); MSIX must declare the second executable in the manifest (`AppxManifest.xml` currently declares exactly one `Application`); two processes to sign, ship and debug; startup ordering and shutdown races; doubled memory.

Benefit: a native-API crash (OBS/DirectShow/NVML/hardware-monitor driver) cannot kill the input engine; CPU spikes cannot preempt the loop; permissions can be split (the feature service can run unelevated and be killed at will).

### 5.3 Comparison

| Dimension | A. In-process services | B. Separate process |
|---|---|---|
| Latency isolation | Weak-to-moderate: GIL and one loop are shared; must be enforced by discipline + gates | Strong: separate scheduler and GIL; input never waits on feature code |
| CPU/memory overhead | Lowest (+1 thread per subsystem, + tens of MB) | Higher (second interpreter: ~40–80 MB, duplicated deps in a PyInstaller onedir) `[C]` |
| Complexity | Low | High (IPC, auth, lifecycle, packaging, two crash domains) |
| Crash isolation | None — a native crash takes input down | Full for the feature service |
| Security | One trust boundary; a bug in feature code is a bug in the input process | Clean boundary; IPC must be authenticated; new loopback surface |
| MS Store compatibility | Trivial — same single `Application` | Manifest change required; Store packaging/signing re-verification |
| Installer/portable | Unchanged | Extra file/PyInstaller entry; portable ZIP grows |
| Maintenance | One codebase, easy refactor | Two lifecycles, version skew between the two halves |

### 5.4 Recommendation

**Option A now, with a written promotion trigger to B.**

Rationale: [C] (engineering judgement, consistent with the verified facts)
1. The measured risk of the first three milestones (monitoring, mixer, notifications) is dominated by *bad API usage* (WMI on the loop, 1 Hz polling everywhere), not by *crash isolation*. Discipline plus gates fixes the first; a second process only helps the second, which those features do not have.
2. The Store path is the highest-friction part of this product. Adding a second executable would force a manifest change, re-signing, and a new Partner Center verification cycle for every feature milestone.
3. Crashers that justify B (OBS capture hooks, NVML/ADL, hardware-monitor drivers, global keyboard hooks) are exactly the features that should be **optional and externally hosted** anyway (see §9), which is cheaper than a general-purpose second process.

Promotion criteria (any one triggers B): a native crash or hang in feature code attributable to a shipped integration; G3 (loop stall) failing at p99.9 > 5 ms with A in place and attributable to features; a feature that must run elevated while input must not; or a mandatory integration whose SDK blocks longer than 50 ms.

### 5.5 Proposed module layout (no rewrite of the input engine)

```
server.py                     unchanged input engine; two additive hooks:
                                - `await FEATURES.dispatch(frame)` for unknown `t`
                                - one `FEATURE_PUMP` task per connection, clone of media_pump
features/
  __init__.py                 supervisor: register/start/stop, capability checks
  bus.py                      snapshot store + bounded per-client queues + drop-oldest
  registry.py                 ACTION registry: id → handler, risk, args schema, timeout
  capabilities.py             per-device grants, persisted, default-deny
  approvals.py               nonce + expiry for destructive actions
  audit.py                    append-only JSONL audit log (own thread, bounded)
  sysinfo.py                 CPU/RAM/disk/net (PDH or ctypes), 1 s, own thread
  gpu.py                     NVML/D3DKMT probes, optional, degrade to "unavailable"
  audio.py                   Core Audio: devices, per-session volume, mic state
  windows.py                 EnumWindows/focus/move
  processes.py               list; terminate only via allowlisted action + approval
  power.py                   lock/sleep/shutdown, approval nonce, SE_SHUTDOWN
  notifications.py           outbound only (phone), inbound explicitly deferred
  automations.py             1 Hz rule evaluator on its own thread, action IDs only
  integrations/
    obs.py                   obs-websocket 5 over aiohttp ws client
    homeassistant.py         REST + WS, token in DPAPI-protected store
    webhooks.py              outbound with URL allowlist + SSRF guards
  devtools/
    sessions.py              hook ingest on 127.0.0.1 only
    approvals_bridge.py       AI permission cards, single-use, expiring
```

Frontend growth should be a second file (`app/features/*.js`) loaded after the inline script, not more lines in `index.html`, precisely so the input code stays legible and testable.

---

## 6. Microsoft Store compatibility findings

### 6.1 Verified packaging facts

| Fact | Evidence |
|---|---|
| Store build and GitHub build share the **same source**, same `requirements.txt`, same `zynk.spec` | `msix/build_msix.bat:123`; `git diff --stat main..msix` touches no `server.py` |
| Packaging mechanism is **MSIX** (`makeappx`), not AppX/UWP, not a Store-wrapped installer | `build_msix.bat:38-44`, `:175` |
| Manifest declares **one** `Application`, `Windows.FullTrustApplication`, x64 only | `msix/AppxManifest.xml:26`, `:50-65` |
| Capabilities: **`runFullTrust` only** — no broadFileSystemAccess, no microphone, no notifications, no appExecutionAlias, no extensions | `AppxManifest.xml:45-48` |
| Target `Windows.Desktop` 10.0.17763 → 10.0.26100 | `AppxManifest.xml:39-42` |
| Version injected from `version.py` at build time (manifest is stale at 1.5.2.0 in-repo) | `build_msix.bat:162-169`; `AppxManifest.xml:25` |
| Store build ships **only** `ViGEmClient.dll`, never the driver MSI/EXE | `zynk.spec:50-59` under `ZYNK_MSIX_BUILD=1` |
| Store build performs **no** elevation, no driver install, no firewall rule at startup | `zynk.py:875-881`; `zynk_gui.py:167-172`, `:286-311` |
| Store build disables the in-app updater | `updater.py:47-61`, `:85-88`; `zynk_gui.py:604-606` |
| Store build offers a **consented** firewall fixer (one UAC prompt) and a ViGEmBus banner | `zynk_gui.py:74-235`, `:334-419` |
| Store build is **not built by CI** | no `msix` reference in `.github/workflows/*` |
| Test-signed install requires the self-signed cert in `LocalMachine\TrustedPeople` (admin) | `build_msix.bat:252-271` |

### 6.2 What that means for Windows APIs

Because the package runs as **full-trust Win32** (`runFullTrust`), it executes outside the AppContainer. It therefore has the same Win32/COM/WMI reach as the desktop build, subject to the user's integrity level (medium, unelevated) and to the *(unverified)* interaction between MSIX file/registry virtualisation and `%LOCALAPPDATA%` writes. [V for the model; U for virtualisation behaviour under a real packaged install]

| Capability area | Available to both builds? | Notes |
|---|---|---|
| EnumWindows/SetForegroundWindow/ShowWindow | Yes | Foreground-lock restrictions apply equally |
| Toolhelp32/`EnumProcesses`/`OpenProcess`/`TerminateProcess` | Yes | Cannot touch elevated/protected processes without elevation (same in both) |
| Core Audio: devices, per-session volume, mic mute | Yes | Non-admin; `IAudioSessionControl2` per-session volume needs no elevation |
| Change default audio device (`IPolicyConfig`) | Yes | Undocumented COM; identical in both builds |
| Brightness (`root\wmi WmiSetBrightness`) | Yes — already shipped | `server.py:1363-1455` |
| SMTC / Now Playing | Yes — already shipped | `server.py:1547-1810` |
| Power: lock/sleep/shutdown/restart | Yes | `SE_SHUTDOWN_NAME` is granted to `Users` by default; no admin needed for shutdown of the local machine |
| OBS via obs-websocket | Yes | Plain loopback WebSocket; no API surface issue |
| **PC → phone notification capture** | **Not equally** | `UserNotificationListener` needs package identity + user consent. Packaged: plausible. Unpackaged/portable: unsupported. This is the one planned feature with a real platform split. [U] |
| **Temperatures** | **No, not portably** | `MSAcpi_ThermalZoneTemperature` is absent on most desktops; the practical route (LibreHardwareMonitor/WinRing0) is a **kernel driver + admin** — unacceptable for the Store package. [C] |
| Firewall inbound rule for :8000 | Different | Installer adds it (admin); Store relies on the user consenting to the GUI's elevated `netsh`/`New-NetFirewallRule` |

### 6.3 Risks specific to the Store build

1. **The gamepad story depends on a driver the package cannot ship.** The Store listing effectively tells users to install a third-party kernel driver. Whether that is acceptable under current Store policy and whether the banner/link approach passes certification is **an owner/Partner Center question, not something this audit can verify.** [U]
2. **`runFullTrust` + a listening TCP server on `0.0.0.0:8000`.** The firewall rule the GUI creates is keyed by display name, not by package identity. Whether the packaged exe's connections are then permitted, and whether Windows creates its own package-scoped rule that conflicts, is **unverified**. [U] This is test candidate #1 for M10.
3. **No Store-specific CI.** A Store binary that has never been built by automation, with a hand-edited manifest version, is a release risk. [V]
4. **Test-signing path requires admin** (`LocalMachine\TrustedPeople`), so Store smoke tests need an elevated step — plan for it. [V]
5. **`msix_mode` is detected by a marker file next to the exe** (`zynk.py:53-59`). Any user who copies `Zynk.exe` out of the package (or drops the empty file into a desktop install) flips behaviour. Not a security issue, but it makes "which build am I running?" ambiguous in bug reports. Prefer `GetCurrentPackageFullName` in a later milestone. [C]

### 6.4 Administrator access

| Planned feature | Needs admin? |
|---|---|
| Monitoring (CPU/RAM/disk/net/GPU) | No |
| Temperatures (driver route) | **Yes** — exclude |
| Audio devices / per-app mixer / mic | No |
| Window control | No |
| Process list | No |
| Process terminate | Only for elevated targets |
| Power actions | No |
| OBS | No |
| Notifications | No (but consent + package identity) |
| Automation | No |
| Firewall fix (Store) | **Yes**, explicitly consented |
| ViGEmBus driver (both) | **Yes**, explicit, and outside the Store package |

**Rule to adopt:** no new feature may require elevation to *start* or to *serve its default path*. Elevation is allowed only for a user-initiated, single-purpose action with a visible consequence (the existing firewall fixer is the model).

### 6.5 Graceful failure

The existing codebase already has the right pattern — `vgamepad` → `_NullPad` (`server.py:1819-1827`), SMTC → "media buttons work, track info does not" (`:1635-1637`, comments `:1476-1478`), brightness → `(False, None)` on any exception (`:1454-1455`). Every new integration must follow it: **capability probe at start, cached "unavailable" reason, never an exception path into the frame loop.**

---

## 7. Security and privacy findings

### 7.1 Existing posture vs published claims

`README.md` and `docs/index.html:308` claim: *"No account, no telemetry, no cloud relay. Input stays on your network."* [V]

What the code actually does, [V]:

- `register_device()` POSTs `{"sub": <permanent device id>, "ip": <LAN IP>}` to `https://api.0009847.xyz/register-device` on every start and whenever the LAN IP changes (`server.py:275-303`, `:2886`). That is a stable device identifier **and the private LAN address** sent to a third-party service.
- `ensure_user_cert()` drives ACME DNS-01 through the same worker (`:397-462`, `:439`, `:462`), so certificate issuance also depends on that service.
- The pairing URL is a public DNS name (`pad-xxxxx.0009847.xyz`) resolving to a private LAN IP (`:171`, `:2749-2806`).

This is not analytics telemetry, and it is documented in code comments, but it is **not** "no cloud" and it is not disclosed in the user-facing README. It must be disclosed before any security-hardening claim is made. Severity: informational-to-medium depending on how strongly the "local only" claim is marketed.

### 7.2 Findings

| # | Finding | Severity | Evidence |
|---|---|---|---|
| S1 | **`GET /qr` and `/qr.png` expose the live pairing PIN to any unauthenticated LAN client.** The PIN is interpolated into the HTML (`:2106`) and embedded in the QR URL (`:2759`). Anything on the Wi-Fi — including a guest, a compromised IoT device, or a malicious page via DNS rebinding — can read it and immediately pair with full input control. | **High** | `:2083-2111`, `:2064-2071` |
| S2 | **No throttling or lockout on pairing attempts.** 6-digit PIN, `compare_digest`, `WS_AUTH_TIMEOUT` 12 s, unlimited tries. 10^6 space is trivially brute-forceable at LAN speed. Combined with S1, moot — but must be fixed regardless. | **High** | `:2217`, `:2243`, `:2177` |
| S3 | **No Origin/Host validation on the WebSocket upgrade or any route.** Browsers allow cross-origin WS; token theft is prevented only by localStorage isolation. A stale/leaked token is usable from any origin. | Medium | `:2192-2217` |
| S4 | **Device tokens are bearer tokens stored in plaintext**, never expire, have no name/label, and are only revocable by wiping all of them (`revoke_trusted_devices`, `:576-580`). No per-device revocation, no "last used from" record. | Medium | `:519-573` |
| S5 | **A paired phone has unlimited input authority**: any VK 0x00–0xFF including Win-key shortcuts, arbitrary typing into the focused window (`txt`), clipboard writes, and macros. There is no notion of "what may this device do". Today that is the product; after M4 it becomes power control. | Medium now, **High** later | `:2556-2571`, `:1015-1033` |
| S6 | **No audit trail.** Actions are `print()`ed to stdout; nothing is persisted, timestamped or attributable to a device. | Medium | `:2355`, `:2585`, … |
| S7 | **SHA-256-verified updates with no signature and no manifest signature.** A compromised GitHub release (or the `update.json` asset) yields arbitrary code execution on every install at the next update click. | Medium | `updater.py:214-260`, `:39` |
| S8 | **Blocking token-file I/O on the input loop** — a reliability finding that is also a trivial DoS: reconnect churn forces a disk write per connection. | Medium | `:561-573` |
| S9 | **Unbounded logging on malformed input** — a hostile authenticated or unauthenticated socket can spam parse errors. | Low | `:2597-2598` |
| S10 | **Single global pen device** shared by connections — cross-player interference, not a security issue but a correctness one. | Low | `:899` |
| S11 | Store build's `msix_mode` marker is exe-adjacent and user-writable. | Low | `zynk.py:53-59` |
| S12 | Local TLS private key/cert are generated locally and are **gitignored** (`cert.pem`, `key.pem`, `certs/`) — no key material is committed. Good. But there is **no certificate pinning**: a phone accepts any certificate on first connect, so an active on-LAN MITM that answers faster than the PC can capture the PIN/token. | Medium | `.gitignore:17-26`; `:216-224` |

### 7.3 Controls to adopt before exposing any new capability

1. **Capability grants per device.** A paired phone holds a set like `input`, `audio`, `monitor`, `processes`, `power`, `automation`, `devtools`. Default = `input` + `monitor` only. Granting `power`/`processes` requires a confirmation on the PC (the Tk window), not on the phone. `[C]`
2. **Allowlisted action IDs, never commands.** `action id → handler` in a registry (`registry.py`), with typed arguments and server-side validation. No shell strings, no executable paths, no free-form Windows messages. This is the single most important rule for the whole M4+ surface.
3. **Approval nonces for destructive actions.** Two-step: phone requests `power.shutdown` → server returns a nonce valid 1.5–6 s → phone confirms. Adopt PhoneBox's exact shape (`PowerConfirmations`: arm/consume, 64 pending cap, 6 s expiry, minimum 1.5 s so a double-tap cannot confirm). `[V]` in PhoneBox `ControlDeck.Leases.cs`.
4. **Local authentication for anything new.** Reuse the existing device-token model, but: per-device labels, per-device revocation, constant-time compare (already), and a **separate scope** so a token stolen from a phone cannot reach `/api/*` unless that device holds the scope.
5. **Origin + Host + `Sec-Fetch-Site` checks on every HTTP route**, and `Origin` on the WS upgrade (PhoneBox does exactly this in `RequestGate`). Cheap, closes S3.
6. **Bound every execution**: per-action timeout, per-subsystem queue depth, per-device rate limit, and a hard cap on total concurrent feature tasks.
7. **Audit log**: append-only JSONL in `%LOCALAPPDATA%\Zynk\audit.log`, rotated, written from a dedicated thread, with device id, action id, args (redacted), result, duration. Never on the loop.
8. **Secrets**: OBS password, HA token, GitHub token, webhook secrets → Windows DPAPI (`CryptProtectData`) or a DPAPI-protected file, never plaintext JSON next to `trusted_devices.json`.
9. **No plugin code on the PC.** Third-party widgets execute on the phone only (see §8 and M9).
10. **Safe defaults**: monitoring off until the user enables it; automation rules start disabled; webhooks off; dev-tools off; power behind a grant.

### 7.4 Per-feature risk summary

| Feature | Principal risk | Required control |
|---|---|---|
| Remote app launch | Arbitrary code execution by anyone with a token | Allowlist of **app IDs** (AUMID or path) chosen on the PC; never a typed command |
| Process termination | Denial of service; killing security software | Allowlist + always-confirm + never `System`/`svchost`/Zynk itself |
| Power operations | Data loss | Nonce approval + a minimum-time guard + audit |
| Audio device control | Unwanted silencing of alarms/comms | Per-device grants; never change the default device silently |
| Webhooks | SSRF, credential leak, amplification | URL allowlist, `http(s)` only, no redirects, 2 s timeout, per-rule rate limit |
| Automation rules | A rule that escalates to power/process | Rules may only reference action IDs the user already granted; visible active state |
| Dev-agent monitoring | Reads prompts, code, paths, tokens in transcripts | Off by default; localhost-only ingest; per-project allowlist; redaction; audit |
| AI permission approvals | Approving a destructive command by accident | Single-use card, expiry, server-side countdown check, second tap for high-risk, "always" requires a minimum delay |
| Third-party widgets | Exfiltration of what the widget can read | Declarative manifest, declared reads, sandbox + CSP, no PC execution |
| Plugins (if ever) | Same, plus install-time attack | Explicitly out of scope for M9 see §8 stage-1 model |

---

## 8. PhoneBox architectural lessons

PhoneBox (`ersinkoc/phonebox`, MIT) is a .NET 10 desktop agent (≈250 C# files, `Program.cs` 152 KB) plus JavaScript panels and native Android/iOS shells. It solves a very similar problem — phone as a control surface for a PC — at a much larger scale (124 widgets, 30 templates, 25 languages). What is worth taking is **shape**, not code.

| # | PhoneBox mechanism | What it actually does | Fit for Zynk |
|---|---|---|---|
| 1 | **State signal + cached frame** (`StateSignal.cs`, `StateFrameCache.cs`) | A monotonic version counter; any change bumps it; the state JSON is serialised **once** per 100 ms window and reused by every phone that asks; a "gate" suppresses frames identical to the last one except a 1.5 s keepalive | Directly applicable. Zynk currently has exactly one shared push (`MEDIA`) with its own queue; generalising that to a `bus.py` snapshot cache with a version counter gives dashboards one serialisation per second instead of one per phone per widget. |
| 2 | **Per-transport authorisation by port** (`RequestGate.cs`) | Local port serves only the settings page to same-origin browsers; the USB tunnel serves only the phone API with a pinned key; the Wi-Fi port serves only the phone API over TLS with a paired token; streams re-check the grant every second | Directly applicable and fixes S1/S3. Zynk has one flat surface today; adding `/api/*` later without this split would expose every capability to any LAN client. |
| 3 | **Pairing: one-time code, never the key** (`Pairing.cs`) | 128-bit code, 5-minute life, 10 failure cap, one phone per code, key traded over TLS, certificate fingerprint in the QR **fragment** so a browser never sends it to a server; fixed-time compare | Adopt almost verbatim. It fixes S1/S2/S12 in one move and is strictly better than a 6-digit PIN. |
| 4 | **Per-device block + key rotation** (`PhoneAccess.cs`) | Blocking a phone rotates the shared Wi-Fi token and forgets its USB key, so a blocked phone cannot reconnect by changing its device id | Adopt. Zynk's `revoke_trusted_devices` is all-or-nothing. |
| 5 | **Microphone leases** (`ControlDeck.Leases.cs`) | PTT holds a lease; original mute state remembered per device; bounded renewal (3 s, max 60 s); sweep restores everything; disconnect recovery restores | Adopt for **any** temporary state change (mic unmute, audio ducking, brightness boost): remember the original, auto-restore on expiry/disconnect, cap the lease count. |
| 6 | **Power confirmation nonces** (`PowerConfirmations`) | 64-entry cap, 1.5–6 s window, single consume, action name bound to the nonce | Adopt verbatim for power/process actions. |
| 7 | **Allowlisted deck actions** (`ControlDeck.Models.cs` → `DeckAction{Id,Label,Kind,Target,…}`; only `Id/Label/Kind` reach the phone) | The phone never sends a command; it sends an action **id**, and the computer holds the binding | This is the core of Zynk's M4 security model. Note also: the phone is told only the label and kind — it cannot enumerate paths or arguments. |
| 8 | **Declarative plugins** (`PluginManifest.cs`, `docs/PLUGINS-DESIGN.md`) | A plugin is HTML/CSS/JS + a manifest declaring `reads.push` (up to 32 key patterns) and `reads.state` (from a fixed vocabulary: `pc`, `audio`, `ping`, `media`); it **cannot run anything on the computer and makes no network request of its own**; install shows exactly what it reads; hash-pinned approval; a changed file switches it off | The single most important lesson for M8/M9. Zynk should expose a comparably small state vocabulary (`pc`, `input`, `media`, `notifications`, `automation`), require declared reads, and never host plugin execution PC-side. |
| 9 | **Sandbox + message port** (`PLUGINS-DESIGN.md` §5) | `iframe sandbox="allow-scripts"` with a meta CSP (`connect-src 'none'`, no `unsafe-eval`); a `MessageChannel` handshake with a per-frame token; wrapper frame so navigation is refused; rate limits (≤20 msg/s, ≤4 KB); honest statement of residual exfiltration via WebRTC/DNS | Adopt the model, including its honesty: PhoneBox documents what it *cannot* stop. Zynk must do the same rather than claim plugin isolation is airtight. |
| 10 | **Rule engine on its own 1 Hz timer** (`RuleEngine.cs`) | A `BackgroundService` evaluating once a second with hysteresis (`CpuSustainSec = 15`, `ReleaseSec = 4`), cooldowns, and "while active" undo semantics | Adopt. 1 Hz + hysteresis is exactly the right shape for Zynk's loop budget. The "undo when the condition ends" idea is what makes automation safe. |
| 11 | **Request timing** (`RequestTimings.cs`) and the project's own audit discipline (`docs/FULL-SYSTEM-AUDIT.md`) | Per-endpoint timing; an audit that states what was *not* verified and refuses to infer defects from static review | Adopt the discipline for Zynk's M1: measure, publish the numbers, and list what remains unmeasured (this document does the same). |
| 12 | **Granular permission switches** (`ControlDeckConfig`: `AllowListening`, `AllowPower`, `AllowOnlineRadioLogos`, `LinuxLevels` with a distinct opt-in key per platform) | Each risky capability is its own persisted, default-off switch; changing platform semantics deliberately requires a *new* key so a stale config cannot silently enable a new capture path | Adopt. Zynk should have `allow.audio`, `allow.power`, `allow.processes`, `allow.devtools`, `allow.automation`, each default off. |
| 13 | **Notification bridge** (`NotificationBridge.cs`, `PushStore.cs`) | Phone → PC and PC → phone notification plumbing with bounded payloads (65,536-byte cap, numeric TTL fix in the audit) | Useful for M5, but note the platform split in §6.2: PC→phone toast *capture* is the hard half. |
| 14 | **One-process, many `BackgroundService`s** | Every monitor is a hosted service with its own interval, not a thread per feature | Validates Option A for Zynk's scale, while showing the discipline needed: intervals are declared, state is cached, nothing polls on the request path. |

**What not to copy:** PhoneBox's ~250-file desktop agent is what ten feature-generations look like when they all land in one process; its own design doc lists a long tail of edge cases (WebRTC exfiltration, wrapper-frame engine differences, per-window plugin markers) that only exist because plugins run in a browser on the phone. Zynk should take the *permission model* and the *declarative widget* idea and stop there — do not build a plugin marketplace, a background service per integration, or a 25-language string table.

---

## 9. Feature-by-feature feasibility matrix

Legend: **Admin** = needs elevation for the default path. **Store** = compatible with `runFullTrust` MSIX as currently packaged. **Risk** = security/abuse risk after the §7.3 controls. Effort is engineering days for one experienced developer, including tests.

| # | Capability | Implementation route | Admin | Store | Risk | Effort | Milestone |
|---|---|---|---|---|---|---|---|
| 1 | CPU / RAM / disk / network metrics | `GetSystemTimes`, `GlobalMemoryStatusEx`, `GetDiskFreeSpaceEx`, `GetIfTable2` via ctypes — or `psutil` (BSD-3) if a dependency is acceptable | No | Yes | Low | 3–5 | M3 |
| 2 | GPU usage / VRAM | NVML (`nvml.dll`) for NVIDIA; D3DKMT/PDH counters otherwise; degrade to "unavailable" | No | Yes (ships a DLL, no driver) | Low | 5–8 | M3 |
| 3 | Temperatures | `MSAcpi_ThermalZoneTemperature` (usually absent); real coverage needs LibreHardwareMonitor + WinRing0 kernel driver | **Yes** | **No** | High | 8+ | **Deferred / external only** |
| 4 | Now Playing | Already shipped (SMTC) | No | Yes | Low | done | — |
| 5 | Media transport | Already shipped (VK media keys) | No | Yes | Low | done | — |
| 6 | Per-app audio mixer | Core Audio `IAudioSessionManager2` → `ISimpleAudioVolume` per session (ctypes COM) | No | Yes | Medium | 6–9 | M4 |
| 7 | Audio devices (list / default / mute) | `IMMDeviceEnumerator` + `IPolicyConfig` (undocumented but stable since Vista) | No | Yes | Medium | 5–8 | M4 |
| 8 | Microphone state / mute | Core Audio + `ControlDeck.Leases`-style temporary unmute | No | Yes | Medium | 4–6 | M4 |
| 9 | Window list / focus / move | `EnumWindows` + `SetForegroundWindow`/`ShowWindow` | No | Yes | Low | 3–4 | M4 |
| 10 | Process list | Toolhelp32 snapshot (`CreateToolhelp32Snapshot`) | No | Yes | Low | 2–3 | M4 |
| 11 | Process terminate | `OpenProcess` + `TerminateProcess`, **allowlist + confirmation only** | Only for elevated targets | Yes | **High** | 3 + controls | M4 |
| 12 | Power: lock / sleep / restart / shutdown | `LockWorkStation`, `SetSuspendState`, `InitiateSystemShutdownEx` (`SE_SHUTDOWN` is granted to `Users`) | No | Yes | **High** | 3 + nonce UI | M4 |
| 13 | OBS control | obs-websocket 5 over the existing `aiohttp` client (no new dependency) | No | Yes | Medium | 4–6 | M4 |
| 14 | Notifications phone → PC | Local toast or overlay; trivial | No | Yes | Low | 2 | M5 |
| 15 | Notifications PC → phone (mirror) | **Platform split.** `UserNotificationListener` needs package identity + consent; unpackaged builds need a `wpndatabase.db` read (unsupported, fragile) | No | Packaged: maybe; portable: **no** | Medium | 6–15 (dual path) | M5 |
| 16 | Automation rules / triggers | 1 Hz evaluator thread, action IDs only, hysteresis + undo (`RuleEngine` shape) | No | Yes | **High** if rules can reach power | 8–12 | M6 |
| 17 | Scheduled actions | `asyncio` timer service in the feature loop, allowlisted IDs | No | Yes | Medium | 3 | M6 |
| 18 | Webhooks (in/out) | `aiohttp` client + a dedicated loopback ingest with its own token | No | Yes | Medium–High (SSRF) | 5–7 | M6 |
| 19 | Home Assistant | REST + WS API, long-lived token in DPAPI | No | Yes | Medium | 5–7 | M6 |
| 20 | Claude Code / Codex / OpenCode sessions | Local hook ingest on 127.0.0.1 + read-only transcript parsing | No | Yes | **High (privacy)** | 10–15 | M7 |
| 21 | GitHub (PRs, actions, notifications) | REST + token; no new dependency | No | Yes | Medium (token) | 4–6 | M7 |
| 22 | AI permission approvals | Approval store with expiry, single-use, high-risk double tap; **local-only** endpoint | No | Yes | **High** | 6–10 | M7 |
| 23 | Dashboard / widget registry | Pure front-end: a `widgets.json`-style catalog + renderer, second JS file | No | Yes | Low | 8–12 | M8 |
| 24 | Dashboard editor / templates | Front-end only, JSON layouts, reuse the existing `LAY`/`S` machinery | No | Yes | Low | 10–15 | M8 |
| 25 | Third-party widgets | Declarative manifest + declared reads + sandboxed iframe on the phone; **no PC execution** | No | Yes | **High** (exfiltration) | 15–25 | M9 |
| 26 | Third-party plugins with PC-side code | Out of scope for this roadmap — would force Option B plus a signing/trust story | — | — | **Very high** | — | not proposed |

---

## 10. Proposed milestone roadmap

Order changes from the brief, and why:

- **M1 gains a mandatory calibration phase** — no gate number is meaningful until a baseline exists.
- **A new M2.5 (permissions & action registry) is inserted before any capability ships.** Without it, M4's power/process features would be exposed through a 6-digit PIN with no grants (S1/S5). It is also the layer M6/M7 depend on.
- **M8 is split into M8a (registry + renderer) and M8b (editor + templates)**, so M3's widgets have somewhere to live before a full editor exists.
- **M10 becomes continuous** (a checkbox per milestone), not a final gate. A Store regression found in M9 is a rewrite.

Each milestone lists: scope · existing files · new modules · dependencies · security · performance · Store · acceptance.

---

### M1 — Performance isolation and regression tests

**Scope.** Build the measurement harness, capture a baseline on both builds, freeze the protected components, and add the four automated gates to CI.

**Existing files.** `server.py` (read-only except two additive instrumentation points, disabled by default via an env flag), `.github/workflows/ci.yml`, `.github/workflows/build.yml`, `test_server.py`.

**New modules.** `tools/perf/probe.py` (headless WS client: 4 virtual phones, 120 Hz, latency + drop + RTT percentiles), `tools/perf/stall.py` (1 ms loop-ticker), `tools/perf/cleanup.py` (200 forced disconnects → assert no stuck state), `tools/perf/inject_timing.py` (opt-in timestamps around the injection call), `tools/perf/report.py` (markdown + JSON output).

**Dependencies.** None new. The headless client can use `aiohttp`.

**Security.** The harness must never inject input into a real session: run with pointer/keyboard injection stubbed by a `ZYNK_PERF_STUB=1` switch that no-ops `send_input`/`pad.update` and records calls instead.

**Performance.** This milestone *is* the performance work. Risk: adding instrumentation to `ws_handler` (must be two `time.perf_counter()` calls behind a flag, and G3 must prove they cost < 10 µs).

**Store.** Run the harness against a test-signed MSIX install, not just the onedir build — that is the only way to discover packaged-path differences early.

**Acceptance.**
1. Baseline recorded for: G1 RTT, G2 p50/p95/p99, G3 stalls, G5 drops, G6 cleanup, G8 throughput, G9 idle cost, G10 cold start, on (a) source run, (b) installer build, (c) test-signed MSIX.
2. `ci.yml` runs G5 + G6 + `py_compile` on every PR in under 3 minutes.
3. A documented list of protected symbols (§3.10) exists in the repo and the harness fails if the hot path gains an un-allowlisted blocking call (static check: AST scan of `ws_handler` for name resolution against an allowlist).
4. The 2–20 ms claim is replaced with measured percentiles, or explicitly labelled "owner observation".

---

### M2 — Feature-service foundation and communication

**Scope.** The in-process supervisor, the bus, the snapshot cache, per-connection feature pump, and the two additive hooks in `server.py`. No user-visible feature yet.

**Existing files.** `server.py` (`make_app`, `ws_handler` tail, `_serve_forever`, `stop_background`), `zynk.py`, `zynk_gui.py`.

**New modules.** `features/__init__.py` (supervisor), `features/bus.py` (version counter + serialised-once frames, modeled on `StateSignal`/`StateFrameCache`), `features/loop_guard.py` (asserts no feature coroutine exceeds its declared budget), `features/errors.py`.

**Dependencies.** None.

**Security.** The bus must be read-only to phones and carry only allowlisted keys; no feature may write to a phone outside its declared channel.

**Performance.** Target: zero measurable change to G1–G6 with the supervisor running and zero features enabled. Wake-ups: exactly one additional 1 Hz timer.

**Store.** No packaging change; verify the feature loop starts and stops cleanly inside the packaged app and that `stop_background` still terminates in < 5 s.

**Acceptance.**
1. Feature frames arrive on a second, per-connection queue; input frames are unaffected in order and latency (G2 unchanged within noise).
2. A feature that raises 1,000 times/s does not affect G1/G3 (error backoff proven).
3. Killing a feature subsystem leaves input fully functional.
4. G9 shows the supervisor costs ≤ 1 thread and ≤ 10 MB.

---

### M2.5 — Capability model, action registry, approvals, audit

**Scope.** Everything from §7.3 that is not UI: per-device grants, allowlisted action IDs with typed schemas, approval nonces, audit log. Also fix S1/S2/S3/S4 (see below).

**Existing files.** `server.py` (`ws_handler` auth block, `issue_device_token`, `check_device_token`, `revoke_trusted_devices`, `/qr` handlers), `zynk_gui.py` (trusted-device UI), `sw.js`/`index.html` (only if the pairing flow changes).

**New modules.** `features/capabilities.py`, `features/registry.py`, `features/approvals.py`, `features/audit.py`, `features/secrets.py` (DPAPI).

**Dependencies.** None (DPAPI via ctypes `crypt32`).

**Security.** This milestone *is* the security work. Recommended included fixes: move token I/O off the loop (S8); stop serving the PIN to unauthenticated clients (S1) — serve it only to `127.0.0.1` with a same-origin/Host check, and keep the QR on the PC screen; add attempt throttling and a 5-minute one-time pairing code (S2, and the PhoneBox shape); add Origin/Host/`Sec-Fetch-Site` checks (S3); add per-device labels + revocation (S4); optional: sign the update manifest (S7).

**Performance.** Registry lookups happen off-loop. Approvals are a dict + timer. The token I/O move is expected to *improve* G3.

**Store.** All of the above are plain Win32/network calls; verify DPAPI works under the packaged identity (it is user-scoped, so it should).

**Acceptance.**
1. Default-deny: a freshly paired device can only send the existing input message set.
2. An unregistered action ID is rejected and audited, with no exception reaching the loop.
3. A power-style action without a valid nonce is refused; the nonce expires in 6 s and is single-use (unit tests).
4. `/qr` no longer returns the PIN to a non-loopback client.
5. 20 wrong PINs in 60 s from one IP → refused for 5 minutes.
6. `audit.log` contains device id, action, result and duration for every non-input action, written off-loop.

---

### M3 — System monitoring and dashboard widgets

**Scope.** CPU/RAM/disk/network (+ optional GPU) snapshots at 1 Hz, delivered to a dashboard view.

**Existing files.** `index.html` (new mode/panel), `manifest.json`, `sw.js` (cache version bump), `server.py` (one new `t` handler).

**New modules.** `features/sysinfo.py`, `features/gpu.py`, `app/features/monitor.js` (front-end), `app/features/widgets/*.js`.

**Dependencies.** Prefer ctypes (no new package). If `psutil` is accepted, pin it and add it to both spec files.

**Security.** Monitoring data is low-sensitivity but reveals usage patterns; gate behind the `monitor` grant, off by default.

**Performance.** 1 Hz, own thread, snapshot cached; the phone receives a frame only when a value changes beyond a deadband, plus a 5 s keepalive. G3 must show no added stalls. **Do not** compute disk/network deltas on the loop.

**Store.** Pure Win32/PDH. Verify PDH counters are readable from the packaged process (they are, but confirm on a clean machine).

**Acceptance.** G2/G3 unchanged vs M2 baseline; dashboards on 4 phones add ≤ 1 % CPU; a missing GPU/PDH counter yields "unavailable" and no error; SW cache version bumped so phones update.

---

### M4 — Advanced PC controls

**Scope.** Audio (per-app mixer, devices, mic), windows, process list/terminate, power, OBS — all as registry actions.

**Existing files.** `server.py` (system-panel handlers as the pattern), `index.html` (System panel), `zynk_gui.py` (grants UI).

**New modules.** `features/audio.py`, `features/windows.py`, `features/processes.py`, `features/power.py`, `features/integrations/obs.py`.

**Dependencies.** None (all ctypes COM + `aiohttp` for obs-websocket).

**Security.** Grans + allowlists + nonces (§7.3). Process termination restricted to a user-curated allowlist; power behind nonces; OBS credentials in DPAPI.

**Performance.** All calls are blocking Win32/COM → **dedicated executor**, never the default pool, never the loop. Each action has a 2 s timeout. G1 must be unaffected while a sound-device enumeration runs (a known-slow call).

**Store.** Verify `IPolicyConfig` and session enumeration inside the packaged app; confirm obs-websocket to `127.0.0.1` is not blocked by the packaged firewall profile (loopback normally is not).

**Acceptance.** Every action refused without its grant; audit entries for all; 1,000 mixer calls in 60 s leave G3 clean; killing a non-allowlisted process is refused; shutdown requires the nonce and is logged; OBS down → "unavailable" rather than an error.

---

### M5 — Notifications

**Scope.** Phone → PC (easy) and PC → phone (the hard half). Ship the first; make the second an explicitly optional, feature-detected integration.

**Existing files.** `index.html` (notification centre), `server.py` (bus), `server.py:1473-1810` as the SMTC pattern to copy.

**New modules.** `features/notifications.py`, `features/notifications_win.py` (packaged listener path), `app/features/notifications.js`.

**Dependencies.** WinRT projection (`winrt-Windows.UI.Notifications.Management`) **only** on the packaged path — add to `hiddenimports` conditionally and keep it optional, like SMTC.

**Security.** Notification content routinely contains 2FA codes, names, addresses. Never send to a device without the `notifications` grant; redact by default; never store on disk beyond the ring buffer.

**Performance.** Listener callbacks arrive on WinRT threads; coalesce, bounded queue, drop-oldest. Never on the loop.

**Store.** **This is the milestone most likely to diverge.** Verify `UserNotificationListener.RequestAccessAsync` behaviour: (a) packaged, (b) portable build on the same machine. If the portable path cannot work, ship the feature packaged-only and say so in the UI.

**Acceptance.** Packaged and portable builds each report their actual capability at runtime; a denied consent leaves the rest of the app untouched; G3 clean with 50 notifications/min; no notification content in the audit log.

---

### M6 — Automation

**Scope.** Rules over the M3/M4 snapshots with allowlisted action IDs, hysteresis, cooldowns, "while active" undo, plus scheduled actions and webhooks/HA as rule sources/sinks.

**Existing files.** `features/bus.py` (events), `features/registry.py` (actions), `index.html` (rule editor).

**New modules.** `features/automations.py` (1 Hz evaluator, `RuleEngine` shape), `features/scheduler.py`, `features/integrations/webhooks.py`, `features/integrations/homeassistant.py`.

**Dependencies.** None.

**Security.** A rule is a *stored capability*. It may only use action IDs already granted to the authoring device, and an edit re-checks the grants. Webhook ingest gets its own token, its own port/host binding, a body cap (PhoneBox's 65,536-byte lesson), and strict type validation (their audit found exactly this class of bug twice).

**Performance.** One thread, 1 Hz, hysteresis (`CPU`-style conditions need a sustain window), and a cooldown per rule. Rule evaluation must never call a blocking action directly — it enqueues to the action executor. Budget: ≤ 2 ms per full evaluation.

**Store.** No new API surface. Verify the HA/Webhook HTTP client is not blocked outbound from the packaged app.

**Acceptance.** 100 rules evaluate in ≤ 2 ms; a rule cannot fire an action the device lacks; disabling a rule undoes "while active" effects; a webhook with a 1 MB body is refused without touching the loop; SSRF tests (metadata IP, redirects, `file:`) refused.

---

### M7 — Developer companion

**Scope.** Session/quota cards for Claude Code, Codex, OpenCode; GitHub PR/actions; AI permission cards.

**Existing files.** `index.html`, `features/bus.py`, `features/approvals.py`.

**New modules.** `features/devtools/sessions.py`, `features/devtools/hooks.py` (localhost-only ingest), `features/devtools/github.py`, `features/devtools/ai_approvals.py`.

**Dependencies.** None (local HTTP ingest + REST).

**Security.** Highest-privacy feature in the product: transcripts contain code, paths, secrets, prompts. Off by default; localhost-only ingest with a per-install token; per-project allowlist; redaction of common secret patterns before anything reaches the phone; retention cap; approvals single-use + expiring + server-side countdown; "allow always" requires a minimum delay and shows the exact pattern it would save.

**Performance.** File/transcript reads on a dedicated thread with debounce; never a `ReadDirectoryChangesW` callback that runs Python work inline. Budget: ≤ 1 wake-up/s per active session.

**Store.** No new API. Verify the loopback ingest port binds and is reachable only from localhost in the packaged build.

**Acceptance.** No transcript content leaves the PC without the grant; a stolen phone token cannot approve an AI permission from a device without the `devtools` scope; approvals expire; 500 hook events/min leave G3 clean; GitHub token never appears in logs or audit.

---

### M8a — Widget registry and renderer

**Scope.** A declarative catalog (type, category, size constraints, option schema — `widgets.json` shape) and a renderer, with a small built-in widget set on top of M3/M4/M5 data.

**Existing files.** `index.html` (mode shell + settings).

**New modules.** `app/features/catalog.js`, `app/features/dashboard.js`, `app/data/widgets.json`.

**Dependencies.** M3 (minimum data source); the M2.5 grant model.

**Security.** No PC-side execution. Widget options are data, rendered as text. Only bus channels already granted are reachable, so a widget can never widen its own access.

**Performance.** The real risk is the phone: more DOM, more rAF loops. Rule: at most one rAF loop for the whole dashboard, offscreen widgets suspended, and a hard cap on live widgets per page. G11 governs; G1/G2 must be unchanged when the dashboard is open.

**Store.** Front-end only; identical in both builds.

**Acceptance.** 30-widget page at 60 fps on a mid-range phone; G11 within +150 ms; a layout referencing a missing widget type degrades to a placeholder and never deletes the layout (PhoneBox's normalisation lesson).

---

### M8b — Dashboard editor and templates

**Scope.** Grid layout editing, per-page JSON, templates (`templates.json` shape), import/export, reusing the existing `LAY`/`S` persistence rather than adding a second store.

**Existing files.** `index.html` (`LAY`/`S` persistence), `app/features/dashboard.js`.

**New modules.** `app/features/editor.js`, `app/data/templates.json`.

**Dependencies.** M8a.

**Security.** Imported layouts are untrusted input: validate against the catalog, ignore unknown types, never evaluate strings. An imported file can only reference widgets that already exist.

**Performance.** Editor-only, but entry and exit must not leak rAF loops or listeners — G9 (idle cost) and G10 (cold start) apply.

**Store.** Front-end only; identical in both builds.

**Acceptance.** Import/export round-trips byte-stable; an unknown widget type survives save/load as a placeholder; editor adds <50 ms to cold start; no layout is ever silently dropped.

---

### M9 — Secure third-party extensions

**Scope.** Declarative widget packages only.

**New modules.** `features/plugins/manifest.py` (strict schema, unknown field = error), `packages.py` (zip/folder ingest with caps, path-traversal defence, hash-pinned approval), `app/features/plugin-frame.js` (sandbox + CSP + MessageChannel handshake + rate limits).

**Dependencies.** None.

**Security.** Adopt PhoneBox's stage-1 model and its honesty: declared reads (`pc`, `audio`, `media`, `notifications`), installed-off, approval hash, no `exec`/`http`/secrets, and a documented residual exfiltration risk (WebRTC/DNS). Refuse manifests that ask for anything beyond the vocabulary, rather than ignoring the field.

**Performance.** Bundles are built once per revision and served as one response; a bundle never touches the input process beyond the existing bus snapshot.

**Store.** Partnership/certification question: third-party content inside a Store app is allowed, but the Store listing must describe it. Verify no policy issue with user-installed bundles in a packaged app (writes go to `%LOCALAPPDATA%`).

**Acceptance.** A zip with `..`, an absolute path, a symlink, or a 5 MB entry is refused; an unknown manifest field is refused with a stable code; a changed file switches the plugin off; a plugin cannot reach `/api`; only declared reads arrive; a navigation attempt pauses the plugin on that phone; the install dialog states what it reads in words.

---

### M10 — Store and non-Store release verification

**Scope.** A per-release checklist run on both artefacts, automated where possible.

**Existing files.** `msix/build_msix.bat`, `.github/workflows/build.yml`, `release.ps1`.

**New modules.** `.github/workflows/store.yml` (build + sign-test + smoke the packaged app), `tools/release/checklist.md`.

**Acceptance.** For **each** of source, installer, portable, test-signed MSIX: pairing works; firewall behaviour documented; input latency within G2; every feature reports its real availability; no elevation on start; updater correctly disabled in MSIX and enabled elsewhere; G6/G7 pass; uninstall leaves no firewall rule (desktop) and no package residue (Store).

---

## 11. Major technical unknowns requiring owner decisions

| # | Question | Why it matters | What would settle it |
|---|---|---|---|
| U1 | **Is the 2–20 ms figure acceptable as a written baseline, or must the product's public claims be replaced with measured percentiles?** | Every gate in §4.3 is relative to it | M1 measurement |
| U2 | **Is the public DNS/ACME path (`0009847.xyz`) part of the product, or an optional convenience?** | It contradicts "no cloud", and ties the product to the author's infrastructure and Let's Encrypt rate limits | Owner decision + disclosure text |
| U3 | **Does the Store listing tolerate requiring a third-party kernel driver (ViGEmBus)?** | If not, the Store build is mouse/keyboard/pen only and the feature story must be positioned accordingly | Partner Center/pre-certification question |
| U4 | **Is PC→phone notification mirroring a required feature?** | It is the only planned capability with a genuine packaged/unpackaged split (§6.2) | Owner decision; if optional, ship packaged-only |
| U5 | **Are temperature readings required?** | Only achievable with a kernel driver → violates the Store and no-admin rules | Owner decision; recommend "external integration only" |
| U6 | **May a new runtime dependency be added (e.g. `psutil`)?** | ctypes-only keeps the portable/MSIX footprint and licensing simple; `psutil` is faster to build | Owner decision |
| U7 | **What is the product licence, and does it permit third-party widgets?** | Blocks M9 and any Store listing terms | Owner decision; a LICENSE file |
| U8 | **Should the input transport move to WebRTC?** | The `feat/webrtc-spike` results (p95 2.27 ms control RTT, 120 Hz zero loss, +~108 MB build) are promising but only validated in automation, never on a real phone | Keep as a separate decision; **do not** couple it to M1–M4 |
| U9 | **Is elevated operation ever acceptable for a feature, or is the firewall fixer the last exception?** | Determines whether M4's process control can ever touch elevated targets | Owner decision |
| U10 | **Should pairing move to the one-time-code model (PhoneBox shape), replacing the 6-digit PIN?** | It is the cleanest fix for S1/S2, but it changes the UI, the QR payload and the docs | Owner decision in M2.5 |
| U11 | **What is the supported OS floor for new features?** | Some audio/notification APIs differ on Windows 10 1809 (the manifest's `MinVersion`) | Owner decision; test matrix |
| U12 | **Do ARM64 Store builds matter?** | The manifest is x64-only while CI builds ARM64 portables | Owner decision; manifest change |

---

## 12. Recommended next step

**Do M1 only.** Build the measurement harness, capture the baseline on the three artefacts (source, installer, test-signed MSIX), and freeze the protected components with a CI check that fails when the hot path grows.

Reasons, in order of weight:

1. **Every later milestone's acceptance criterion depends on G2/G3**, and neither can be evaluated today. Without M1, "we added a 1 Hz monitor and latency is fine" is an opinion.
2. **M2.5 (permissions) must land before any capability**, and it is much easier to justify once you can point at a measured baseline plus the S1/S2 findings. Doing M4 first would expose power control behind a PIN that any LAN device can read from `/qr`.
3. **M1 is cheap and reversible.** It adds a `tools/perf` package and two flag-gated timestamps. If the product direction changes, nothing in the input engine has moved.

Concretely, the first three deliverables of M1 should be:

1. `tools/perf/probe.py` + `stall.py` producing the baseline table for G1, G2, G3, G5, G8, G9, on a wired and a 5 GHz Wi-Fi run, with 1 and 4 phones.
2. A written statement replacing or confirming the 2–20 ms claim with percentiles, and a list of what remains unmeasured (real phone, iOS Safari, guest Wi-Fi, Tailscale).
3. A CI job (3-minute budget) running G5/G6 plus the "protected symbols unchanged" static check, so the freeze is enforced rather than remembered.

---

## Appendix A — Files inspected

`AGENTS.md`, `README.md`, `BUILDING.md`, `RELEASING.md`, `SIGNING.md`, `README-EXE.txt`, `.gitignore`, `requirements.txt`, `version.py`, `server.py`, `zynk.py`, `zynk_gui.py`, `updater.py`, `test_server.py`, `index.html`, `sw.js`, `manifest.json`, `zynk.spec`, `zynk_portable.spec`, `installer.iss`, `build_exe.bat`, `release.ps1`, `make_report.py`, `make_icons.py`, `make_version_info.py`, `make_update_manifest.py`, `msix/AppxManifest.xml`, `msix/build_msix.bat`, `msix/generate_assets.py`, `.github/workflows/ci.yml`, `.github/workflows/build.yml`, `.github/scripts/prepare_vgamepad_arm64.py`, `docs/index.html`; git history and diffs for `main`↔`msix` and `origin/feat/webrtc-spike`; PhoneBox: repository metadata, file tree, `RequestGate.cs`, `Pairing.cs`, `PhoneAccess.cs`, `StateSignal.cs`, `StateFrameCache.cs`, `RuleEngine.cs` (head), `ControlDeck.Models.cs`, `ControlDeck.Leases.cs`, `ApprovalStore.cs` (head), `PluginManifest.cs` (head), `widgets.json`, `templates.json`, `docs/FULL-SYSTEM-AUDIT.md`, `docs/PLUGINS-DESIGN.md`.

Deliberately not read: `.venv/`, `__pycache__/`, `dist/`, `build/`, `*.log`, binary drivers, `Zynk_Audit_Report.pdf`, generated PNGs.

## Appendix B — Evidence index for the ten most load-bearing claims

| Claim | Evidence |
|---|---|
| All input injection runs on one asyncio loop, inline | `server.py:2368-2596`; no `await` in the `m`/`s`/`rs`/`b`/`ax`/`mb`/`pen`/`w`/`key` branches |
| Blocking work is already offloaded for brightness/text/clipboard | `server.py:2429`, `:2439`, `:2570`, `:2582` |
| Watchdog releases all held input after 5 s of silence | `server.py:2174`, `:2336-2344`, `:2306-2323` |
| `/qr` discloses the pairing PIN without authentication | `server.py:2083-2111`, PIN at `:2106` |
| No pairing attempt throttling | `server.py:2217`, `:2243`, `:2177` |
| Device-token check does disk I/O on the event loop | `server.py:2227`, `:2245`, `:561-573` |
| The Store build is full-trust MSIX with only `runFullTrust` | `msix/AppxManifest.xml:45-48`, `:50-65` |
| The Store build ships no driver installer and never elevates | `zynk.spec:50-59`, `zynk.py:875-881`, `build_msix.bat:122-139` |
| CI runs only `py_compile`, and no workflow builds the MSIX | `.github/workflows/ci.yml:14-19`; no `msix` match in `.github/workflows/*` |
| The LAN IP and a permanent device id are posted to a third-party service | `server.py:171-173`, `:275-303`, `:2886` |
