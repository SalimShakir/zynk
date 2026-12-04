# Building Zynk

PyInstaller cannot cross-compile, so each platform is built on its own OS.
The [`build` workflow](.github/workflows/build.yml) does this on native
GitHub-hosted runners and uploads one artifact per target.

| Target | Runner | Output |
|---|---|---|
| Windows x64 | `windows-latest` | `Zynk-Setup.exe`, portable ZIP, app ZIP |
| Windows ARM64 | `windows-11-arm` | app ZIP, portable ZIP (no gamepad, see below) |
| Linux x64 | `ubuntu-latest` | `.deb`, `.tar.gz`, portable `.tar.gz` |
| Linux ARM64 | `ubuntu-24.04-arm` | `.deb`, `.tar.gz`, portable `.tar.gz` |
| macOS Intel | `macos-15-intel` | `.dmg`, `.zip` |
| macOS Apple Silicon | `macos-15` | `.dmg`, `.zip` |

Run it from **Actions → build → Run workflow**, or push a `v*` tag. Download
the artifacts from the workflow run.

## Local builds

Windows (same as before):

```bat
build_exe.bat
```

Any OS with Python 3.12 and the requirements installed:

```bash
python -m pip install -r requirements.txt pyinstaller
python make_exe_icon.py
python -m PyInstaller --noconfirm zynk.spec          # folder / .app
python -m PyInstaller --noconfirm zynk_portable.spec # single file
```

On macOS, create `zynk.icns` first (or the app builds without an icon):

```bash
mkdir Zynk.iconset
for s in 16 32 128 256 512; do
  sips -z $s $s icons/icon-512.png --out Zynk.iconset/icon_${s}x${s}.png
  sips -z $((s*2)) $((s*2)) icons/icon-512.png --out Zynk.iconset/icon_${s}x${s}@2x.png
done
iconutil -c icns Zynk.iconset -o zynk.icns
```

## Platform support

### Linux (full)

- The virtual gamepad uses `vgamepad` + `uinput`; keyboard and mouse use
  `pynput` (X11 / XWayland). Native Wayland windows may not receive
  synthetic keyboard/mouse events; the gamepad still works.
- The `.deb` installs a udev rule (`/lib/udev/rules.d/50-zynk-uinput.rules`)
  and depends on `libevdev2`. Log out and back in after installing so the
  rule applies. From a tarball, install `libevdev2` too, then either install
  that rule or run `sudo chmod 0666 /dev/uinput` for the current session.
- If `/dev/uinput` is unavailable, Zynk still runs and keyboard/mouse work;
  gamepad input is disabled with a message in the console.

### Windows ARM64 (limited)

ViGEmBus has no ARM64 driver, so the virtual gamepad cannot work. Zynk runs
the web UI and Win32 keyboard/mouse/pen input; gamepad messages are ignored.
Use the x64 build for full controller support (it runs on ARM64 Windows under
emulation).

### macOS (limited)

`vgamepad` has no macOS backend, so there is no virtual gamepad. Zynk runs
the web UI and keyboard/mouse input through `pynput` (Quartz). Grant
**System Settings → Privacy & Security → Accessibility** permission to Zynk.

The CI build is ad-hoc signed and not notarized. If macOS blocks it:

```bash
xattr -cr /Applications/Zynk.app
```

## Code signing

Windows signing is unchanged: see [SIGNING.md](SIGNING.md). macOS signing and
notarization are not configured; add a Developer ID certificate and
`codesign`/`notarytool` steps to the macOS job if you need Gatekeeper-clean
builds.
