# WebRTC / PyInstaller feasibility spike

This folder is a **standalone packaging spike**, not part of the Zynk app. It
exists to answer one question before any architecture change:

> Can `aiortc` run a real DataChannel inside a PyInstaller-built Windows
> executable, with acceptable size and startup cost?

It does **not** import `server.py`, `zynk_gui.py`, or ViGEm. Nothing in the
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

## What this does not prove

- Phone-to-PC connection over real Wi-Fi, mDNS, or Tailscale.
- iOS Safari standalone-PWA behavior.
- Chrome Local Network Access behavior.
- Windows Firewall prompt behavior on a clean machine.
- SmartScreen or third-party antivirus reputation.
- Actual phone input latency.
- Vercel signaling or Redis.

Those are Phase 2+ gates. Do not claim them from this spike.

## Reproduce

```powershell
$venv = Join-Path $env:LOCALAPPDATA 'ZynkBuild\webrtc-venv'
python -m venv $venv
& "$venv\Scripts\python.exe" -m pip install -r spike\requirements-spike.txt

# source run
& "$venv\Scripts\python.exe" spike\test_webrtc_build.py

# optional STUN comparison (expect ~5 s gathering)
$env:ZYNK_SPIKE_STUN = '1'
& "$venv\Scripts\python.exe" spike\test_webrtc_build.py
Remove-Item Env:\ZYNK_SPIKE_STUN

# packaged run
& "$venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean `
    --distpath "$env:LOCALAPPDATA\ZynkBuild\webrtc-spike\dist" `
    --workpath "$env:LOCALAPPDATA\ZynkBuild\webrtc-spike\build" `
    spike\webrtc_spike.spec

& "$env:LOCALAPPDATA\ZynkBuild\webrtc-spike\dist\ZynkWebRTCSpike\ZynkWebRTCSpike.exe"
```

## Decision

**Phase 1 passes.** The Windows packaging risk is real but manageable. The
architecture can proceed to a phone-to-PC transport prototype before touching
the v1.2.0 server or UI.

The next gate is not packaging; it is real-device behavior:

1. Chrome on Android and Safari on iOS, same Wi-Fi.
2. Windows Firewall prompt and recovery if denied.
3. Phone sleep/resume and channel reconnect.
4. Actual input latency at 60-120 Hz.
5. Tailscale / remote behavior.

Until those pass, `main` stays at v1.2.0 and the WebRTC path stays off.
