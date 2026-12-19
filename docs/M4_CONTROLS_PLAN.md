# M4.0 — PC Controls: feasibility & implementation plan

**Status:** plan only. No code changed, no dependencies added, no commits.
**Predecessor:** M2.5 (feature capability & authorization layer) is in place and green.
**Explicitly skipped:** M3 (monitoring / telemetry dashboard).
**Out of scope for this milestone:** networking, pairing, DNS, certificates, and the real-time input path.

---

## 0. Executive summary

M4 is **feasible without new dependencies, without elevation, and without a change to the
MSIX manifest**. Every control below is reachable through Win32 or COM APIs that the
process can already call; the repository even ships a working ctypes-COM layer
(`server.py:1223-1400`) and a working WMI brightness implementation
(`server.py:1378-1497`) that M4 can lift directly.

The work is **not** mostly Windows API work. It is mostly:

1. Closing three protocol/architecture gaps that the M2.5 framework does not yet have
   (§2), the largest being that **feature actions currently cannot return data to the
   phone** — a window list or a volume level has nowhere to go.
2. Deciding what the capability set should say (one new id: `display`).
3. Wiring the registry, which is **currently empty** — no action has ever been
   registered (§2, G2).
4. Registering the new modules in **both** PyInstaller specs and the MSIX staging
   (the Store build is not built by CI, so a missing submodule fails at runtime, not
   at build time).

One finding changes the framing of the milestone and is stated up front:

> **The requested volume, mute and media controls already exist today, on the
> ungated input path.** `EXTENDED_KEYS` (`server.py:1002-1006`) and `_SPECIAL_VK`
> (`server.py:1019-1021`) already map VK `0xAD`–`0xB3` (mute, volume down/up, next,
> previous, play/pause, stop) and `press_key` injects them via `keybd_event`
> (`server.py:1050-1068`). The `combo` message accepts **any** VK list from a paired
> phone (`server.py:3075-3082`), and macro `keys` steps accept any `0..255`
> (`server.py:2023-2042`). Brightness likewise exists today as the `sysbright`
> message (`server.py:2926-2956`) with **no capability check**.
>
> So M4 does not *give* the phone volume/media control — it gives it **absolute**
> volume, **per-app** volume, **state reporting**, an **audit trail**, and a
> **grant** over controls that were previously unconditional. The honest framing is
> "M4 governs controls that already existed", not "M4 adds control".

---

## 1. What already exists (the leverage)

| Asset | Location | How M4 uses it |
|---|---|---|
| ctypes COM scaffolding — `GUID`, `_VARIANT`, `_vt()` vtable helper, `_Apartment` (per-call `CoInitializeEx`), `_bstr`, `_rel` | `server.py:1223-1400` | The COM work in `features/audio.py` is the hard part, and **it already exists**. Port it into the feature package rather than re-deriving it. |
| WMI brightness read/write (`root\wmi`, `WmiMonitorBrightness`, `WmiMonitorBrightnessMethods::WmiSetBrightness`) | `server.py:1378-1497` | Internal-panel brightness, no admin, no new package. Move behind the feature registry as `display.brightness_*`. |
| Media/volume VK table + extended-key injection | `server.py:1002-1006`, `1019-1021`, `1050-1068` | The always-works media transport path (`media.*`). |
| Dedicated feature executor — 2 workers, bounded queue of 64, daemon threads, 2 s timeout | `features/__init__.py` (`FeatureExecutor`) | Every blocking M4 call goes here. **Never** the default pool (the legacy `sysbright` path does use `run_in_executor(None, ...)` — `server.py:2953` — which is risk R3 in `M3_ARCHITECTURE_AUDIT.md`; M4 must not copy that). |
| Registry with typed/bounded schemas, mandatory `cap`, optional `requires_approval` | `features/registry.py` | The action surface. Schemas are `(type, min, max)` / `(type, min, max, optional)` / bare `bool`; strings capped at 4096; no coercion. |
| Capability store — default-deny, fingerprint-keyed, owner-controlled | `features/capabilities.py` | The grant surface. Owner API: `server.grant_feature_capability` / `revoke_feature_capability`. |
| Approval nonces — 6 s TTL, 1.5 s arm delay, bound to (action, device, connection) | `features/approvals.py` | The confirmation surface for destructive actions. |
| Audit — append-only JSONL, off-loop daemon thread, bounded queue, 16 MB rotation | `features/audit.py` | Every action is already audited by the framework (action id, device id, result, duration, reason). |
| Snapshot/broadcast bus — `{"t":"feat","k":channel,"v":...,"n":version}`, per-connection, thread-safe | `features/bus.py`, `FeatureService.publish` | Push channel for *state* (volume level, active window, brightness) — **no protocol change needed**. |
| Owner grants card (Tk) — device list, capability list, Allow/Remove, current grants | `zynk_gui.py` | The owner surface for M4 grants. It is **data-driven** from `server.feature_capabilities()`, so a new capability id appears with **no UI code change**. |
| `runFullTrust` MSIX package | `msix/AppxManifest.xml:45-48` | The Store build runs outside the AppContainer with the same Win32/COM/WMI reach as the desktop build. **No manifest change is needed for any control in this plan.** |

---

## 2. Gaps that must close before the first control ships

### G1 — Feature actions cannot return data (blocker)

`FeatureService._ack` (`features/__init__.py`) builds exactly
`{"t":"act_ack","id":...,"ok":bool,"e":reason?,"n":nonce?}`. There is **no payload
field**. A window list, a volume level, an app-volume map or a per-app session list
has nowhere to go.

Two complementary fixes, both small:

- **State → push.** Use the existing bus: a handler calls
  `FEATURES.publish("volume", {...})`; the bus emits `{"t":"feat","k":"volume","v":...,"n":version}`
  to every attached connection. This needs **no protocol change** and is already
  thread-safe (`loop.call_soon_threadsafe`), so a handler on the feature executor can
  publish safely. Use it for *current state*: master volume, mute, brightness, active
  window, media state.
- **Query results → response payload.** The query answer travels back over the same
  per-connection channel, on a **separate frame type** so the acknowledgement stays
  instant (see "M4.1 — implemented" below).

*Acceptance:* a `window.list` action returns a bounded payload; an oversized payload
is refused with a short code; the `feat` snapshot channel carries volume/brightness
state with correct version increments.

#### M4.1 — implemented: the `act_result` frame

M4.1 closes the *query results* half of G1 with **two frames, not one**:

| frame | meaning | when |
|---|---|---|
| `act_ack` | "your request was accepted" | sent by the dispatcher, immediately, **byte-identical to before** |
| `act_result` | "the action ran, and here is what it produced" | sent by the feature executor, after the handler returns |

The shape is `{"t":"act_result","id":<action id>,"ok":true,"v":{...}}`, and on failure
`{"t":"act_result","id":...,"ok":false,"e":"failed"|"bad_result"|"not_granted"|"unknown_action"}`
with **no `v` key**. The same `id` that identifies the request identifies its result.

Why a separate frame rather than `act_ack.v`:

- The dispatcher never waits for a handler, so the acknowledgement cannot be delayed
  by a slow or hung handler. The ack means *accepted*; the result means *finished*.
- An old client that only knows `act_ack` ignores the unknown frame type and keeps
  working exactly as before.
- The ack keeps its exact fields, values and timing — no `v`, no new key.

The ordering (ack before result) is guaranteed by a per-request `threading.Event`
gate: the executor job waits on the gate until the dispatcher has scheduled the ack.
The gate is set on every path, so a worker can never be left waiting.

A handler's return value decides what happens:

| return value | outcome |
|---|---|
| `None` | **no result frame at all** — the ack is the whole answer (old behaviour, exactly) |
| a JSON object | the object is validated and sent as `v` (`{}` is a valid result) |
| anything else | `ok:false`, `e:"bad_result"` — the action still ran, only the answer is missing |

Validation (`features/results.py`) is a hard cap plus a structure check, all on the
server side: the top level must be a JSON object; the encoded frame may not exceed
**4096 UTF-8 bytes**; nesting is capped at 6 levels; 512 nodes; 64 keys per object;
64 characters per key; 1024 characters per string; non-finite floats (`NaN`,
`Infinity`) and non-string keys are refused; circular references are refused.

The payload is **never written to the audit log** — audit reasons are fixed,
server-written phrases, and a handler exception still records only its exception
*type*. The existing capability check, schema check, approval nonce and device
authorization all run before the handler, and the authorization is re-checked on the
executor thread, so the response path is not a way around any of them.

*Known limitations (M4.1):* `id` alone correlates a result with its request, so two
concurrent requests for the same action id are indistinguishable; a hung handler
produces no result frame ever, so the phone must apply its own timeout.

### G2 — The registry is empty; there is no registration wiring (blocker)

`FEATURES.register` exists (`features/__init__.py:242-268`) and is exercised only by
tests. `server.py::_feature_startup` (`server.py:3346-3364`) starts the service but
registers **nothing**.

Recommendation: a thin aggregator, `features/controls.py`, exposing
`register_all(service)`, called from `_feature_startup` **after** `FEATURES.start(...)`.
Each control area is its own module, flat, matching the existing layout and the audit's
naming (`features/{audio,windows,power}.py` in `M3_ARCHITECTURE_AUDIT.md:542-554`):

```
features/controls.py     register_all(service) — the only entry point
features/audio.py        master volume, mute, per-app sessions
features/display.py      internal-panel brightness (+ DDC/CI later)
features/media.py        transport keys + optional SMTC session state
features/windows.py      window list, active window, focus/minimize/close
features/power.py        lock, sleep, restart, shutdown, abort
```

Each module exposes a `register(service)` and a pure `handle_*` function, so every
handler is unit-testable without a WebSocket.

*Guard note:* `tools/perf/protected_symbols.py` polices `ws_handler` (HOT_PATH) and
`execute_macro` (MACRO_PATH) only (`protected_symbols.py:370-387`). `features/*.py` is
**not** policed, and registration happens in `_feature_startup`, which is not in the
hot path — so the tripwire stays green without new allowlist entries. If any M4 call
ever lands inside `ws_handler`, it must be registered with a note first.

### G3 — Residual ungated equivalents (must be decided, not ignored)

Today a paired phone can already: mute/volume/media via `combo` (`server.py:3075-3082`),
inject any VK via `key`/`macro`, and set brightness via `sysbright`
(`server.py:2926-2956`). M4's grants therefore **do not** gate volume/mute/media/
brightness in practice.

Three options, and the milestone should pick one explicitly:

- **(a) Accept and document.** M4 grants govern the *new* surfaces (absolute volume,
  per-app volume, window management, power). The legacy equivalents stay as they are.
  Cheapest; honest; the grants card is then best-effort for those four controls.
- **(b) Gate the legacy `sysbright` only.** It is a single, well-contained message
  handler, and brightness is a *system setting* rather than controller input. But it
  lives in `ws_handler` — the guarded hot path — so this needs an M1-style guard
  registration and is explicitly out of scope for M4.
- **(c) Defer to a dedicated milestone.** "Close the ungated equivalents" becomes its
  own milestone with its own guard registration and its own tests.

**Recommendation: (c), with (a) documented now.** M4 does not touch the input path
(this milestone's constraint), and shipping a half-gated volume control would be
worse than an honestly-labelled one.

### G4 — The capability set has no id for display control

`CAPABILITIES` (`features/capabilities.py:37-44`) is a closed set:

| id | current description | fit for M4 |
|---|---|---|
| `monitor` | "Read machine telemetry (CPU, RAM, disk, network)." | **Read-only** by description. Brightness is a *write*. |
| `pc` | "Inspect the PC (window list, focus, processes)." | Right home for windows; description should be widened to include management. |
| `audio` | "Control audio devices and per-app mixers." | Exactly right for volume/mute/per-app. |
| `power` | "Change the PC's power state (lock, sleep, restart)." | Right home; add shutdown. |
| `automation` | "Create and edit automation rules." | M6, not M4. |
| `notify` | "Mirror PC notifications to the phone." | M5, not M4. |

**Recommendation: add exactly one id — `display` ("Change display settings
(brightness)").** Rationale and blast radius:

- `monitor` is explicitly a *read* capability; putting a display **write** under it
  would make the grant card lie.
- Adding an id is cheap and backward-compatible: the store validates against
  `CAPABILITIES` (`features/capabilities.py:199-204`) and scrubs unknown ids on load
  (`:119-148`), so old `capabilities.json` files stay valid; the Tk grants card is
  driven by `server.feature_capabilities()` → `CAPABILITIES.items()`, so **the new id
  appears in the UI with no UI change**; `CAPABILITY_LABELS` needs one matching entry.
- Do **not** add ids for media or windows: `audio` and `pc` already cover them, and
  capability sprawl makes the grant card unreadable.

Widen the `pc` **description** to "Inspect and manage the PC (window list, focus,
minimize, close)". The id set is what the store validates; the description is
cosmetic.

### G5 — Packaged-build divergence

`zynk.spec:23-53` and `zynk_portable.spec` list `features.*` in `hiddenimports`
explicitly, and the Store build is **not** built by CI
(`M3_ARCHITECTURE_AUDIT.md:452-458`, risk R7). Every new `features/*.py` must be added
to **both** spec files and to the MSIX staging script (`msix/build_msix.bat`), or the
Store build fails at runtime rather than at build time.

---

## 3. Proposed action surface

Action ids must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` (`features/registry.py`).
Schemas use the registry's tuple form; the phone sends no free-form dicts.

| Action id | Capability | Schema | Approval (nonce) | Notes |
|---|---|---|---|---|
| `audio.volume_get` | `audio` | — | no | Returns master scalar + mute. |
| `audio.volume_set` | `audio` | `level: (int, 0, 100)` | no | Absolute. |
| `audio.mute_set` | `audio` | `muted: bool` | no | Absolute. |
| `audio.apps_list` | `audio` | — | no | Audio sessions: pid + process name + volume. |
| `audio.app_volume_set` | `audio` | `app: (str, 1, 64)`, `level: (int, 0, 100)` | no | `app` is a **server-issued opaque id**, not a free-form path. |
| `display.brightness_get` | `display` | — | no | Internal panel only. |
| `display.brightness_set` | `display` | `pct: (int, 0, 100)` | no | Internal panel only. |
| `media.transport` | `audio` | `cmd: (str, 1, 16)` | no | `play`/`pause`/`next`/`prev`/`stop` — enum via schema, not a shell word. |
| `media.state` | `audio` | — | no | From SMTC when the optional WinRT projection is present; otherwise `unavailable`. |
| `window.list` | `pc` | — | no | Opaque ids + titles. |
| `window.active` | `pc` | — | no | Foreground window. |
| `window.focus` | `pc` | `target: (str, 1, 32)` | no | Opaque server-issued id. |
| `window.minimize` | `pc` | `target: (str, 1, 32)` | no | Opaque id. |
| `window.restore` | `pc` | `target: (str, 1, 32)` | no | Opaque id. |
| `window.close` | `pc` | `target: (str, 1, 32)` | no | Opaque id; see §6.4. |
| `power.lock` | `power` | — | no | Non-destructive. |
| `power.sleep` | `power` | `delay_s: (int, 5, 60)` | **yes** | Disruptive; per-request confirmation. |
| `power.restart` | `power` | `delay_s: (int, 5, 60)`, `reason: (str, 0, 120, True)` | **yes** | Destructive; per-request confirmation + native cancel dialog. |
| `power.shutdown` | `power` | `delay_s: (int, 5, 60)`, `reason: (str, 0, 120, True)` | **yes** | Destructive; per-request confirmation + native cancel dialog. |
| `power.abort` | `power` | — | no | Cancels a pending shutdown/restart during the delay window. |

**Why `media` maps to `audio`:** the OS media session is playback control, which is the
audio domain, and `audio`'s description already covers "audio devices and per-app
mixers". A separate `media` id would fragment the grant card for no gain.

**Why `window.close` gets no nonce:** it requires the `pc` grant, which the owner
chose deliberately, and it is reversible (the app can be relaunched). If the owner
wants per-request confirmation for it, it is one flag (`requires_approval=True`).

**The `target` / `app` arguments must be opaque server-issued ids, not HWNDs, PIDs or
paths.** See §6.4 (HWND reuse) and §6.6 (no free-form strings reaching the OS).

---

## 4. Feature-by-feature feasibility

### 4.1 System volume and mute — **immediately feasible**

| | |
|---|---|
| **API** | **Absolute (recommended):** COM — `IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender, eConsole)` → `IAudioEndpointVolume::Get/SetMasterVolumeLevelScalar` and `Get/SetMute`. **Relative (fallback):** `keybd_event(VK_VOLUME_UP/DOWN/MUTE = 0xAF/0xAE/0xAD)` — already in the repo. |
| **Capability** | `audio` |
| **Privilege** | None. No admin, no service, no driver. |
| **Packaged** | Works identically in desktop, portable and MSIX (`runFullTrust`). |
| **Dependencies** | None — ctypes COM only, reusing `server.py:1223-1400`. |
| **Verdict** | **Feasible now.** ~200-300 lines of ctypes COM. |

Notes:
- **Do not use `waveOutSetVolume`.** It controls the *waveOut* device volume for the
  calling process, not the system mixer. It is a classic false friend; the system
  master volume needs `IAudioEndpointVolume`.
- The COM interface GUIDs/IIDs (`IAudioEndpointVolume`, `IAudioSessionManager2`,
  `IAudioSessionControl2`, `ISimpleAudioVolume`) **must be copied from the Windows SDK
  headers** (`mmdeviceapi.h`, `audioclient.h`) and verified, not typed from memory.
  The repo's `_guid()` helper (`server.py:1239-1241`) parses CLSID/IID strings, so a
  wrong GUID surfaces immediately as a failed `CoCreateInstance` — but it still wastes
  an afternoon.
- Absolute volume is the real win over the legacy path: the legacy path can only step
  by 2% and cannot report the current level.
- Endpoint enumeration (choosing a non-default output device) is a natural follow-up
  but adds the `IPolicyConfig` undocumented-API surface; **defer it**. Default endpoint
  only in M4.

### 4.2 Per-application volume — **feasible, with caveats**

| | |
|---|---|
| **API** | COM — `IMMDeviceEnumerator::Activate(IAudioSessionManager2)` → `GetSessionEnumerator` → `IAudioSessionControl2::GetProcessId` → `IAudioSessionVolume::SetVolume` / `ISimpleAudioVolume::SetVolume`. |
| **Capability** | `audio` |
| **Privilege** | None for the current user's own sessions. |
| **Packaged** | Identical in all builds. |
| **Dependencies** | None. |
| **Verdict** | **Feasible now**, but only for sessions the current desktop user owns. |

Caveats to design around, not discover later:
- **Session ≠ process.** A browser or a game may own several sessions. Group by PID
  and present one row per PID with the aggregate volume.
- **Some sessions cannot be controlled.** Protected/system audio, some UWP/Store apps,
  and anything running in session 0 are not controllable from a desktop app. These
  must appear as **"unavailable"**, never as an error and never as a silent no-op.
- **Enumeration is information disclosure.** `audio.apps_list` reveals which processes
  are producing audio. It is behind the `audio` grant, but it is also *PC state*; if
  the owner considers that sensitive, it belongs under `pc` instead. **Decision
  needed** (see §11).
- Windows 11's own mixer UI is a separate implementation; there is no supported API
  to make an app appear in it.

### 4.3 Display brightness — **immediately feasible (internal panels only)**

| | |
|---|---|
| **API** | **Internal panel (already implemented):** `root\wmi` → `WmiMonitorBrightness` (read) and `WmiMonitorBrightnessMethods::WmiSetBrightness` (write) — `server.py:1378-1497`. **External monitors:** DDC/CI — `EnumDisplayMonitors` → `GetPhysicalMonitorsFromHMONITOR` (dxva2.dll) → `SetVCPFeature(hMonitor, 0x10, value)`. |
| **Capability** | `display` (new id — see §2, G4) |
| **Privilege** | None for internal panels. |
| **Packaged** | Identical in all builds. |
| **Dependencies** | None. |
| **Verdict** | **Feasible now** for internal panels; **external monitors are a separate, partial-capability tier.** |

- The internal-panel implementation is already proven in this codebase and returns
  `None` on machines with no WMI backlight (desktops, most external monitors) — that
  "unavailable" path must be preserved verbatim.
- **DDC/CI is unreliable**: many monitors, KVM docks and USB-C hubs ignore VCP code
  `0x10`. Treat it as best-effort per monitor, report per-monitor success/failure,
  and never claim success for a monitor that did not acknowledge. Recommend shipping
  internal-panel brightness in M4 and **deferring DDC/CI** to a follow-up, because a
  half-working external-monitor path is a support burden.
- Brightness is the clearest case for the `display` capability: it is a *write* to a
  system setting, and `monitor` is explicitly a read capability.

### 4.4 Media controls — **immediately feasible (two tiers)**

| | |
|---|---|
| **API** | **Tier 1 (always works):** VK media keys `0xB0` (next), `0xB1` (previous), `0xB2` (play/pause), `0xB3` (stop) via `keybd_event` — already implemented (`server.py:1002-1006`, `1019-1021`, `1050-1068`). **Tier 2 (richer):** WinRT `GlobalSystemMediaTransportControlsSessionManager` → `GetCurrentSession()` → `Play()/Pause()/SkipNext()/SkipPrevious()`. |
| **Capability** | `audio` |
| **Privilege** | None for Tier 1. Tier 2 needs the media-session APIs, which are user-scoped. |
| **Packaged** | Tier 1 identical everywhere. Tier 2 depends on the optional WinRT projection packages being present — see below. |
| **Dependencies** | **None new.** The optional `winrt-runtime` / `winrt-Windows.Media.Control` / `winrt-Windows.Storage.Streams` packages are already referenced in `requirements.txt` (as an optional comment, lines 14-17), dynamically imported at `server.py:1533-1536`, and listed in `zynk.spec:77` `hiddenimports`. |
| **Verdict** | **Tier 1 feasible now. Tier 2 feasible as an optional, feature-detected enhancement.** |

- Tier 1 is the transport control that always works, with or without the projection
  packages — exactly the fallback the existing Now Playing bridge already uses.
- Tier 2 gives play/pause/skip *against the actual OS session*, which is better
  behaved than synthetic media keys on some apps. It must **degrade to Tier 1** when
  the projection is absent, and report `unavailable` for `media.state` (the existing
  bridge already prints exactly this message when the projection is missing —
  `server.py:1670`).
- **Do not add the projection packages as hard requirements.** They stay optional; a
  packaged build that includes them (via `hiddenimports`) gets richer behaviour, a
  dev checkout without them gets Tier 1.

### 4.5 Active window information and management — **feasible; focus has a hard Windows limit**

| | |
|---|---|
| **API** | **List:** `EnumWindows` + `IsWindowVisible` + `GetWindowTextW` + `GetClassNameW` + `GetWindowThreadProcessId`; PID → exe name via `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `QueryFullProcessImageNameW`. **Active:** `GetForegroundWindow` + the same accessors. **Focus:** `SetForegroundWindow` (+ `ShowWindow(SW_RESTORE)`, `BringWindowToTop`, `SetActiveWindow`, `AllowSetForegroundWindow`, `AttachThreadInput` to the foreground thread's queue). **Minimize/restore:** `ShowWindow(hwnd, SW_MINIMIZE / SW_RESTORE / SW_MAXIMIZE)`. **Close:** `PostMessageW(hwnd, WM_CLOSE, 0, 0)`. |
| **Capability** | `pc` |
| **Privilege** | None for listing and for `ShowWindow`. UIPI blocks messages to elevated windows — see below. |
| **Packaged** | Identical in all builds; a packaged full-trust app is still in the interactive session. |
| **Dependencies** | None. |
| **Verdict** | **List/active/minimize/restore feasible now. Focus is best-effort. Close is feasible but partial.** |

The three hard limits to design around:

1. **The foreground lock.** `SetForegroundWindow` only succeeds for the foreground
   process, the process that last received input, or one explicitly granted the
   right. A background server calling it directly is usually refused. The standard
   workaround — `AttachThreadInput` to the foreground thread's input queue, then
   `SetForegroundWindow` — generally works and does **not** require elevation.
   **If it still fails, report `refused`; do not escalate.**
   > **Critical:** do **not** implement focus by synthesising a keystroke (Alt+Tab,
   > clicking the taskbar) through the existing injection path. That path is
   > **ungated** — it is outside the capability model — so using it as a feature
   > handler would route around the very grant that authorises the action. Focus
   > must use the window API only, and fail cleanly when the OS says no.
2. **UIPI (User Interface Privilege Isolation).** Windows blocks most messages to
   windows owned by a higher-integrity process. So `window.close` on an elevated app
   (an elevated terminal, Task Manager-as-admin) is **silently refused**. Report
   `refused` — and do **not** attempt elevation (M0 §6.4: no feature may require
   elevation to serve its default path; `M3_ARCHITECTURE_AUDIT.md:444-451`).
3. **HWND reuse.** An `HWND` is a recycled kernel handle: a window closed a minute
   ago may have its old value reused by a *different* window. A phone that cached an
   `HWND` and sends it later could close an unrelated app. **Therefore the phone must
   never send an `HWND`.** The server hands out an opaque id (`w7`, `w23`), keeps a
   server-side table `{id → (hwnd, pid, generation)}` with a short TTL, and
   **re-validates** at execution time (window still exists, same pid, same class).
   See §6.4.

#### M4.2 — implemented: the window actions

`features/windows.py` implements the six actions, all behind the `pc` capability:

| action | arguments | result |
|---|---|---|
| `windows.list` | none | `{"windows":[{"id","title","proc","minimized"}…],"count":N,"truncated":bool}` |
| `windows.active` | none | `{"window":{…} or null}` |
| `windows.minimize` | `id` | `{"id":…,"minimized":true}` |
| `windows.restore` | `id` | `{"id":…,"minimized":false}` |
| `windows.focus` | `id` | `{"id":…,"focused":true}` |
| `windows.close` | `id` | `{"id":…,"close_requested":true}` |

The answers travel as M4.1 `act_result` frames. The registration goes through the
existing registry (`features/controls.py::register_all`, called from `_feature_startup`),
and registering starts nothing: no thread, no timer, no polling.

How the three hard limits are handled:

- **The foreground lock** — `SetForegroundWindow`, then the `AttachThreadInput`
  workaround. When it still fails the answer is `refused`. The injection path is
  never used (**S-M4-1**).
- **UIPI** — `PostMessageW(WM_CLOSE)` fails for an elevated window, and the failure
  is reported as `refused`. Nothing is ever terminated and no elevation is attempted.
- **HWND reuse** — the phone only ever names an opaque id (`w7a31`: a per-run
  random prefix plus a counter). The server's table holds
  `(hwnd, pid, tid, class)` with a 120 s TTL and at most 256 entries; the
  counter never restarts and the prefix is random per run, so an id from a
  previous run of the server names nothing here. Before **every** operation the
  handle is re-validated against the OS (still a window, same process, same
  thread, same class); a mismatch is `stale_target` and the operation does not
  happen.

The list is bounded in three ways at once: at most 200 windows are scanned, at most
60 are returned, and the encoded answer is kept under 3000 bytes (the M4.1 frame cap
is 4096). Titles are truncated to 96 characters, process names to 48.

New result failure codes (a closed set, so a handler cannot invent a vocabulary):
`stale_target`, `unavailable`, `refused`.

### 4.6 Power actions — **feasible; shutdown/restart are destructive**

| | |
|---|---|
| **API** | **Lock:** `LockWorkStation()`. **Sleep:** `SetSuspendState(FALSE, FALSE, FALSE)` (hibernate=FALSE). **Restart/Shutdown:** `InitiateSystemShutdownEx(NULL, message, timeout, bForceAppsClosed, bRebootAfterShutdown, reasonCode)` with `SE_SHUTDOWN_NAME` enabled on the process token via `AdjustTokenPrivileges`. **Cancel:** `AbortSystemShutdown(NULL)`. |
| **Capability** | `power` |
| **Privilege** | `SE_SHUTDOWN_NAME` is **granted to the `Users` group by default** on Windows — no admin needed (`M3_ARCHITECTURE_AUDIT.md:432-433`). The privilege must be *enabled* in the process token: `OpenProcessToken(GetCurrentProcess(), TOKEN_ADJUST_PRIVILEGES \| TOKEN_QUERY)` + `AdjustTokenPrivileges`. That works on your own token with no special privilege. `LockWorkStation` and `SetSuspendState` need none. |
| **Packaged** | Identical in all builds (`runFullTrust`). Note that the Store build's process is killed by the shutdown like any other. |
| **Dependencies** | None. |
| **Verdict** | **Feasible now**, with the safety model in §6.5. |

Design notes:
- **Never use `shutdown /s /t 0` via `CreateProcess`, and never `powershell`.** The
  registry's "no shell, ever" rule (`M3_ARCHITECTURE_AUDIT.md:275-294`) is a hard
  constraint: the phone must not be able to name a program, and an action handler that
  shells out re-opens that hole for the whole surface.
- **The native timeout dialog is the PC-side confirmation.** `InitiateSystemShutdownEx`
  with `timeout > 0` shows the system "Windows will shut down in N seconds" dialog,
  which the owner can cancel at the keyboard. That is a genuine *owner* confirmation —
  stronger than a nonce — and it composes with `power.abort` for phone-side cancel.
- **`bForceAppsClosed` must be FALSE.** `TRUE` requires `SE_DEBUG`/elevation for other
  users' processes; `FALSE` lets apps prompt to save, which is the correct behaviour.
- **Sleep caveats.** `SetSuspendState(FALSE, …)` requests *suspend*; on machines whose
  power policy is configured for hibernate or hybrid-sleep, the observed behaviour can
  differ. `SetSuspendState` also fails in session 0 and can fail when the caller has no
  interactive desktop. Zynk runs in the interactive session, so this is a
  rare-machine caveat, not a design blocker. Report failure as `unavailable`.
- **No auto-start exists.** There is no startup registration, scheduled task or
  service anywhere in the repo (verified: no `CurrentVersion\Run`, no `schtasks`, no
  autostart code). So `power.restart` restarts the **machine** and Zynk will *not*
  come back by itself — the owner must launch it again. The phone's UI must say so.
  **Adding an auto-start service is a new privileged artifact and is out of scope.**
- **The shutdown kills the audit thread.** `InitiateSystemShutdownEx` returns
  immediately and the machine goes down after the timeout, so the action's audit record
  (written by the handler's return path) is flushed within milliseconds — well before
  the delay expires. Keep `delay_s >= 5` for that reason as well as for cancelability.

---

## 5. Platform split

### 5.1 Immediately feasible (no elevation, no new manifest capability, no new dependency)

| Control | API | Capability | Status |
|---|---|---|---|
| Master volume get/set (absolute) | `IAudioEndpointVolume` (COM) | `audio` | Build now |
| Mute get/set | `IAudioEndpointVolume::SetMute` | `audio` | Build now |
| Per-app volume (own sessions) | `IAudioSessionManager2` | `audio` | Build now, with "unavailable" paths |
| Internal-panel brightness get/set | `root\wmi` WMI (already in repo) | `display` | Build now |
| Media transport (play/pause/next/prev/stop) | media VK keys (already in repo) | `audio` | Build now |
| Media session state | WinRT SMTC (optional projection) | `audio` | Optional enhancement, feature-detected |
| Window list / active window | `EnumWindows` / `GetForegroundWindow` | `pc` | Build now |
| Window minimize / restore | `ShowWindow` | `pc` | Build now |
| Window close | `PostMessageW(WM_CLOSE)` | `pc` | Build now, refuse on elevated windows |
| Window focus | `SetForegroundWindow` + `AttachThreadInput` | `pc` | Best-effort, report `refused` on failure |
| Lock workstation | `LockWorkStation` | `power` | Build now |
| Sleep | `SetSuspendState` | `power` | Build now |
| Restart / Shutdown (+ abort) | `InitiateSystemShutdownEx` / `AbortSystemShutdown` | `power` | Build now, behind nonce + delay |

### 5.2 Requires special permission, or is genuinely partial

| Control | Why | Recommendation |
|---|---|---|
| Terminate a process | `OpenProcess(PROCESS_TERMINATE)` + `TerminateProcess`; elevated targets need elevation | **Out of M4.** If ever shipped: owner-curated allowlist + nonce (`M3_ARCHITECTURE_AUDIT.md:560`, `M0_FEASIBILITY_AUDIT.md` §9 row 11). |
| Force-close apps on shutdown | `bForceAppsClosed=TRUE` needs `SE_DEBUG`/elevation | **Never.** Use `FALSE`. |
| Close / control an elevated window | UIPI blocks the message | Report `refused`. Never elevate. |
| External-monitor brightness (DDC/CI) | Many monitors/docks ignore VCP `0x10`; no acknowledgement guarantee | **Defer.** Ship internal-panel brightness only. |
| Switch the default audio endpoint | `IPolicyConfig` is an undocumented interface | **Defer.** Default endpoint only in M4. |
| Microphone mute / capture | Ties into OS privacy indicators and consent | **Defer** to M5 (notification/privacy) or later. |
| Change system-wide service/device state | Admin | Out of scope; no elevation for a feature (§5.3 of the audit). |
| Set the system volume of another user's session | Session-scoped; Zynk only sees its own session | Out of scope by construction. |

### 5.3 Packaged-only (MSIX) — and what is *not*

- **Nothing in this plan requires a manifest change.** The package declares
  `runFullTrust` only (`msix/AppxManifest.xml:45-48`) and therefore runs outside the
  AppContainer with the same Win32/COM/WMI reach as the desktop build
  (`M3_ARCHITECTURE_AUDIT.md:421-435`).
- **The one packaged-only split in the whole product is PC → phone notification
  mirroring** (`UserNotificationListener` needs package identity + user consent;
  the portable build cannot support it). It ships packaged-only and
  feature-detected, with the portable build reporting "unavailable"
  (`M3_ARCHITECTURE_AUDIT.md:437-442`). It is **M5**, not M4 — but it is the answer to
  "what is packaged-only", and it must not be conflated with the controls above.
- **MSIX-specific caveats that do apply to M4:**
  - The Store build is **not built by CI**, so every new `features/*.py` must be added
    to `zynk.spec`, `zynk_portable.spec` **and** `msix/build_msix.bat`
    (`G5`, risk R7). A packaging smoke test belongs in this milestone.
  - The packaged process is still subject to the same **foreground lock** and the same
    **UIPI** rules as the desktop build.
  - A packaged app is killed by a shutdown/restart like any other; there is no
    Store-specific exemption.
  - The MSIX build includes the optional WinRT projections via `hiddenimports`
    (`zynk.spec:77`), so it may get richer `media.state` behaviour than a dev
    checkout. Feature-detect, never assume.

### 5.4 Cross-platform stance

`features/` today has non-Windows stubs for the WMI brightness calls
(`server.py:1492-1497`) and the input layer has `pynput` fallbacks. M4's Windows-only
controls should follow the same pattern: register the action on every platform, and
return `unavailable` from the handler on Linux/macOS. Do **not** hide the actions
behind a platform check at registration time — a phone should be able to discover that
a control exists and is unavailable, rather than see a mystery `unknown_action`.

---

## 6. Security model

### 6.1 The rules that carry over unchanged

- Default-deny per device, per capability. A freshly paired phone has **no** grants
  and can do nothing but send input (`features/capabilities.py`, `server.py` owner API).
- The capability check runs **before** schema validation, so an ungranted device
  learns the action exists and nothing else — never the schema, never a nonce.
- Schema validation runs **before** the approval check, so a malformed request cannot
  mint a nonce.
- Approval nonces are per-request, single-use, 6 s TTL, 1.5 s arm delay, bound to
  (action, device, connection).
- `_run` re-checks the grant and the registration immediately before the handler call,
  so a revocation lands on every request that has not started.
- Every action is audited (action id, device id, result, duration, reason). The
  framework records **only server-chosen action ids** — a phone cannot put arbitrary
  text on disk through the action id field.

### 6.2 What M4 must add

| # | Rule | Why |
|---|---|---|
| S-M4-1 | **No feature handler may call the input-injection path** (`press_key`, `type_text`, `move_mouse_raw`, `mouse_button`, `execute_macro`, `send_input`). | The injection path is **ungated** — it is not part of the capability model. A feature that synthesises a keystroke to achieve its goal is a capability bypass by construction. (This is the concrete reason §4.5 forbids the Alt+Tab trick.) |
| S-M4-2 | **No `subprocess`, `CreateProcess`, `shell=True`, `powershell`, `os.system`.** | The registry's "no shell, ever" rule. A handler that spawns a program re-opens the hole for the whole surface. `InitiateSystemShutdownEx` exists precisely so no one needs `shutdown.exe`. |
| S-M4-3 | **Every blocking call runs on the feature executor** (`FeatureExecutor`), never `run_in_executor(None, ...)`. | The default pool is contended by brightness, `type_text`, clipboard and the Host-allowlist read (risk R3). `sysbright` currently uses the default pool (`server.py:2953`); M4 must not copy that. |
| S-M4-4 | **COM apartment per call.** | Executor threads are pooled and their apartment state is not guaranteed. The existing `_Apartment` context manager (`server.py:1244+`) is the pattern: init and uninit inside one call. |
| S-M4-5 | **Handlers may return only server-derived text.** | If the framework is extended so a handler can return a short audit note (e.g. `window.close` → `explorer.exe`), the note must be built by the handler from server-side data. Phone-supplied strings must never become audit text. |
| S-M4-6 | **Opaque ids for every OS object the phone names.** | The phone names *ids the server issued*, never HWNDs, PIDs, paths, process names or device paths. Re-validate at execution time. |
| S-M4-7 | **Bounded everything.** | 2 s per-action timeout (the framework default); bounded response payload (G1); bounded enum strings; bounded per-app lists; bounded window lists. |
| S-M4-8 | **No elevation, ever, as a fallback.** | A denied action reports `refused`/`unavailable`. The only elevation in the product stays the user-initiated firewall fixer and the ViGEmBus installer. |

### 6.3 Specific risks per feature

| Feature | Risk | Mitigation |
|---|---|---|
| Volume / mute | The legacy `combo` path already does this ungated (§G3). | Documented residual; the grant governs the new absolute path. |
| Volume | A burst of volume sets floods the executor queue. | Bounded queue (64) + `busy` refusal + 2 s timeout. |
| Per-app volume | `audio.apps_list` enumerates running apps — PC state disclosure. | Behind the grant; owner decision on whether it belongs under `pc` (§11). |
| Per-app volume | Muting another app is a nuisance vector. | Same grant; every action audited. |
| Brightness | DDC/CI on a shared office monitor changes a physical display others see. | Internal-panel only in M4. |
| Media | Synthetic media keys can affect whatever app is focused. | Same as the legacy path; grant governs it. |
| Media state | SMTC exposes track titles and app names. | Metadata, not content; never audit-logged; behind the grant. |
| Window list | **Window titles are content** — a document name, a chat subject, an email subject. | Behind the `pc` grant. Never audit-logged (the audit records only the fixed action id). Consider an owner toggle to suppress titles (§11). |
| Window list | Reveals which apps are open and their names. | Behind the `pc` grant. |
| Window focus | The foreground lock; and the temptation to use input injection. | API-only + `AttachThreadInput`; `refused` on failure; **S-M4-1** forbids the injection workaround. |
| Window close | Closes an app with unsaved work; UIPI silently blocks elevated windows. | Grant; `WM_CLOSE` (apps can veto); report `refused` for elevated windows; never elevate. |
| HWND reuse | A stale id closes an unrelated window. | **Opaque ids + server-side table + re-validation at execution** (S-M4-6). |
| Power | Shutdown is irreversible from the phone. | Nonce + mandatory `delay_s >= 5` + native cancel dialog + `power.abort`; `bForceAppsClosed = FALSE`. |
| Power | A phone (or a compromised phone) can sleep-loop the PC. | Nonce + the 6 s nonce TTL bound the rate; every attempt audited. |
| Power | The server dies at shutdown; the phone sees a dropped socket. | The phone UI shows "shutting down in N s"; the audit record is written before the delay expires. |
| Power | `power.restart` does not bring Zynk back (no auto-start). | The phone says so. **No new auto-start artifact.** |
| All | A handler that hangs forever. | Daemon worker threads + 2 s timeout (the request is abandoned; Python cannot preempt the thread). |

### 6.4 The HWND-reuse problem, in detail

This is the one correctness trap that is easy to get wrong and that a reviewer should
check by name:

1. `window.list` returns `{id: "w7", title: "…", pid: 1234}`.
2. The user closes that window on the PC. The `HWND` value is now free.
3. A new window opens and the OS hands it the same `HWND` value.
4. The phone still holds `"w7"`. If the server stored the raw `HWND` and trusted the
   id, `window.close` would close the **wrong** window.

Mitigation: the server's table stores `(hwnd, pid, class_name, generation, created_at)`
per opaque id. At execution the server re-resolves the `HWND`, verifies it still exists
(`IsWindow`), still belongs to the same pid, and is still visible; otherwise it
refuses with `stale_target` and the phone re-lists. The id is also short-lived (TTL)
and the table is bounded.

### 6.5 The power safety model, in detail

```
phone: power.shutdown {"delay_s": 15}
  → capability check  : power granted?  no → not_granted
  → schema check      : delay_s in [5,60]? no → bad_arg
  → approval          : nonce absent → mint nonce, return approval_required + nonce
phone: power.shutdown {"delay_s": 15, "nonce": "..."}   (≥1.5 s later)
  → approval          : consume nonce → ok
  → handler (feature executor):
        enable SE_SHUTDOWN_NAME on the process token
        InitiateSystemShutdownEx(NULL, "Zynk phone request", 15,
                                 bForceAppsClosed=FALSE,
                                 bRebootAfterShutdown=FALSE, reason)
        returns immediately
  → audit record written (ok, duration_ms)
  → phone sees act_ack ok=true
  → 15 s later the OS shows its own shutdown dialog; the owner can cancel at the
    keyboard, or the phone can call power.abort
```

Invariants: the machine never goes down without an owner-visible OS dialog; the
phone can never bypass the dialog by supplying a delay of 0 (the schema's minimum is
5); the phone can never skip the nonce; and the phone can never force-close apps.

### 6.6 No free-form strings reach the OS

Every string that reaches a Windows API is either:
- a **fixed literal** in the handler (`"root\\wmi"`, `"WmiMonitorBrightnessMethods"`,
  a COM interface name), or
- a **server-issued opaque id** that the server maps to an OS object, or
- a **validated enum** from the schema (`media.transport`'s `cmd` is one of five
  server-known words — it is a *selector*, not a command line).

The schema's `str` bound (max 4096, `features/registry.py`) plus the opaque-id rule
means a phone can never supply a path, a device path, a registry key or a command
line. This is the invariant that keeps "no arbitrary shell execution" true at the
*implementation* level, not just at the registry level.

---

## 7. Phased implementation plan

Each phase is independently shippable, independently testable, and leaves the product
in a working state.

### Phase 0 — Foundations (no user-visible control)

**Work**
- Close **G1**: add a bounded, validated `v` payload to the feature channel —
  **done in M4.1**, as a separate `act_result` frame (the `act_ack` frame is
  unchanged); add the `FEATURES.publish` state channels (`volume`, `display`,
  `media`, `window`).
- Close **G4**: add `display` to `CAPABILITIES` + `CAPABILITY_LABELS`; widen the `pc`
  description. Confirm the grants card picks up the new id with no UI change.
- Close **G2**: add `features/controls.py::register_all(service)` and call it from
  `_feature_startup` after `FEATURES.start(...)`.
- Add `features/{audio,display,media,windows,power}.py` as empty-but-registered
  modules with a single "unavailable" action each, so the packaging list is exercised
  before any real code lands.
- Packaging: add the five modules to `zynk.spec` and `zynk_portable.spec`
  `hiddenimports`, and to `msix/build_msix.bat`; add a packaging smoke test that
  asserts every `features/*.py` appears in both specs.
- Front-end: create the **second JS file** (`js/controls.js`) per M0 §5.5 / risk R6 —
  `index.html` is already 351 KB of inline script — and bump the service-worker cache
  from `zynk-v2` to `zynk-v3` with the new file added to `SHELL` (`sw.js:6-16`).
  The SW is cache-first, so **without the bump the phone never receives the feature UI**.

**Acceptance**
- `act_ack` carries an optional bounded `v`; a payload above the cap is refused.
- `python tools/perf/guard.py` → *hot path unchanged*, exit 0.
- Both spec files and the MSIX staging list every `features.*` module; the smoke test
  fails if one is missing.
- `sw.js` cache name bumped and `SHELL` extended; the new JS file is served
  `no-store` like the rest of the shell.

### Phase 1 — Read-only state + master volume (lowest risk, proves the whole path)

> **M4.2 note:** the window half of Phase 1 and all of Phase 2 shipped as **M4.2 —
> backend window management** (`features/windows.py`). The action ids are
> `windows.*` (plural), not `window.*`.

**Work**
- `display.brightness_get` / `display.brightness_set` — port `server.py:1378-1497`
  into `features/display.py` (same WMI code, same `None`/"unavailable" semantics).
- `audio.volume_get` / `audio.volume_set` / `audio.mute_set` — COM
  `IAudioEndpointVolume` on the default render endpoint.
- `window.list` / `window.active` — `EnumWindows` / `GetForegroundWindow`, opaque ids.
- Media transport via the existing VK path (`media.transport`).

**Security**
- All behind grants; the capability check runs before schema validation.
- Every action audited; response payloads bounded; no titles in the audit log.

**Acceptance**
- A freshly paired phone gets `not_granted` for all of them and reaches no handler.
- A granted phone can read and set master volume and brightness; the phone shows the
  value it set.
- On a machine with no WMI backlight, brightness returns `unavailable` — not an error.
- 1000 volume calls in 60 s leave the input path's latency flat (the audit's M4
  acceptance criterion).
- The window list never contains an `HWND`, a PID or a path.
- Audit contains: device id, action id, result, duration — and no token, no window
  title, no track title.

### Phase 2 — Window management

> **Done in M4.2** — see §4.5.

**Work**
- `window.minimize`, `window.restore`, `window.close` — `ShowWindow`, `PostMessageW`.
- `window.focus` — `SetForegroundWindow` + `ShowWindow(SW_RESTORE)` +
  `AttachThreadInput` to the foreground thread.
- Opaque-id table with TTL, generation and re-validation (§6.4).

**Security**
- API-only; **no input injection** (S-M4-1).
- Elevated windows → `refused`, never elevation.
- `window.close` uses `WM_CLOSE` (apps may veto) and `bForceAppsClosed` is not
  applicable here.

**Acceptance**
- A stale id is refused with `stale_target` and closes nothing.
- A minimized window can be restored; an elevated window is refused.
- Focus on a normal foreground window succeeds; on failure the phone sees `refused`,
  not a silent no-op.

### Phase 3 — Per-application volume

**Work**
- `audio.apps_list`, `audio.app_volume_set` — `IAudioSessionManager2`, grouped by pid.
- Per-session "unavailable" states for sessions that cannot be controlled.

**Security**
- `app` is an opaque server-issued id, never a process name or path.
- The enumeration is behind the grant; decide `audio` vs `pc` (§11).

**Acceptance**
- A browser with three sessions appears as one row.
- A protected/system session appears as `unavailable`, not as an error.
- Setting an app's volume does not change the master volume.

### Phase 4 — Power actions

**Work**
- `power.lock`, `power.sleep`, `power.restart`, `power.shutdown`, `power.abort`.
- `SE_SHUTDOWN_NAME` enablement helper; `InitiateSystemShutdownEx` with
  `bForceAppsClosed = FALSE`; `AbortSystemShutdown`; `LockWorkStation`;
  `SetSuspendState`.
- Phone UI: "shutting down in N s — cancel" and an explicit warning that restart
  does not relaunch Zynk.

**Security**
- `power.restart` / `power.shutdown` / `power.sleep` are `requires_approval=True`
  (nonce) with `delay_s` bounded to `[5, 60]`.
- The OS's own shutdown dialog is the owner-visible confirmation; the phone cannot
  suppress it or shorten it below 5 s.

**Acceptance**
- Without a valid nonce, shutdown is refused and the machine does not change state.
- A wrong-nonce or replayed-nonce shutdown is refused and audited.
- The native dialog appears with the requested delay; the owner can cancel at the
  keyboard; `power.abort` also cancels.
- `bForceAppsClosed` is FALSE — apps get to prompt to save.
- The shutdown is audited before the machine goes down.

### Phase 5 — Polish and parity

- Media session state via SMTC when the optional projection is present; **Tier 1
  fallback** otherwise, and `unavailable` for `media.state`.
- Optional: external-monitor brightness (DDC/CI) as a **separate, per-monitor
  best-effort** feature — only if the team wants the support burden.
- Front-end: the Controls panel in `js/controls.js`; the owner-facing per-action
  allowlist (if adopted).
- Packaging smoke test in CI; a real MSIX build and install test (not currently
  possible in CI — `M3_ARCHITECTURE_AUDIT.md:452-458`).
- Performance re-baseline with `tools/perf/run.py` against a same-code control run.

### Deferred to later milestones

- DDC/CI external brightness; default audio endpoint switching; microphone control.
- Process termination (owner allowlist + nonce).
- OBS control (`integrations/obs.py`, `M3_ARCHITECTURE_AUDIT.md:544`).
- PC → phone notification mirroring (M5, packaged-only).
- Automation rules over M4 actions (M6; the "rule may only use action ids already
  granted to the authoring device" rule from `M3_ARCHITECTURE_AUDIT.md:565-573`).

---

## 8. Packaging & front-end checklist

Every item below is a "fails at runtime, not at build time" trap.

- [ ] `features/controls.py`, `features/audio.py`, `features/display.py`,
      `features/media.py`, `features/windows.py`, `features/power.py` in
      `zynk.spec` `hiddenimports`.
- [ ] The same six in `zynk_portable.spec` `hiddenimports`.
- [ ] The same six staged by `msix/build_msix.bat` (the Store build is not built by
      CI).
- [ ] New front-end asset `js/controls.js` in `datas` of both specs **and** in the
      MSIX staging.
- [ ] `sw.js`: `CACHE` bumped `zynk-v2` → `zynk-v3`; `SHELL` extended with the new
      file. The SW is cache-first — without this the phone never gets the feature UI.
- [ ] `index.html`: only a *small* bootstrap that loads `js/controls.js`; feature UI
      code goes in the new file, not in the 351 KB inline script (risk R6).
- [ ] A packaging smoke test asserting every `features/*.py` appears in both specs.
- [ ] Optional WinRT projections stay **optional** — do not move them out of the
      "optional" block in `requirements.txt`.

---

## 9. Risks

| # | Risk | Severity | Mitigation |
|---|---|---|---|
| R-M4-1 | **The registry is empty and the action surface is new.** A mistake in the registration wiring ships a product with zero controls, or worse, with a control registered under the wrong capability. | High | Phase 0 ships the wiring with placeholder actions *first*; a test asserts the expected action-id → capability map exactly. |
| R-M4-2 | **Data has nowhere to go.** Without G1, half of M4 is undeliverable and the temptation is to hack state onto the input path's existing frames. | High | G1 is Phase 0 and blocks everything else. |
| R-M4-3 | **The grants are misleading.** Volume/mute/media/brightness remain reachable ungated via the legacy path, so a green grant card does not mean "the phone cannot change the volume". | High | Decide §G3 explicitly (recommendation: option (c), documented); the grant card copy and the docs must not overstate. |
| R-M4-4 | **A feature handler routes around the capability model** by calling the injection path. | High | S-M4-1; a review checklist item; ideally a lint rule banning injection calls from `features/`. |
| R-M4-5 | **Foreground lock / UIPI surprises.** Focus and close silently fail on some windows. | Medium | Report `refused`/`unavailable` explicitly; never elevate; never fake success. |
| R-M4-6 | **HWND reuse closes the wrong window.** | Medium | Opaque ids + re-validation (§6.4). |
| R-M4-7 | **COM apartment errors.** Pooled executor threads may not be in the right apartment, or may already be in a different one (`RPC_E_CHANGED_MODE` is already handled in the repo's `_Apartment`). | Medium | Per-call `_Apartment`; the existing helper already handles `RPC_E_CHANGED_MODE`. |
| R-M4-8 | **The default pool gets contended.** A hung mixer call must not delay brightness, clipboard or the Host-allowlist read. | Medium | S-M4-3: the dedicated feature executor only; 2 s timeout. |
| R-M4-9 | **The Store build silently misses a module.** | Medium | G5 + packaging smoke test. |
| R-M4-10 | **The phone's SW never gets the update.** | Medium | Cache bump + `SHELL` entry in the same change (R5). |
| R-M4-11 | **Shutdown kills Zynk and it does not come back.** | Medium | No auto-start artifact is added; the phone UI says "reopen Zynk". |
| R-M4-12 | **Window titles are content.** | Medium | Grant + never audit-logged + an owner toggle to suppress titles (§11). |
| R-M4-13 | **Per-app volume enumeration is PC-state disclosure.** | Medium | Grant; owner decision on `audio` vs `pc` (§11). |
| R-M4-14 | **Audit usefulness vs privacy.** The audit records only the fixed action id, so "which window did the phone close?" is unanswerable. | Low | Optional: let handlers return a **server-derived** note (S-M4-5). |
| R-M4-15 | **No measurement.** M4 ships without a latency baseline. | Medium | Re-run `tools/perf/run.py` with a same-code control (R10). |

---

## 10. Explicitly out of scope

- M3 monitoring / telemetry (skipped by instruction).
- Process termination, service control, driver or device management.
- Any elevation, UAC prompt, or admin-mode helper.
- Any shell, `CreateProcess`, `PowerShell`, or command string.
- Auto-start / service registration (so `power.restart` does not resurrect Zynk).
- DNS, certificates, pairing, transport, and the real-time input path.
- New Python dependencies of any kind.
- Notification mirroring (M5), automation rules (M6), widgets (M8), extensions (M9).
- Changes to the guard's allowlists unless a call genuinely lands in `ws_handler`.

---

## 11. Open questions for the owner

1. **§G3 — what to do about the ungated legacy volume/media/brightness paths?**
   Accept and document (recommended for M4), gate `sysbright` now, or defer to a
   dedicated milestone?
2. **`audio.apps_list` — which capability?** `audio` (it is about audio) or `pc`
   (it enumerates running processes)? This is the one place where the capability
   choice leaks information rather than authority.
3. **Window titles — always, never, or owner-toggle?** Titles are content; a toggle
   in the grants card is cheap but is another UI surface.
4. **`window.close` — nonce or grant-only?** Grant-only is recommended; a nonce makes
   closing a window a two-tap operation, which may be annoying but is safer.
5. **Should `power.sleep` require a nonce?** Recommended yes (it interrupts work and
   is a good sleep-loop vector); `power.lock` is recommended no (it is
   security-positive and trivially reversible at the keyboard).
6. **External-monitor brightness (DDC/CI) — in M4 or later?** Recommended later: many
   monitors and docks ignore it, and a half-working feature is a support burden.
7. **Default audio endpoint switching — in M4 or later?** Recommended later: it
   requires the undocumented `IPolicyConfig` interface.

---

## 12. Appendix — API cheat-sheet

Every IID/CLSID below **must be copied from the Windows SDK headers and verified**;
do not type them from memory. The repo's `_guid()` helper
(`server.py:1239-1241`) parses CLSID/IID strings, so a wrong GUID fails loudly at
`CoCreateInstance` — but it still costs an afternoon.

| Purpose | Interface / function | Header |
|---|---|---|
| Default audio endpoint | `IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender, eConsole)` | `mmdeviceapi.h` |
| Master volume + mute | `IAudioEndpointVolume::Get/SetMasterVolumeLevelScalar`, `Get/SetMute` | `mmdeviceapi.h` |
| Audio session manager | `IAudioSessionManager2::GetSessionEnumerator` | `audioclient.h` |
| Per-session identity | `IAudioSessionControl2::GetProcessId` | `audioclient.h` |
| Per-session volume | `IAudioSessionVolume::SetVolume` / `ISimpleAudioVolume::SetVolume` | `audioclient.h` |
| Internal-panel brightness | WMI `root\wmi` → `WmiMonitorBrightness`, `WmiMonitorBrightnessMethods::WmiSetBrightness` | WMI, not a header — reuse `server.py:1378-1497` |
| External-monitor brightness | `GetPhysicalMonitorsFromHMONITOR`, `SetVCPFeature(..., 0x10, v)` | `physicalmonitorenumerationapi.h`, `dxva2.dll` |
| Media transport (always works) | `keybd_event(VK_MEDIA_NEXT_TRACK/… , KEYEVENTF_EXTENDEDKEY)` | `winuser.h` — already in `server.py` |
| Media session (optional) | `GlobalSystemMediaTransportControlsSessionManager` | WinRT — optional projection packages |
| Window enumeration | `EnumWindows`, `IsWindowVisible`, `GetWindowTextW`, `GetClassNameW`, `GetWindowThreadProcessId` | `winuser.h` |
| Foreground window | `GetForegroundWindow`, `SetForegroundWindow`, `BringWindowToTop`, `SetActiveWindow`, `AllowSetForegroundWindow`, `AttachThreadInput` | `winuser.h` |
| Show / hide / minimize | `ShowWindow(hwnd, SW_MINIMIZE / SW_RESTORE / SW_MAXIMIZE)` | `winuser.h` |
| Close a window | `PostMessageW(hwnd, WM_CLOSE, 0, 0)` | `winuser.h` |
| PID → exe name | `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `QueryFullProcessImageNameW` | `processthreadsapi.h` |
| Lock the workstation | `LockWorkStation()` | `winuser.h` |
| Sleep / hibernate | `SetSuspendState(FALSE, FALSE, FALSE)` | `powrprof.h` |
| Shutdown / restart | `InitiateSystemShutdownEx(NULL, msg, timeout, FALSE, reboot, reason)` | `winbase.h` |
| Cancel a shutdown | `AbortSystemShutdown(NULL)` | `winbase.h` |
| Enable `SE_SHUTDOWN_NAME` | `OpenProcessToken` + `LookupPrivilegeValueW` + `AdjustTokenPrivileges` | `securitybaseapi.h` |

**Existing repo helpers to reuse rather than re-implement**
`_ole32`, `_oleaut`, `_GUID`, `_VARIANT`, `_vt()` (vtable call), `_Apartment`
(per-call COM init), `_bstr()`, `_rel()` — all in `server.py:1223-1400`.

---

*Prepared as a plan only. No code was modified, no dependencies added, no commits or
pushes made.*
