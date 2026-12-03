"""Zynk launcher.

Used as the entry point for the packaged Zynk.exe. It makes sure the
ViGEmBus virtual-controller driver is present (bundled MSI, installed with
UAC) before importing the server, because importing vgamepad connects to
the driver immediately.
"""

import ctypes
import importlib.util
import os
import subprocess
import sys

APP_TITLE = "Zynk Receiver"
DRIVER_SYS = os.path.join(
    os.environ.get("SystemRoot", r"C:\Windows"), "System32", "drivers", "ViGEmBus.sys"
)
FIREWALL_RULE = "Zynk Receiver TCP"
VIGEM_URL = "https://github.com/nefarius/ViGEmBus/releases"

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NOASYNC = 0x00000100
SW_HIDE = 0
INFINITE = 0xFFFFFFFF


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
    machine = (os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or "").lower()
    return "x86" if machine == "x86" else "x64"


def _driver_msi():
    pkg = _vgamepad_dir()
    if not pkg:
        return None
    arch = _driver_arch()
    path = os.path.join(pkg, "win", "vigem", "install", arch, f"ViGEmBusSetup_{arch}.msi")
    return path if os.path.isfile(path) else None


def driver_installed():
    return os.path.isfile(DRIVER_SYS)


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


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
    sei.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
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


def install_driver():
    """Install the bundled ViGEmBus MSI. Must be called elevated."""
    if driver_installed():
        return 0

    msi = _driver_msi()
    print(f"\n[Zynk] Installing the virtual controller driver (ViGEmBus)...")
    if not msi:
        print("[Zynk] Bundled driver installer not found.")
        print(f"[Zynk] Install it manually from {VIGEM_URL}")
        return 2

    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        rc = subprocess.run(
            ["msiexec.exe", "/i", msi, "/qn", "/norestart"],
            creationflags=create_no_window,
            timeout=600,
        ).returncode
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


def _firewall_rule_exists():
    try:
        rc = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", "name=Zynk Receiver TCP"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).returncode
        return rc == 0
    except Exception:
        return False


def ensure_firewall_rule():
    if _firewall_rule_exists():
        return
    if not is_admin():
        return
    try:
        subprocess.run(
            [
                "netsh", "advfirewall", "firewall", "add", "rule",
                "name=Zynk Receiver TCP", "dir=in", "action=allow",
                "protocol=TCP", "localport=8000", "profile=Private,Public",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        subprocess.run(
            [
                "netsh", "advfirewall", "firewall", "add", "rule",
                "name=Zynk Receiver UDP", "dir=in", "action=allow",
                "protocol=UDP", "profile=Private,Public",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


MESSAGES = []


def _say(message=""):
    MESSAGES.append(message)
    try:
        print(message)
    except Exception:
        pass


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


def _attach_console():
    """Give the windowed exe a console for --console troubleshooting mode."""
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


def main():
    console_mode = _console_requested()
    if console_mode:
        _attach_console()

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
            import zynk_server
            zynk_server.main()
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
