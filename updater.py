"""Update checker for Zynk.

The app fetches a small JSON manifest, compares versions, downloads the
new installer, verifies its SHA-256, and launches it.

Manifest format (update.json):
{
  "version": "1.1.0",
  "url": "https://.../Zynk-Setup.exe",
  "sha256": "hex sha256 of the setup exe",
  "notes": "What changed (optional)"
}
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.request

from version import __version__

# The manifest is published as a GitHub Release asset. The "latest" URL is
# stable between releases and always points at the newest update.json.
# Can also be set with the ZYNK_UPDATE_URL environment variable or with
# %LOCALAPPDATA%\Zynk\update_url.txt (useful for testing without a rebuild).
UPDATE_MANIFEST_URL = (
    "https://github.com/SalimShakir/zynk/releases/latest/download/update.json"
)

REQUEST_TIMEOUT = 12


class UpdateError(Exception):
    pass


def _config_dir():
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Zynk")


def manifest_url():
    # Updates are delivered as an Inno Setup .exe installer (Windows only).
    if sys.platform != "win32":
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


def check_for_update(url=None):
    """Return update info dict if a newer version exists, else None."""
    url = url or manifest_url()
    if not url:
        return None

    request = urllib.request.Request(
        url, headers={"User-Agent": f"Zynk/{__version__}", "Cache-Control": "no-cache"}
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        data = json.load(response)

    remote_version = str(data.get("version", "")).strip()
    setup_url = data.get("url") or data.get("setup_url")
    if not remote_version or not setup_url:
        raise UpdateError("The update manifest is missing 'version' or 'url'.")
    if not is_newer(remote_version):
        return None

    return {
        "version": remote_version,
        "url": setup_url,
        "sha256": str(data.get("sha256", "")).lower().strip(),
        "notes": str(data.get("notes", "")),
    }


def download_update(info, progress=None):
    """Download the installer, verify SHA-256, and return the local path."""
    url = info["url"]
    expected = info.get("sha256", "")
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
            "The downloaded update failed the SHA-256 check and was discarded."
        )
    return path, actual


def launch_installer(path):
    """Start the downloaded Inno Setup installer. The caller should exit."""
    subprocess.Popen(
        [path, "/SILENT", "/NORESTART", "/SUPPRESSMSGBOXES"],
        close_fds=True,
    )


def current_version():
    return __version__
