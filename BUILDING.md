# Building Zynk

PyInstaller cannot cross-compile, so each platform is built on its own OS.
The [`build` workflow](.github/workflows/build.yml) does this on native
GitHub-hosted runners and uploads one artifact per target.

| Target | Runner | Output |
|---|---|---|
| Windows x64 | `windows-latest` | `Zynk-Setup.exe`, portable ZIP, app ZIP |
| Windows ARM64 | `windows-11-arm` | app ZIP, portable ZIP |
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

### Windows ARM64 (full)

The ViGEmBus driver supports native ARM64, but vgamepad only bundles x64/x86
client DLLs. The build workflow therefore:

1. builds `ViGEmClient.dll` for ARM64 with CMake + Visual Studio on the
   `windows-11-arm` runner,
2. copies it into `vgamepad/win/vigem/client/arm64/` and patches vgamepad's
   ctypes loader to select that folder,
3. bundles the ViGEmBus v1.22.0 universal installer
   (`ViGEmBus_1.22.0_x64_x86_arm64.exe`), which contains the signed ARM64
   kernel driver.

For a local ARM64 build, install the checkout's requirements and run the
preparation script before PyInstaller. You need CMake and the Visual Studio
ARM64 C++ tools:

```powershell
git clone --depth 1 https://github.com/nefarius/ViGEmClient.git $env:TEMP\ViGEmClient
cmake -S $env:TEMP\ViGEmClient -B $env:TEMP\ViGEmClient\build `
  -G "Visual Studio 17 2022" -A ARM64 -DViGEmClient_DLL=ON `
  -DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded
cmake --build $env:TEMP\ViGEmClient\build --config Release
python .github\scripts\prepare_vgamepad_arm64.py `
  --dll $env:TEMP\ViGEmClient\build\Release\ViGEmClient.dll
```

The first launch installs the bundled ARM64 driver (UAC prompt).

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
