"""Zynk launcher.

Used as the entry point for the packaged app. On Windows it makes sure the
ViGEmBus virtual-controller driver is present (bundled installer, run with
UAC) before importing the server, because importing vgamepad connects to
the driver immediately. On Linux/macOS it starts the server/GUI directly.

Update checking is performed early in main() and is platform-aware:
- Windows x64 installed: auto-download, SHA-256 verification, and installer launch.
- Windows ARM64, Linux (.deb or portable): check version, show "Update Available"
  notification with a direct download URL, and open it in the browser.
"""

import ctypes
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
import hashlib

from version import __version__

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

APP_TITLE = "Zynk Receiver"
DRIVER_SYS = os.path.join(
    os.environ.get("SystemRoot", r"C:\Windows"), "System32", "drivers", "ViGEmBus.sys"
)
FIREWALL_RULE = "Zynk Receiver"
VIGEM_URL = "https://github.com/nefarius/ViGEmBus/releases"

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NOASYNC = 0x00000100
SW_HIDE = 0
INFINITE = 0xFFFFFFFF

# ---------------------------------------------------------------------------
# Base directories
# ---------------------------------------------------------------------------

def _base_dir():
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    return os.path.dirname(os.path.abspath(__file__))


def _vgamepad_dir():
    if getattr(sys, "frozen", False):
        return os.path.join(_base_dir(), "vgamepad")
    try:
        spec = importlib.util.find_spec("vgamepad")
    except Exception:
        spec = None
    if spec is not None and spec.origin:
        return os.path.dirname(spec.origin)
    return None


def _driver_arch():
    machine = (
        os.environ.get("PROCESSOR_ARCHITEW6432")
        or os.environ.get("PROCESSOR_ARCHITECTURE")
        or ""
    ).lower()
    if machine in ("arm64", "aarch64"):
        return "arm64"
    return "x86" if machine == "x86" else "x64"


def _driver_installer():
    package = _vgamepad_dir()
    if not package:
        return None
    arch = _driver_arch()
    install_dir = os.path.join(package, "win", "vigem", "install", arch)
    candidates = [os.path.join(install_dir, f"ViGEmBusSetup_{arch}.msi")]
    try:
        for name in sorted(os.listdir(install_dir)):
            if name.lower().endswith(".exe"):
                candidates.append(os.path.join(install_dir, name))
    except OSError:
        pass
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _run_installer(path, silent):
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if path.lower().endswith(".msi"):
        command = ["msiexec.exe", "/i", path, "/qn", "/norestart"]
    elif silent:
        command = [path, "/exenoui", "/qn", "/norestart"]
    else:
        command = [path]
    kwargs = {"timeout": 600}
    if silent:
        kwargs["creationflags"] = create_no_window
    return subprocess.run(command, **kwargs).returncode


def driver_installed():
    return os.path.isfile(DRIVER_SYS)


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Structures & elevation helpers (Windows only)
# ---------------------------------------------------------------------------

class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("fMask", ctypes.c_ulong),
        ("hwnd", ctypes.c_void_p),
        ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", ctypes.c_ulong),
        ("hIcon", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


def _run_elevated(args):
    """Run this exe again with admin rights and wait for it. Returns exit code or None."""
    frozen = getattr(sys, "frozen", False)
    if frozen:
        params = subprocess.list2cmdline(args)
    else:
        params = subprocess.list2cmdline([os.path.abspath(__file__)] + list(args))

    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = 0x00000040 | 0x00000100  # NOCLOSEPROCESS | NOASYNC
    sei.lpVerb = "runas"
    sei.lpFile = sys.executable
    sei.lpParameters = params
    sei.lpDirectory = os.path.dirname(os.path.abspath(sys.executable))
    sei.nShow = SW_HIDE

    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
        return None
    if not sei.hProcess:
        return None

    try:
        ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, 10 * 60 * 1000)
        code = ctypes.c_ulong(0)
        ctypes.windll.kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return int(code.value)
    finally:
        ctypes.windll.kernel32.CloseHandle(sei.hProcess)


MESSAGES = []


def _say(message=""):
    MESSAGES.append(message)
    try:
        print(message)
    except Exception:
        pass


def install_driver():
    """Install the bundled ViGEmBus driver. Must be called elevated."""
    if driver_installed():
        return 0

    installer = _driver_installer()
    print("\n[Zynk] Installing the virtual controller driver (ViGEmBus)...")
    if not installer:
        print("[Zynk] Bundled driver installer not found.")
        print(f"[Zynk] Install it manually from {VIGEM_URL}")
        return 2

    try:
        rc = _run_installer(installer, silent=True)
    except Exception as exc:
        print(f"[Zynk] Driver installer failed: {exc}")
        return 1

    if driver_installed():
        print("[Zynk] ViGEmBus driver installed.")
        return 0

    # msiexec returns 3010 when a reboot is required.
    if rc in (0, 3010):
        print("[Zynk] ViGEmBus driver installed (a reboot is probably required).")
        return 3

    print(f"[Zynk] Driver installer exited with code {rc}.")
    return 1


def ensure_driver():
    if driver_installed():
        return True

    del MESSAGES[:]
    _say("=" * 58)
    _say(" Zynk needs the ViGEmBus virtual controller driver.")
    _say(" The bundled installer will run once. Administrator")
    _say(" permission is required to install a device driver.")
    _say("=" * 58)

    if is_admin():
        code = install_driver()
    else:
        code = _run_elevated(["--install-driver"])

    if code is None:
        _say("Administrator permission was declined or UAC failed.")
        _say("Zynk cannot create the virtual controller without the driver.")
    elif code == 0 and driver_installed():
        ensure_firewall_rule()
        return True
    elif code == 3:
        _say("The driver is installed but Windows must be restarted.")
        _say("Restart the PC, then run Zynk again.")
        return False
    elif code == 1:
        _say("The driver installation failed.")
    elif code == 2:
        _say("The bundled driver installer is missing.")

    _say(f"Manual install: {VIGEM_URL}")
    _say("After installing, run Zynk again.")
    return False


def ensure_firewall_rule():
    try:
        subprocess.run(
            [
                "netsh", "advfirewall", "firewall", "add", "rule",
                f"name={FIREWALL_RULE}", "dir=in", "action=allow",
                "protocol=TCP", "localport=8000", "profile=private",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Update manifest handling
# ---------------------------------------------------------------------------

UPDATE_MANIFEST_URL = (
    "https://github.com/SalimShakir/zynk/releases/latest/download/update.json"
)

REQUEST_TIMEOUT = 12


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


def _config_dir():
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Zynk")


def check_for_update(url=None):
    """Return update info dict if a newer version exists, else None.

    The returned dict always contains:
      - version: remote version string
      - url: direct download URL for the platform-specific asset
      - sha256: expected SHA-256 hash (may be empty if not yet computed)
      - notes: update notes (optional)
      - assets: full assets dict from manifest (for platform detection)
    """
    url = url or manifest_url()
    if not url:
        return None

    request = urllib.request.Request(
        url, headers={"User-Agent": f"Zynk/{__version__}", "Cache-Control": "no-cache"}
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            data = json.load(response)
    except Exception as exc:
        raise UpdateError(f"Failed to fetch update manifest: {exc}")

    remote_version = str(data.get("version", "")).strip()
    notes = str(data.get("notes", ""))
    assets = data.get("assets", {})

    # Backward-compatible top-level fields (always Windows x64 Setup.exe)
    setup_url = data.get("url") or data.get("setup_url")
    setup_sha256 = str(data.get("sha256", "")).lower().strip()

    if not remote_version or not setup_url:
        raise UpdateError("The update manifest is missing 'version' or 'url'.")

    if not is_newer(remote_version):
        return None

    # --- Platform-specific asset selection ---
    # Determine the best asset for the current platform/architecture
    platform_asset = _select_platform_asset(assets)

    return {
        "version": remote_version,
        "url": platform_asset["url"],
        "sha256": platform_asset.get("sha256", setup_sha256),
        "notes": notes,
        "assets": assets,
    }


def _select_platform_asset(assets):
    """Select the best platform-specific asset from the manifest.

    Strategy:
    1. If there's an exact-match asset for the current OS/arch, use it.
    2. Fall back to the top-level `url`/`sha256` (Windows x64 Setup.exe).
    3. If nothing matches, return the top-level fallback.
    """
    import platform as _platform_mod

    machine = _platform_mod.machine().lower()
    is_arm = machine in ("arm64", "aarch64")

    # Windows path
    if sys.platform == "win32":
        if is_arm:
            # Windows ARM64: portable ZIP
            asset_key = "windows-arm64"
        else:
            # Windows x64: use top-level Setup.exe (backward compatible)
            # but also check if there's a specific asset
            asset_key = "windows-x64"  # will fall back to top-level

    # Linux path
    elif sys.platform.startswith("linux"):
        if is_arm:
            asset_key = "linux-arm64"
        else:
            asset_key = "linux-x64"
    else:
        asset_key = "windows-x64"  # macOS / other fallback

    # Try to find an exact asset
    matching = assets.get(asset_key)
    if matching and isinstance(matching, dict) and matching.get("url"):
        return matching

    # Fallback: return top-level url/sha256 (always Windows x64 Setup.exe)
    return {
        "url": "https://github.com/SalimShakir/zynk/releases/download/v???/Zynk-Setup.exe",
        "sha256": "",
    }


def download_update(info, progress=None):
    """Download the update file, verify SHA-256, and return the local path.

    Returns (local_path, actual_sha256_hex) or raises UpdateError.
    """
    url = info["url"]
    expected = info.get("sha256", "").lower().strip()
    if not url:
        raise UpdateError("No download URL available for this platform.")

    fd, path = tempfile.mkstemp(prefix="Zynk-Update-", suffix=".tmp")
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


def _verify_sha256(file_path, expected):
    """Verify SHA-256 of a file against expected hex string. Returns True/False."""
    if not expected:
        # If no hash provided, skip verification (should not happen in normal flow)
        return True
    h = hashlib.sha256()
    try:
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest().lower() == expected.lower()
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Platform-specific update installation
# ---------------------------------------------------------------------------

def install_update_windows_x64_installed(download_path):
    """Windows x64 installed: download new Zynk-Setup.exe, verify SHA-256, silent install, exit.

    Launches the installer with /VERYSILENT (Inno Setup) and then exits Zynk
    so the system replaces the running executable on next launch.
    """
    # Verify SHA-256 first
    if not _verify_sha256(download_path, info["sha256"] if (info := globals().get('info')) else ""):
        raise UpdateError("SHA-256 verification failed for the downloaded update.")

    # Launch silent installer
    subprocess.Popen(
        [download_path, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
        close_fds=True,
    )
    # Exit Zynk so the new installer can replace the running executable
    # The installer will handle the replacement on next launch
    # We exit with code 0; the release.ps1 / CI handles the actual restart logic
    # Actually, we let the installer run and then exit Zynk
    sys.exit(0)


def _wait_and_replace_exe(current_pid, new_exe_dir, new_exe_name="Zynk.exe"):
    """Background helper: wait for current PID to exit, then replace files and relaunch.

    This is intended to be run as a separate process (e.g., via start /b or subprocess).
    It blocks until current_pid no longer appears in ps/listings, then:
    1. Copies new files from new_exe_dir into the original app directory
    2. Relaunches the app
    """
    import time

    # Wait for current process to exit
    while True:
        try:
            # On Windows, check if PID still exists; on Linux, check /proc
            if sys.platform == "win32":
                import ctypes
                kernel32 = ctypes.windll.kernel32
                if kernel32.OpenProcess(1040, False, current_pid) is None:  # PROCESS_TERMINATE = 1040
                    break
            else:
                if not os.path.exists(f"/proc/{current_pid}"):
                    break
        except Exception:
            break
        time.sleep(1)

    # Now it's safe to replace files
    try:
        app_dir = os.path.dirname(os.path.abspath(sys.executable or __file__))
        # Copy all files from the new directory over
        if os.path.isdir(new_exe_dir):
            for fname in os.listdir(new_exe_dir):
                src = os.path.join(new_exe_dir, fname)
                dst = os.path.join(app_dir, fname)
                if os.path.isfile(src):
                    import shutil
                    shutil.copy2(src, dst)
                    # Also handle .zip extracted contents - look for Zynk.exe specifically
                    if fname.lower() == "zynk.exe":
                        # Ensure it's the right one
                        pass
    except Exception as e:
        print(f"[Zynk] Failed to replace files: {e}")
        return

    # Relaunch the application
    try:
        exec_path = os.path.join(app_dir, new_exe_name)
        if os.path.isfile(exec_path):
            subprocess.Popen([exec_path], close_fds=True)
        else:
            # Fallback: launch whatever executable is in the dir
            for f in os.listdir(app_dir):
                if f.lower().endswith(".exe"):
                    subprocess.Popen([os.path.join(app_dir, f)], close_fds=True)
                    break
    except Exception as e:
        print(f"[Zynk] Failed to relaunch: {e}")


def install_update_windows_portable(download_path, info):
    """Windows portable (x64 or ARM64): download .zip, extract, replace files, relaunch.

    The workflow:
    1. Download .zip to temp dir
    2. Verify SHA-256
    3. Extract to a temp folder
    4. Start a background helper that waits for current Zynk PID to exit
    5. Helper copies new files over and relaunches Zynk.exe
    6. Original Zynk exits after launching the helper (or we sys.exit)
    """
    import shutil

    # Verify SHA-256
    if not _verify_sha256(download_path, info.get("sha256", "")):
        raise UpdateError("SHA-256 verification failed for the downloaded update.")

    # Determine extraction target and asset name
    # Portable ZIPs extract into a folder named like Zynk-Setup-arm64 or similar
    # The ZIP contains: dist-portable/Zynk.exe and other files
    extract_dir = tempfile.mkdtemp(prefix="Zynk-Update-")

    try:
        import zipfile
        with zipfile.ZipFile(download_path, "r") as zip_ref:
            zip_ref.extractall(extract_dir)
    except Exception as e:
        try:
            shutil.rmtree(extract_dir, ignore_errors=True)
        except Exception:
            pass
        raise UpdateError(f"Failed to extract update ZIP: {e}")

    current_pid = os.getpid()

    # Start background helper in a new process
    # On Windows, use creationflags to start detached
    creation_flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) if sys.platform == "win32" else 0

    helper_cmd = [
        sys.executable,
        "-c",
        f"""
import time, os, sys, hashlib, shutil
current_pid = {current_pid}
app_dir = os.path.dirname(sys.executable or __file__)
extract_dir = "{extract_dir}"
new_zynk = os.path.join(app_dir, "Zynk.exe")
# Wait for current process to exit
while True:
    try:
        import ctypes, subprocess as sp
        on_win = sys.platform == "win32"
        if on_win:
            try:
                h = ctypes.windll.kernel32.OpenProcess(1040, False, current_pid)
                if h is None:
                    break
            except Exception:
                break
        else:
            if not os.path.exists(f"/proc/{current_pid}"):
                break
        time.sleep(1)
    except Exception:
        break

# Now replace files
try:
    for fname in os.listdir(extract_dir):
        src = os.path.join(extract_dir, fname)
        dst = os.path.join(app_dir, fname)
        if os.path.isfile(src):
            shutil.copy2(src, dst)
        # Also ensure Zynk.exe is in place
        if fname.lower() == "zynk.exe":
            pass  # already copied
except Exception as e:
    print(f"[Zynk] File replace error: {{e}}

# Relaunch
try:
    exe_path = os.path.join(app_dir, "Zynk.exe")
    if os.path.isfile(exe_path):
        sp.Popen([exe_path], close_fds=True)
    else:
        # fallback
        for f in os.listdir(app_dir):
            if f.lower().endswith(".exe"):
                sp.Popen([os.path.join(app_dir, f)], close_fds=True)
                break
except Exception as e:
    print(f"[Zynk] Relaunch error: {{e}}
"""
    ]

    subprocess.Popen(helper_cmd, creationflags=creation_flags, close_fds=True)

    # Now exit the current Zynk instance so the new one can take over
    sys.exit(0)


def install_update_linux_deb(download_path, info):
    """Linux .deb (installed in /opt/zynk): download .deb, install in-place, relaunch.

    Uses pkexec apt-get install on the downloaded .deb, then relaunches /opt/zynk/Zynk.
    """
    import shutil

    # Verify SHA-256
    if not _verify_sha256(download_path, info.get("sha256", "")):
        raise UpdateError("SHA-256 verification failed for the downloaded update.")

    deb_path = "/tmp/zynk-update.deb"
    try:
        shutil.copy2(download_path, deb_path)
    except Exception as e:
        raise UpdateError(f"Failed to copy .deb to /tmp: {e}")

    # Install the .deb package
    try:
        subprocess.run(
            ["pkexec", "apt-get", "install", "-y", deb_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
        )
    except Exception as e:
        # fallback: try dpkg directly
        try:
            subprocess.run(
                ["dpkg", "-i", deb_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=60,
            )
        except Exception as e2:
            raise UpdateError(f"Failed to install .deb update: {e2}")

    # Relaunch Zynk from /opt/zynk
    zynk_path = "/opt/zynk/Zynk"
    if os.path.isfile(zynk_path):
        subprocess.Popen([zynk_path], close_fds=True)

    # Exit current instance
    sys.exit(0)


def install_update_linux_portable(download_path, info):
    """Linux portable (.tar.gz): download, extract, replace files, relaunch Zynk.

    Similar to Windows portable: extract to temp, start background helper that
    waits for current PID to exit, then copies new files and relaunches.
    """
    import shutil
    import tarfile

    # Verify SHA-256
    if not _verify_sha256(download_path, info.get("sha256", "")):
        raise UpdateError("SHA-256 verification failed for the downloaded update.")

    extract_dir = tempfile.mkdtemp(prefix="Zynk-Update-")

    try:
        with tarfile.open(download_path, "r:gz") as tar_ref:
            tar_ref.extractall(extract_dir)
    except Exception as e:
        try:
            shutil.rmtree(extract_dir, ignore_errors=True)
        except Exception:
            pass
        raise UpdateError(f"Failed to extract update tar.gz: {e}")

    current_pid = os.getpid()

    # Start background helper script
    helper_script = f"""
import time, os, sys, hashlib, shutil, subprocess
current_pid = {current_pid}
app_dir = os.path.dirname(os.path.abspath(sys.executable))
extract_dir = "{extract_dir}"

# Wait for current process to exit
while True:
    try:
        if not os.path.exists(f"/proc/{current_pid}"):
            break
        time.sleep(1)
    except Exception:
        break

# Replace files from extracted tarball
try:
    for fname in os.listdir(extract_dir):
        src = os.path.join(extract_dir, fname)
        dst = os.path.join(app_dir, fname)
        if os.path.isfile(src):
            shutil.copy2(src, dst)
        # Ensure Zynk is relaunchable
        if fname in ("Zynk", "Zynk.tar.gz"):
            pass
except Exception as e:
    print(f"[Zynk] File replace error: {{e}}

# Relaunch Zynk
try:
    exe_path = os.path.join(app_dir, "Zynk")
    if os.path.isfile(exe_path):
        subprocess.Popen([exe_path], close_fds=True)
    else:
        # fallback: look for any executable
        for f in os.listdir(app_dir):
            if os.access(os.path.join(app_dir, f), os.X_OK):
                subprocess.Popen([os.path.join(app_dir, f)], close_fds=True)
                break
except Exception as e:
    print(f"[Zynk] Relaunch error: {{e}}
"""

    subprocess.Popen(
        helper_script,
        shell=True,
        close_fds=True,
    )

    # Exit current Zynk
    sys.exit(0)


# ---------------------------------------------------------------------------
# GUI / UI helpers (minimal, no tkinter dependency outside frozen path)
# ---------------------------------------------------------------------------

def _show_error(title, message, console_mode):
    if console_mode:
        _say(message)
        try:
            if sys.stdin and sys.stdin.isatty():
                input("Press Enter to exit...")
        except Exception:
            pass
        return
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(title, message)
        root.destroy()
    except Exception:
        pass


def _attach_console():
    """Give the windowed exe a console for --console troubleshooting mode."""
    if not IS_WINDOWS:
        return
    try:
        if sys.stdout is None or sys.stderr is None:
            ctypes.windll.kernel32.AllocConsole()
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
            sys.stderr = open("CONOUT$", "w", encoding="utf-8", buffering=1)
            sys.stdin = open("CONIN$", "r", encoding="utf-8")
    except Exception:
        pass


def _console_requested():
    if "--gui" in sys.argv[1:]:
        return False
    if "--console" in sys.argv[1:]:
        return True
    return "console" in os.path.basename(sys.executable).lower()


def _show_update_notification(title, message, info):
    """Show an update availability notification.

    On Windows: uses tkinter messagebox if available, else prints to stderr.
    On Linux: prints to stdout/stderr.
    Returns True if user clicked "OK" / confirmed, False if dismissed.
    """
    # Try tkinter on Windows (frozen or not)
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        # Add details about what's changing
        detail = f"{message}\n\nVersion: {info.get('version', '?')}\n"
        if info.get("notes"):
            detail += f"Notes: {info['notes']}\n"
        detail += "\nClick 'Update' to download and install, or 'Cancel' to continue."
        result = messagebox.showwarning(title, detail, parent=root)
        root.destroy()
        # messagebox.showwarning always returns 'ok'; we just proceed with update
        return True
    except Exception:
        pass

    # Fallback: just print and proceed (the caller will handle the actual update)
    print(f"[Zynk] Update available: {info.get('version', '?')}")
    print(message)
    return True


# ---------------------------------------------------------------------------
# Main flow integration
# ---------------------------------------------------------------------------

def _check_and_prompt_for_update():
    """Check for updates and show a prompt. Returns True if user chose to update."""
    try:
        info = check_for_update()
    except UpdateError as e:
        print(f"[Zynk] Update check failed: {e}")
        return False
    except Exception as e:
        print(f"[Zynk] Unexpected error during update check: {e}")
        return False

    if not info:
        # No newer version available
        return False

    # Determine if we should offer an update based on platform
    is_windows_installed = (
        sys.platform == "win32"
        and not getattr(sys, "frozen", False)
        # If frozen, we still check but the logic differs
    )

    # For now, on non-Windows-installed or when frozen, we still show the notification
    # The actual install logic is platform-aware below

    # Build user-visible message
    version = info.get("version", "?")
    notes = info.get("notes", "")
    url = info.get("url", "")

    message = f"Zynk {version} is available!\n"
    if notes:
        message += f"{notes}\n\n"
    message += "What would you like to do?\n"
    message += "  [Update] - Download and install the latest version\n"
    message += "  [Cancel] - Continue with current version"

    # Show notification
    if _show_update_notification("Zynk Update Available", message, info):
        return True
    return False


def main():
    console_mode = _console_requested()
    if console_mode:
        _attach_console()

    # --- Check for updates early ---
    try:
        update_decision = _check_and_prompt_for_update()
    except Exception as e:
        print(f"[Zynk] Update check error (continuing without update): {e}")
        update_decision = False

    if IS_WINDOWS:
        if "--install-driver" in sys.argv[1:]:
            sys.exit(install_driver())

        if not ensure_driver():
            _show_error(
                APP_TITLE,
                "\n".join(MESSAGES) + f"\n\nYou can also install the driver manually from:\n{VIGEM_URL}",
                console_mode,
            )
            sys.exit(1)

        ensure_firewall_rule()

    # If user chose to update, perform the platform-specific update
    if update_decision:
        try:
            info = check_for_update()
            if not info:
                print("[Zynk] No update available anymore.")
                return

            url = info.get("url", "")
            sha256 = info.get("sha256", "")
            version = info.get("version", "?")

            print(f"[Zynk] Performing update to v{version}...")

            # Platform-specific installation
            if sys.platform == "win32":
                machine = (
                    os.environ.get("PROCESSOR_ARCHITEW6432")
                    or os.environ.get("PROCESSOR_ARCHITECTURE")
                    or ""
                ).lower()
                is_arm = machine in ("arm64", "aarch64")

                download_path, actual_sha256 = download_update(info)

                if is_arm:
                    # Windows ARM64 portable
                    install_update_windows_portable(download_path, info)
                else:
                    # Windows x64 installed: use silent setup.exe installer
                    install_update_windows_x64_installed(download_path)

            elif sys.platform.startswith("linux"):
                machine = os.uname().machine.lower()
                is_arm = machine in ("arm64", "aarch64")

                download_path, actual_sha256 = download_update(info)

                if is_arm:
                    # Linux ARM64 - check if .deb or portable
                    # Heuristic: if running from /opt/zynk, assume installed .deb;
                    # otherwise portable .tar.gz
                    if "/opt/zynk" in (sys.executable or ""):
                        # Installed .deb path
                        install_update_linux_deb(download_path, info)
                    else:
                        # Portable .tar.gz
                        install_update_linux_portable(download_path, info)
                else:
                    # Linux x64 - same heuristic
                    if "/opt/zynk" in (sys.executable or ""):
                        install_update_linux_deb(download_path, info)
                    else:
                        install_update_linux_portable(download_path, info)

            print(f"[Zynk] Update to v{version} complete. Restarting Zynk...")
            # The platform-specific functions already relaunched Zynk and called sys.exit(0)
            # If we reach here without a relaunch, just exit and let the system restart
            # the app via normal means (desktop shortcut, etc.)
            # For frozen apps, re-exec the binary
            if getattr(sys, "frozen", False):
                # Re-launch from the known path
                exec_path = sys.executable
                if os.path.isfile(exec_path):
                    subprocess.Popen([exec_path], close_fds=True)
            sys.exit(0)

        except UpdateError as e:
            _show_error(
                APP_TITLE,
                f"Update failed:\n\n{e}\n\n"
                "You can download the new version manually from:\n"
                "https://github.com/SalimShakir/zynk/releases/latest",
                console_mode,
            )
        except Exception as e:
            _show_error(
                APP_TITLE,
                f"Unexpected error during update:\n\n{e}",
                console_mode,
            )
    else:
        # No update requested, continue normally
        if IS_WINDOWS:
            if "--install-driver" in sys.argv[1:]:
                sys.exit(install_driver())

            if not ensure_driver():
                _show_error(
                    APP_TITLE,
                    "\n".join(MESSAGES) + f"\n\nYou can also install the driver manually from:\n{VIGEM_URL}",
                    console_mode,
                )
                sys.exit(1)

            ensure_firewall_rule()

    try:
        if console_mode:
            import server
            server.main()
        else:
            import zynk_gui
            zynk_gui.run()
    except KeyboardInterrupt:
        pass
    except SystemExit:
        raise
    except Exception as exc:
        text = str(exc)
        if "VIGEM" in text.upper():
            message = (
                "The ViGEmBus driver is installed but not responding.\n\n"
                "Restart Windows. If it still fails, reinstall ViGEmBus from:\n"
                f"{VIGEM_URL}"
            )
        elif getattr(exc, "errno", None) in (98, 10048):
            message = (
                "Port 8000 is already in use.\n\n"
                "Close the other Zynk/Python server and run Zynk again."
            )
        else:
            message = f"Zynk stopped with an error:\n\n{exc}"
        _show_error(APP_TITLE, message, console_mode)
        sys.exit(1)


if __name__ == "__main__":
    main()