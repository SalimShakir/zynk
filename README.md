# Zynk

[![check](https://github.com/SalimShakir/zynk/actions/workflows/ci.yml/badge.svg)](https://github.com/SalimShakir/zynk/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/SalimShakir/zynk)](https://github.com/SalimShakir/zynk/releases/latest)
[![website](https://img.shields.io/badge/website-live-34d399)](https://salimshakir.github.io/zynk/)

Use your phone as a wireless gamepad, gyro controller, mouse, pen tablet, or keyboard on Windows, Linux, or macOS. Connect up to four phones for local co-op.

Zynk runs a small HTTPS server on your PC. Open the pairing page on your phone, scan the QR code (or enter the PIN), and your phone becomes an input device over your local Wi-Fi. A bundled ViGEmBus driver exposes a virtual Xbox 360 controller to Windows.

## Download

**[Download the latest release](https://github.com/SalimShakir/zynk/releases/latest)**

| File | Use it for |
|---|---|
| `Zynk-Setup.exe` | Windows x64. Recommended. Installs the app, driver (if missing), firewall rule, and shortcuts. |
| `Zynk-Portable.zip` | Windows x64. No install. Unzip and run `Zynk.exe`. |
| **Windows ARM64**: portable ZIP | No install. Unzip and run `Zynk.exe`. Full vgamepad support included. |

> Full gamepad support on Windows (x64 & ARM64). The current build is unsigned, so Windows SmartScreen may warn the first time. Click **More info → Run anyway**. See [SIGNING.md](SIGNING.md) if you want to sign your own builds.

> Linux release builds are paused for now. Linux is still supported from source — see [BUILDING.md](BUILDING.md) for the build commands and uinput setup.

### Full gamepad support on Windows

- **Windows x64 & ARM64**: Full gamepad support via ViGEmBus (virtual Xbox 360 controller), plus keyboard/mouse/gyro pen input.
- **Linux x64 & ARM64**: still fully supported when built from source (`uinput` plus keyboard/mouse); prebuilt packages are paused.

See [BUILDING.md](BUILDING.md) for install notes:

## How it works

1. Run **Zynk**.
2. Scan the QR code with your phone, or open the address shown in the window.
3. Accept the certificate warning. The certificate is generated locally and is self-signed, so this is expected.
4. Enter the 6-digit pairing PIN.

Your phone and PC must be on the same Wi-Fi network (or the same Tailscale network). The PIN changes every time Zynk starts.

The window shows the QR code, PIN, address, and live status (`Waiting for phone` or `2 phones connected`). It refreshes automatically when your Wi-Fi address or Tailscale connection changes. Buttons let you copy the link or PIN, generate a new PIN, and quit.

## Co-op controllers

Connect up to four phones. The first phone works exactly as before: gamepad, gyro, mouse, pen, and keyboard. Every extra phone becomes its own virtual Xbox 360 controller (P2–P4), so each player has independent sticks, buttons, triggers, and rumble.

- **Co-op pad** is in **Controls**. It switches on automatically for the second, third, and fourth phone.
- A co-op phone sends gamepad input only. Mouse, touchpad, gyro, keyboard, and typing messages from it are ignored, so players never fight over the shared cursor.
- Macros on a co-op phone run only their gamepad steps.
- Disconnecting a phone frees its slot; the next phone takes the first free player slot.

## Touchpad

**Controls → Touchpad → Background touchpad** controls the empty area behind the Pad and Drive controls. Turn it off when you only want the sticks and buttons to respond; accidental palm touches on the background no longer move the mouse. The Desk touchpad keeps working, and co-op pads always ignore background touches.

## Features

- Virtual Xbox 360 controller through ViGEmBus
- Up to four phones, each with its own virtual pad, for local co-op
- Touch controls, gyro, mouse, pen tablet, and keyboard input
- Optional background touchpad that can be made inert
- Custom macro buttons (key combos, clicks, pad buttons, waits)
- QR code plus PIN pairing
- Live connection status for every phone
- Automatic remote address when Tailscale is detected
- Optional in-app updates
- Console troubleshooting mode

## Macros

Any custom button in Game, Pad, or Drive can run a macro. Turn on layout editing, select a button, set its action to **Macro**, and enter one step per line:

```text
ctrl+shift+s
wait 150
enter
click left
pad A
```

Steps run in order. Supported steps:

| Step | Example |
|---|---|
| Key combo | `ctrl+shift+s`, `alt+tab`, `f5`, `enter` |
| Wait (milliseconds) | `wait 150` |
| Mouse click | `click left`, `click right`, `click middle` |
| Scroll | `wheel up`, `wheel down` |
| Gamepad button | `pad A`, `pad LB`, `pad RT`, `pad DPAD_UP` |
| Type text | `type hello world` |

Macros are stored with the layout, so they are included in profiles and in exported backups. The macro only runs when you press its button; nothing is recorded automatically.

## Installed vs portable

**Installed** (`Zynk-Setup.exe`)

- Installs to `C:\Program Files\Zynk`
- Installs the bundled ViGEmBus driver only if it is missing
- Adds the Windows Firewall rule for port 8000
- Creates Start Menu and optional desktop shortcuts
- Starts faster than the portable build

**Portable** (`Zynk-Portable.zip`)

- Single `Zynk.exe`, no installation
- One UAC prompt on first run to install the driver
- Certificate and settings live in `%LOCALAPPDATA%\Zynk`

**Console / troubleshooting**

- Installed: Start Menu → **Zynk (Console / troubleshooting)**
- Portable: `Zynk.exe --console`

## Updates

Zynk checks a small release manifest at startup. If a newer version exists, the footer changes to **Update to vX.Y.Z**. Click it to download, verify the SHA-256, and install the update. Updates are optional and are never installed without confirmation.

Maintainers: see [RELEASING.md](RELEASING.md). The update manifest is published as a release asset, so this URL stays stable:

```text
https://github.com/SalimShakir/zynk/releases/latest/download/update.json
```

## Build from source

Requirements:

- Python 3.10+ (64-bit)
- Windows 10/11
- [Inno Setup 6](https://jrsoftware.org/isinfo.php) for the installer (`winget install JRSoftware.InnoSetup`)

```bat
python -m pip install -r requirements.txt
build_exe.bat
```

Outputs:

- `dist\Zynk-Setup.exe` — installer
- `dist\Zynk.exe` — portable single-file app
- `dist\Zynk-Portable.zip` — portable zip

`build_exe.bat` reads the version from `version.py`, regenerates `version_info.txt`, builds the app folder and portable exe, signs them if a certificate is configured, and compiles the installer.

To configure signing, run `choose_signing.bat` once and pick your certificate; the choice is remembered for future builds. See [SIGNING.md](SIGNING.md) for details.

## Releasing

After bumping `version.py`, create a GitHub release with the setup, portable exe, portable zip, and generated `update.json`:

```powershell
.\release.ps1 -Version 1.1.0 -Notes "What changed"
```

The script builds, signs (if configured), publishes the release, and uploads the manifest. See [RELEASING.md](RELEASING.md) for details.

## Project layout

| Path | Purpose |
|---|---|
| `zynk.py` | Launcher, driver bootstrap, GUI vs console routing |
| `zynk_gui.py` | Desktop window |
| `server.py` | HTTPS server, WebSocket input, pairing |
| `updater.py` | Update check, download, SHA-256 verification |
| `version.py` | Single source of truth for the version |
| `installer.iss` | Inno Setup definition |
| `build_exe.bat` | Full Windows build |
| `release.ps1` | Build + publish a GitHub release |
| `sign_build.ps1` | Authenticode signing |
| `SIGNING.md` | Code-signing guide |
| `RELEASING.md` | Update/release guide |

## Troubleshooting

**Phone cannot connect**

- Both devices must be on the same Wi-Fi. Guest networks with AP isolation block this.
- Allow Zynk on private networks if Windows Firewall asks.
- Try the address shown in the window instead of the QR code.
- If the window says **No Wi-Fi address**, connect the PC to Wi-Fi (not just Ethernet or a phone hotspot with client isolation) and press **New PIN**.
- In Remote mode you can paste a whole link such as `https://100.x.x.x:8000/?pin=123456`; Zynk keeps only the address.

**Tailscale is installed but not connected**

- Open the Tailscale app on the PC and sign in. The Zynk window refreshes the remote address within a few seconds; no restart is needed.
- Use the **Remote / Tailscale** QR code or the shown `https://100.x.x.x:8000` address. The phone must be signed in to the same tailnet.
- If Tailscale was offline when Zynk started, restart Zynk once so the generated certificate includes the new Tailscale address.

**Controller not detected**

- Restart Windows after the first driver install, then open Zynk again.
- Reinstall ViGEmBus from <https://github.com/nefarius/ViGEmBus/releases>.

**Port 8000 already in use**

- Close the other Zynk or Python server, then open Zynk again.

**Antivirus warning**

- Single-file PyInstaller executables sometimes trigger false positives. Use the installed build, or add an exclusion.

**Certificate warning on the phone**

- Expected. The server uses a locally generated self-signed certificate because local IP addresses cannot get public certificates. Accept it once.

## Security and privacy

- Input stays on your local network (or your Tailscale network).
- No account, no telemetry, no cloud relay.
- The local TLS certificate and QR images are generated on your PC and stored in `%LOCALAPPDATA%\Zynk`.
- Update downloads use HTTPS and are verified against the SHA-256 in the manifest.

## License

No license has been added yet. Add one before distributing the code publicly if you want others to reuse it.
