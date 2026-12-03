# WebRTC / PyInstaller feasibility spike

This folder is a **standalone packaging spike**, not part of the Zynk app. It
exists to answer one question before any architecture change:

> Can `aiortc` run a real DataChannel inside a PyInstaller-built Windows
> executable, with acceptable size and startup cost?

It does **not** import `zynk_server.py`, `zynk_gui.py`, or ViGEm. Nothing in the
v1.2.0 app depends on it.

## What it does

`test_webrtc_build.py` creates two `RTCPeerConnection`s in one process,
exchanges SDP directly (no signaling server), and opens the three channels
proposed for Zynk:

| Channel | Configuration | Intended use |
|---|---|---|
| `zynk-move` | `ordered=False`, `maxRetransmits=0` | movement, gyro, mouse deltas |
| `zynk-control` | reliable, ordered | buttons, keys, macros, rumble |
| `zynk-state` | reliable, unordered | periodic full-state snapshots |

It then measures SDP gathering, channel open time, control-channel RTT,
unreliable loss under an instant flood, unreliable loss at a realistic 120 Hz
input rate, a reliable state snapshot, and a 16 KiB reliable payload.

## Measured results (this machine)

Environment:

- Windows 11, Python 3.15.0 x64
- `aiortc` 1.17.2, `av` 19.0.2, `pylibsrtp` 1.1.0
- `cryptography` 51.0.0, `cffi` 2.1.1, `google-crc32c` 1.9.0
- PyInstaller 6.22.3, Python 3.15.0
- Build: `--onedir`, console, no UPX

Source run:

```text
SDP offer gathered in 32 ms
SDP answer gathered in 12 ms
all three DataChannels open in 64 ms
control RTT    : min=1.36 ms median=1.43 ms p95=2.17 ms max=2.21 ms
unreliable     : sent=3000 received=2334 lost=666 (22.20%) (instant flood)
unreliable     : 120 Hz for 2 s -> sent=240 received=240 lost=0 (0.00%)
state channel  : snapshot delivered
reliable bulk  : 16 KiB round-trip in 9.9 ms
RESULT: PASS
```

Frozen exe:

```text
frozen        : True
folder size   : 108.3 MiB
warm wall time: ~5.8-6.0 s (includes ~4.3 s of test sleeps)
estimated warm startup: ~1.5-1.7 s
first run     : ~9.5-12.2 s while Windows Defender scanned the new build
RESULT: PASS
```

Windows Defender:

```text
Start-MpScan -ScanType CustomScan -ScanPath <build folder>
no Defender detections for this build
```

Defender's local scan is not SmartScreen reputation. An unsigned build can
still warn on other machines. Code signing remains necessary for a smooth
install.

## Key findings

1. **The packaged build works.** `aiortc`, `av`, `pylibsrtp`, and
   `google-crc32c` all load from the frozen folder and complete a real
   DataChannel handshake.
2. **`aiortc` defaults to Google STUN.** `RTCIceGatherer.getDefaultIceServers()`
   returns `stun:stun.l.google.com:19302`, which added ~5 seconds to each
   gathering phase and created an internet dependency. For a pure-LAN design,
   pass `RTCConfiguration(iceServers=[])` explicitly. That reduced gathering to
   32 ms / 12 ms.
3. **Host candidates are real addresses, not mDNS.** `aiortc` emitted the
   machine's LAN IPv4, IPv6, and link-local addresses. Chrome/iOS still need to
   be tested against these, but the Python side is not hiding behind `.local`.
4. **The unreliable channel needs pacing/backpressure, not just flags.** An
   instant 3,000-packet flood dropped ~22%. At a realistic 120 Hz input rate,
   loss was 0%. The client must check `bufferedAmount` and drop stale movement
   packets instead of queueing them.
5. **Size is the real cost.** The spike folder is 108.3 MiB. This is an upper
   bound because `collect_all()` pulls tests and unused `av` pieces; production
   can trim it, but expect a substantial increase over the current 28 MiB
   `Zynk.exe`.
6. **First launch is slower than warm launch.** Defender scanned the new build
   on first run. Warm startup is roughly 1.5-1.7 s; plan for a first-run delay.
7. **No missing native module in the frozen build.** The only PyInstaller
   warnings were `av.video._VideoCodecName`-style dynamic attributes, which are
   expected false positives for data-only use.

## Phase 2: phone-to-PC transport

Phase 2 adds a standalone HTTPS test server and a mobile test page. It does
not touch `zynk_server.py`, `zynk_gui.py`, `index.html`, or the v1.2.0 release.

Files:

| File | Purpose |
|---|---|
| `phone_test_server.py` | HTTPS page, `/offer` SDP exchange, `aiortc` receiver, `/stats` |
| `phone_test.html` | Mobile page: connect, 120 Hz test, hold-button test, diagnostics |
| `test_phone_signal.py` | Pure-Python client for the signaling + DataChannel path |
| `test_phone_page.py` | Headless Chrome test of the real page |
| `run_phone_test.ps1` | Creates the venv if needed and starts the test server |

### Run it

```powershell
.\spike\run_phone_test.ps1
```

The server prints a URL like:

```text
https://192.168.1.23:8443/?t=<token>
```

On the phone:

1. Join the same Wi-Fi as the PC.
2. Open the printed URL.
3. Accept the self-signed certificate warning.
4. Allow the local-network permission prompt if iOS/Android shows one.
5. Press **Connect**.
6. Press **Run 120 Hz · 2 s** and watch the server console and the page.
7. Hold **A** for a second and release; the server should log down/up.
8. Lock the phone for ~15 seconds, unlock it, and confirm the page reconnects.
9. Use **Copy diagnostics** and send the JSON back.

The test token is in the URL and is only a spike convenience. Production
signaling needs the room-token design from the review.

### Measured results

Python client (`test_phone_signal.py`):

```text
all three data channels open
control RTT median 1.03 ms, p95 2.27 ms
move_received 240 / 240, move_lost 0, move_rate_hz 120.44
buttons 2, states 1
RESULT: PASS
```

Headless Chrome 158 against the real page over the LAN IP:

```text
connected in 1379 ms
moveSent 240, server received 240/240, lost 0, rate 120.5 Hz
path host -> host over UDP (also observed prflx -> host)
control RTT 3 ms, median 2.6 ms
button stats: 2 events, state {'A': False}
RESULT: PASS
```

### Key Phase 2 finding

Chrome emitted **mDNS host candidates** (`<uuid>.local`) rather than raw LAN
IPs. `aiortc` 1.17.2 resolved them and the connection succeeded. This was the
main remaining protocol risk on the Python side.

The server also confirms that `RTCConfiguration(iceServers=[])` is required
for a pure-LAN, no-internet path.

## What is still unproven

Phase 1 and Phase 2 validate packaging and the browser-to-`aiortc` transport.
They do not validate:

- A real Android phone or iPhone, including Safari.
- iOS standalone-PWA behavior and the iOS Local Network permission prompt.
- Windows Firewall prompt behavior on a clean machine.
- Guest Wi-Fi / AP client isolation, where P2P will fail.
- Phone sleep/resume and reconnect under real background throttling.
- Actual phone input latency over Wi-Fi.
- Tailscale / remote behavior.
- Vercel signaling, Redis, and the room-token flow.
- FFmpeg redistribution licensing.

Do not claim those from this spike. The real-phone run is the next gate.

## Reproduce

```powershell
$venv = Join-Path $env:LOCALAPPDATA 'ZynkBuild\webrtc-venv'
python -m venv $venv
& "$venv\Scripts\python.exe" -m pip install -r spike\requirements-spike.txt

# Phase 1: packaging spike
& "$venv\Scripts\python.exe" spike\test_webrtc_build.py

# Phase 1: packaged run
& "$venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean `
    --distpath "$env:LOCALAPPDATA\ZynkBuild\webrtc-spike\dist" `
    --workpath "$env:LOCALAPPDATA\ZynkBuild\webrtc-spike\build" `
    spike\webrtc_spike.spec
& "$env:LOCALAPPDATA\ZynkBuild\webrtc-spike\dist\ZynkWebRTCSpike\ZynkWebRTCSpike.exe"

# Phase 2: start the phone test server
.\spike\run_phone_test.ps1

# In another terminal, with the token printed by the server:
& "$venv\Scripts\python.exe" spike\test_phone_signal.py --token <token>
& "$venv\Scripts\python.exe" spike\test_phone_page.py --url https://<pc-ip>:8443 --token <token>
```

## Decision

**Phase 1 passes.** Packaging is viable, with a substantial size increase.

**Phase 2 passes in automation.** The real page and a pure-Python client both
open all three channels, sustain 120 Hz with zero loss on the same machine,
and carry button state. `aiortc` resolves Chrome's mDNS candidates.

**Phase 2 is not finished until a real phone passes.** Run the page on Android
Chrome and iPhone Safari, check the firewall prompt and local-network
permission, then test sleep/resume and a normal Wi-Fi router.

Until those pass, `main` stays at v1.2.0 and the WebRTC path stays off.

