"""Update checker for Zynk.

The app fetches a small JSON manifest, compares versions, downloads the
new installer, verifies its SHA-256, and launches it.

Microsoft Store (MSIX) builds never check for updates here: the Store
delivers them automatically, so manifest_url() returns "" in msix_mode().

Manifest format (update.json):
{
  "version": "1.1.0",
  "url": "https://.../Zynk-Setup.exe",
  "sha256": "hex sha256 of the setup exe",
  "notes": "What changed (optional)",
  "assets": {
    "windows-x64": {"url": "...", "sha256": "..."},
    "windows-arm64": {"url": "...", "sha256": "..."},
    "linux-x64": {"url": "...", "sha256": "..."},
    "linux-arm64": {"url": "...", "sha256": "..."}
  }
}
"""

import hashlib
import json
import os
import subprocess
import sys
import urllib.request
import tempfile

from version import __version__

# The manifest is published as a GitHub Release asset. The "latest" URL is
# stable between releases and always points at the newest update.json.
# Can also be set with the ZYNK_UPDATE_URL environment variable or with
# %LOCALAPPDATA%\Zynk\update_url.txt (useful for testing without a rebuild).
UPDATE_MANIFEST_URL = (
    "https://github.com/SalimShakir/zynk/releases/latest/download/update.json"
)

REQUEST_TIMEOUT = 12

MSIX_MARKER = "msix_mode"


def msix_mode():
    """True when running as the Microsoft Store (MSIX) package.

    The Store delivers updates itself, so the in-app updater is disabled
    here (the GUI also hides its update link). Detected via the empty
    msix_mode marker file msix/build_msix.bat drops next to Zynk.exe, or
    via ZYNK_MSIX=1.
    """
    if os.environ.get("ZYNK_MSIX", "").strip() == "1":
        return True
    try:
        marker = os.path.join(
            os.path.dirname(os.path.abspath(sys.executable)), MSIX_MARKER
        )
        return os.path.isfile(marker) and os.path.getsize(marker) == 0
    except OSError:
        return False


class UpdateError(Exception):
    pass


def _version_tuple(value):
    parts = str(value).strip().lstrip("vV").split(".")
    result = []
    for part in parts:
        digits = "".join(ch for ch in part if ch.isdigit())
        result.append(int(digits) if digits else 0)
    while len(result) < 3:
        result.append(0)
    return tuple(result)


def is_newer(remote, current=__version__):
    return _version_tuple(remote) > _version_tuple(current)


def manifest_url():
    # Updates are delivered as an Inno Setup .exe installer (Windows only).
    # The Microsoft Store (MSIX) package updates through the Store instead.
    if sys.platform != "win32" or msix_mode():
        return ""
    env = os.environ.get("ZYNK_UPDATE_URL", "").strip()
    if env:
        return env
    try:
        path = os.path.join(_config_dir(), "update_url.txt")
        with open(path, "r", encoding="utf-8") as f:
            value = f.read().strip()
        if value:
            return value
    except Exception:
        pass
    return UPDATE_MANIFEST_URL.strip()


def _config_dir():
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Zynk")


def check_for_update(url=None):
    """Return update info dict if a newer version exists, else None.

    The returned dict has the same format as before for backward compatibility
    with zynk_gui.py:

    {
        "version": "1.2.3",
        "url": "https://.../Zynk-Setup.exe",
        "sha256": "hex sha256",
        "notes": "What changed"
    }

    The manifest is expected to have an "assets" dict with platform-specific
    URLs, e.g.:

        "assets": {
            "windows-x64": {"url": "...", "sha256": "..."},
            "windows-arm64": {"url": "...", "sha256": "..."},
            "linux-x64": {"url": "...", "sha256": "..."},
            "linux-arm64": {"url": "...", "sha256": "..."}
        }

    If "assets" is present, the function selects the appropriate asset for the
    current platform/architecture. If absent or no match, it falls back to the
    top-level "url" and "sha256" fields (backward compatible with v1.4.x).
    """
    url = url or manifest_url()
    if not url:
        return None

    request = urllib.request.Request(
        url, headers={"User-Agent": f"Zynk/{__version__}", "Cache-Control": "no-cache"}
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        data = json.load(response)

    remote_version = str(data.get("version", "")).strip()
    notes = str(data.get("notes", ""))
    assets = data.get("assets", {})

    # Backward-compatible: try to find platform-specific asset first
    setup_url = data.get("url")
    setup_sha256 = str(data.get("sha256", "")).lower().strip()

    # Select the best asset for the current platform
    selected = _select_asset(assets)

    if selected and isinstance(selected, dict):
        url = selected.get("url", setup_url) or setup_url
        sha256 = selected.get("sha256", setup_sha256) or setup_sha256
    else:
        # Fall back to top-level fields (v1.4.x compatibility)
        url = setup_url or url
        sha256 = setup_sha256

    if not remote_version or not url:
        raise UpdateError("The update manifest is missing 'version' or 'url'.")

    if not is_newer(remote_version):
        return None

    return {
        "version": remote_version,
        "url": url,
        "sha256": sha256,
        "notes": notes,
    }


def _select_asset(assets):
    """Select the best platform-specific asset from the assets dict.

    Returns a dict like {"url": "...", "sha256": "..."} or None if no match.
    """
    import platform as _platform_mod

    machine = _platform_mod.machine().lower()
    is_arm = machine in ("arm64", "aarch64")
    is_linux = sys.platform.startswith("linux")
    is_windows = sys.platform == "win32"

    # Determine the key based on platform
    if is_windows:
        if is_arm:
            key = "windows-arm64"
        else:
            key = "windows-x64"
    elif is_linux:
        if is_arm:
            key = "linux-arm64"
        else:
            key = "linux-x64"
    else:
        # macOS or other — fall back to top-level
        return None

    # Look up the asset
    selected = assets.get(key)
    if selected and isinstance(selected, dict) and selected.get("url"):
        return selected

    # No matching asset found; fall back to None (caller will use top-level)
    return None


def download_update(info, progress=None):
    """Download the installer, verify SHA-256, and return the local path.

    Returns (local_path, actual_sha256_hex) or raises UpdateError.
    """
    url = info["url"]
    expected = info.get("sha256", "").lower().strip()
    if not url:
        raise UpdateError("No download URL available.")

    fd, path = tempfile.mkstemp(prefix="Zynk-Update-", suffix=".exe")
    os.close(fd)

    digest = hashlib.sha256()
    request = urllib.request.Request(url, headers={"User-Agent": f"Zynk/{__version__}"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response, open(path, "wb") as out:
            total = int(response.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    except Exception:
        try:
            os.remove(path)
        except Exception:
            pass
        raise

    actual = digest.hexdigest()
    if expected and actual != expected:
        try:
            os.remove(path)
        except Exception:
            pass
        raise UpdateError(
            "The downloaded update failed the SHA-256 check and was discarded. "
            f"Expected: {expected}, Got: {actual}"
        )
    return path, actual


def launch_installer(path):
    """Start the downloaded Inno Setup installer. The caller should exit."""
    subprocess.Popen(
        [path, "/SILENT", "/NORESTART", "/SUPPRESSMSGBOXES"],
        close_fds=True,
    )