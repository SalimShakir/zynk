# Releasing and updating Zynk

Zynk has one version number, stored in `version.py`:

```python
__version__ = "1.0.0"
```

Everything reads that value:

- the GUI footer (`v1.0.0` + update link)
- the Windows exe metadata (`version_info.txt`, generated during the build)
- the installer version
- `update.json`

## One-command release

```powershell
.\release.ps1 -Version 1.1.0 -Notes "Added X and fixed Y"
```

The script:

1. Writes the new version to `version.py`.
2. Runs `build_exe.bat` (app folder, portable exe, installer, signing if configured).
3. Computes the installer SHA-256 and writes `update.json`.
4. Commits the version bump and pushes `main`.
5. Creates the GitHub release `v1.1.0` and uploads:
   - `Zynk-Setup.exe`
   - `Zynk.exe`
   - `Zynk-Portable.zip`
   - `update.json`

Useful flags:

```powershell
# Use the files already in dist\ (do not rebuild)
.\release.ps1 -Version 1.1.0 -SkipBuild

# Build and test locally, but do not push or publish yet
.\release.ps1 -Version 1.1.0 -NoPush
```

## How the update URL stays stable

The app is built with:

```python
UPDATE_MANIFEST_URL = (
    "https://github.com/SalimShakir/zynk/releases/latest/download/update.json"
)
```

`releases/latest` always redirects to the newest non-draft, non-prerelease release.
Because every release includes `update.json` as an asset, that URL never has to
change between versions.

The manifest points at the installer for that same release:

```json
{
  "version": "1.1.0",
  "url": "https://github.com/SalimShakir/zynk/releases/download/v1.1.0/Zynk-Setup.exe",
  "sha256": "…",
  "notes": "Added X and fixed Y"
}
```

## What the user sees

1. The app checks the manifest at startup and when **Check for updates** is clicked.
2. If the manifest version is newer, the footer becomes **Update to vX.Y.Z**.
3. Clicking it asks for confirmation, downloads the installer to `%TEMP%`,
   verifies the SHA-256, and launches it.
4. The installer upgrades the app in place. Settings and the local certificate
   in `%LOCALAPPDATA%\Zynk` are kept.

Updates are optional. Nothing installs without confirmation.

## Before every release

- Bump the version (or let `release.ps1` do it).
- Test `dist\Zynk.exe` and pair a phone.
- If you use signing, make sure the certificate environment variables are set
  before running the script. See [SIGNING.md](SIGNING.md).
- The repository must stay **public**: the app downloads release assets without
  logging in.

## Testing updates without publishing

Use the environment variable or the per-user config file to point the app at a
local manifest:

```powershell
$env:ZYNK_UPDATE_URL = "http://127.0.0.1:8765/update.json"
.\dist\Zynk.exe
```

Or write the URL to `%LOCALAPPDATA%\Zynk\update_url.txt`. This overrides the
compiled-in URL, so you can test the flow without rebuilding.

## Manual release (if you do not use the script)

```powershell
# 1. Update version.py, then build
.\build_exe.bat

# 2. Generate the manifest
python make_update_manifest.py dist\Zynk-Setup.exe `
  "https://github.com/SalimShakir/zynk/releases/download/v1.1.0/Zynk-Setup.exe" `
  "What changed"

# 3. Create the release and upload everything
gh release create v1.1.0 dist\Zynk-Setup.exe dist\Zynk.exe dist\Zynk-Portable.zip update.json `
  --repo SalimShakir/zynk --title "Zynk 1.1.0" --notes "What changed" --latest
```

## Notes

- `update.json` is generated and ignored by git; it is uploaded as a release asset.
- Never publish a manifest whose version is not actually newer; the app ignores it.
- GitHub may cache the `latest` redirect for a short time after a release.
- A deleted release can break the manifest URL until another release becomes
  “latest”. Prefer publishing a fixed release over deleting one.
