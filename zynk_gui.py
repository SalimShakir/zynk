"""Zynk desktop window.

Shows the pairing QR code, PIN, address and live phone status. The HTTPS
server runs on a background thread from server.py.
"""

import ctypes
import os
import queue
import sys
import threading
import tkinter as tk
import webbrowser
from tkinter import messagebox

from PIL import Image, ImageTk

import server
import updater
from version import __version__

BG = "#07090d"
CARD = "#12161f"
CARD_2 = "#171c27"
BORDER = "#232a38"
TEXT = "#f3f5f9"
MUTED = "#8a93a6"
ACCENT = "#34d399"
ACCENT_DARK = "#0f2f25"
RED = "#f87171"

FONT = "Segoe UI"
MONO = "Consolas"

VIGEM_URL = "https://github.com/nefarius/ViGEmBus/releases"

MSIX_MARKER = "msix_mode"


def msix_mode():
    """True when running as the Microsoft Store (MSIX) build.

    The Store package drops an empty msix_mode marker file next to
    Zynk.exe (see msix/build_msix.bat); ZYNK_MSIX=1 forces the same
    behavior for testing.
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


def _vigem_driver_installed():
    """True when the ViGEmBus virtual-controller driver file is present."""
    driver = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32", "drivers", "ViGEmBus.sys",
    )
    return os.path.isfile(driver)


# Inbound port the server listens on (server.py).
SERVER_PORT = 8000

# Store-build firewall fix: broaden the desktop build's "Zynk Receiver" rule
# to every network profile, or create it when missing. One elevated
# PowerShell command, so the user sees a single UAC prompt. Public networks
# (phone hotspots) would otherwise silently drop the phone's connection,
# and the Store package must never touch firewall settings on its own - so
# this only runs when the user clicks the footer link and consents.
_FIREWALL_FIX = (
    "if (Get-NetFirewallRule -DisplayName 'Zynk Receiver' -ErrorAction "
    "SilentlyContinue) { Set-NetFirewallRule -DisplayName 'Zynk Receiver' "
    "-Profile Any } else { New-NetFirewallRule -DisplayName 'Zynk Receiver' "
    f"-Direction Inbound -Action Allow -Protocol TCP -LocalPort {SERVER_PORT} "
    "-Profile Any | Out-Null }"
)


class _SHELLEXECUTEINFOW(ctypes.Structure):
    """Minimal ShellExecuteExW structure (mirrors zynk.py)."""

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


def _allow_local_network_rule():
    """Elevate once so inbound TCP 8000 is allowed on every network profile.

    Returns True when the user accepted the UAC prompt and the elevated
    command finished successfully. Blocks while the prompt is open, so it
    must be called from a worker thread.
    """
    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(sei)
    sei.fMask = 0x00000040 | 0x00000100  # NOCLOSEPROCESS | NOASYNC
    sei.lpVerb = "runas"
    sei.lpFile = "powershell.exe"
    sei.lpParameters = f'-NoProfile -Command "{_FIREWALL_FIX}"'
    sei.nShow = 0  # SW_HIDE

    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
        return False  # UAC declined
    if not sei.hProcess:
        return False
    try:
        ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, 60 * 1000)
        code = ctypes.c_ulong(0)
        ctypes.windll.kernel32.GetExitCodeProcess(sei.hProcess, ctypes.byref(code))
        return int(code.value) == 0
    finally:
        ctypes.windll.kernel32.CloseHandle(sei.hProcess)


def _resource(*parts):
    return os.path.join(server.RESOURCE_DIR, *parts)


class ZynkApp(tk.Tk):
    def __init__(self, pin, info):
        super().__init__()
        self.pin = pin
        self.info = info
        self._msix = msix_mode()
        self._driver_banner = None
        self._firewall_busy = False
        self._qr_photo = None
        self._icon_photo = None
        self._status_text = None
        self._connected = False
        self._phone_count = 0
        self._closed = False
        self._update_info = None
        self._updating = False
        self._pairing_busy = False
        self._ui_events = queue.Queue()

        self.title("Zynk")
        self.configure(bg=BG)
        self.resizable(False, False)
        self._set_icon()
        self.protocol("WM_DELETE_WINDOW", self.quit_app)

        self._build_ui()
        self._refresh_pairing()
        self._refresh_allowed_hosts()
        self._center_window(420)
        self._poll_status()
        self.after(100, self._drain_events)
        self.after(3000, self._poll_pairing)
        if not self._msix:
            # Microsoft Store builds are updated through the Store itself.
            self.after(1500, lambda: self._start_update_check(manual=False))

    def _center_window(self, width, height=None):
        self.update_idletasks()
        if height is None:
            # Fit the window to its widgets so every row (including the
            # bottom help text) stays fully visible even when fonts grow
            # with Windows DPI scaling (100%-125%+).
            height = self.winfo_reqheight()
            height = min(height, self.winfo_screenheight() - 80)
        x = max(0, (self.winfo_screenwidth() - width) // 2)
        y = max(0, (self.winfo_screenheight() - height) // 2)
        self.geometry(f"{width}x{height}+{x}+{y}")

    # ------------------------------------------------------------------ UI
    def _set_icon(self):
        try:
            path = _resource("icons", "icon-192.png")
            self._icon_photo = tk.PhotoImage(file=path)
            self.iconphoto(True, self._icon_photo)
        except Exception:
            pass

    def _build_ui(self):
        outer = tk.Frame(self, bg=BG)
        outer.pack(fill="both", expand=True, padx=20, pady=12)

        # Brand row
        brand = tk.Frame(outer, bg=BG)
        brand.pack(fill="x")
        try:
            img = Image.open(_resource("icons", "icon-192.png")).resize((32, 32), Image.LANCZOS)
            self._brand_logo = ImageTk.PhotoImage(img)
            tk.Label(brand, image=self._brand_logo, bg=BG, bd=0).pack(side="left")
        except Exception:
            self._brand_logo = None
        titles = tk.Frame(brand, bg=BG)
        titles.pack(side="left", padx=(10, 0))
        tk.Label(titles, text="Zynk", bg=BG, fg=TEXT, font=(FONT, 15, "bold")).pack(anchor="w")
        tk.Label(titles, text="Phone gamepad receiver", bg=BG, fg=MUTED, font=(FONT, 9)).pack(anchor="w")

        # Status pill
        self.status = tk.Frame(outer, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        self.status.pack(fill="x", pady=(10, 8))
        self.dot = tk.Canvas(self.status, width=10, height=10, bg=CARD, bd=0, highlightthickness=0)
        self.dot.pack(side="left", padx=(12, 6), pady=9)
        self._dot_id = self.dot.create_oval(1, 1, 9, 9, fill=MUTED, outline="")
        self.status_label = tk.Label(
            self.status, text="Waiting for phone", bg=CARD, fg=MUTED, font=(FONT, 10)
        )
        self.status_label.pack(side="left", pady=8)

        # Microsoft Store build: banner linking to the ViGEmBus releases
        # page, shown when gamepad support can't start because the driver
        # is missing. Packed (right above the QR card) only when needed.
        if self._msix:
            self._driver_banner = self._make_driver_banner(outer)

        # QR card
        qr_card = self.qr_card = tk.Frame(outer, bg="#ffffff", bd=0, highlightthickness=0)
        qr_card.pack(pady=(0, 6))
        self.qr_label = tk.Label(qr_card, bg="#ffffff", bd=0)
        self.qr_label.pack(padx=8, pady=6)

        # PIN
        tk.Label(outer, text="PAIRING PIN", bg=BG, fg=MUTED, font=(FONT, 8, "bold")).pack()
        self.pin_label = tk.Label(outer, text="", bg=BG, fg=ACCENT, font=(MONO, 26, "bold"))
        self.pin_label.pack(pady=(0, 6))

        # Address (click copies the pairing link)
        self.url_label = tk.Label(
            outer, text="", bg=CARD_2, fg=TEXT, font=(MONO, 10), padx=12, pady=8,
            highlightbackground=BORDER, highlightthickness=1, cursor="hand2",
        )
        self.url_label.pack(fill="x")
        self.url_label.bind("<Button-1>", lambda _e: self.copy_link())

        self.fallback_url_label = tk.Label(
            outer, text="", bg=BG, fg=MUTED, font=(MONO, 8), cursor="hand2",
        )
        self.fallback_url_label.pack(pady=(5, 0))
        self.fallback_url_label.bind("<Button-1>", lambda _e: self.copy_fallback_link())

        self.remote_label = tk.Label(outer, text="", bg=BG, fg=MUTED, font=(FONT, 8), wraplength=350)
        self.remote_label.pack(pady=(4, 0))

        # Extra hostnames for remote access. The phone's "remote" mode and
        # the Tailscale MagicDNS name are real ways to reach this PC, but the
        # PC cannot guess them: the owner approves a name here and the phone
        # may then use it. Exact names only - no wildcards.
        tk.Label(
            outer, text="ALLOWED HOSTNAMES (remote access)", bg=BG, fg=MUTED,
            font=(FONT, 8, "bold"),
        ).pack(pady=(8, 0))
        self.host_list = tk.Listbox(
            outer, height=2, bg=CARD_2, fg=TEXT, font=(MONO, 9), relief="flat",
            highlightthickness=1, highlightbackground=BORDER, activestyle="none",
            selectbackground=ACCENT_DARK, selectforeground=TEXT,
        )
        self.host_list.pack(fill="x")
        host_row = tk.Frame(outer, bg=BG)
        host_row.pack(fill="x", pady=(4, 0))
        self.host_entry = tk.Entry(
            host_row, bg=CARD_2, fg=TEXT, insertbackground=TEXT, relief="flat",
            font=(MONO, 9), highlightthickness=1, highlightbackground=BORDER,
        )
        self.host_entry.pack(side="left", expand=True, fill="x", ipady=3)
        self._button(host_row, "Allow", self.allow_host, accent=False).pack(
            side="left", padx=(6, 0)
        )
        self._button(host_row, "Remove", self.forget_host, accent=False).pack(
            side="left", padx=(6, 0)
        )

        # Actions
        actions = tk.Frame(outer, bg=BG)
        actions.pack(fill="x", pady=(8, 0))
        self._button(actions, "Copy link", self.copy_link, accent=True).pack(
            side="left", expand=True, fill="x"
        )
        tk.Frame(actions, bg=BG, width=8).pack(side="left")
        self._button(actions, "Copy PIN", self.copy_pin, accent=False).pack(
            side="left", expand=True, fill="x"
        )

        secondary = tk.Frame(outer, bg=BG)
        secondary.pack(fill="x", pady=(6, 0))
        self._button(secondary, "New PIN", self.new_pin, accent=False).pack(
            side="left", expand=True, fill="x"
        )
        tk.Frame(secondary, bg=BG, width=8).pack(side="left")
        self._button(secondary, "Forget phones", self.forget_phones, accent=False).pack(
            side="left", expand=True, fill="x"
        )
        tk.Frame(secondary, bg=BG, width=8).pack(side="left")
        self._button(secondary, "Quit", self.quit_app, accent=False).pack(
            side="left", expand=True, fill="x"
        )

        # Version + update row (bottom)
        footer = tk.Frame(outer, bg=BG)
        footer.pack(side="bottom", fill="x", pady=(8, 0))
        tk.Label(
            footer, text=f"v{__version__}", bg=BG, fg=MUTED, font=(FONT, 8)
        ).pack(side="left")
        if self._msix:
            # Store build: updates arrive through the Microsoft Store.
            tk.Label(
                footer, text="Updates via Microsoft Store", bg=BG, fg=MUTED,
                font=(FONT, 8),
            ).pack(side="right")
            # Public/hotspot networks have no firewall rule for the packaged
            # exe; offer an explicit, consented one-click fix instead of the
            # silent netsh call the desktop build attempts.
            self.network_label = tk.Label(
                footer, text="Phone can't connect?", bg=BG, fg=MUTED,
                font=(FONT, 8, "underline"), cursor="hand2",
            )
            self.network_label.pack(side="right")
            self.network_label.bind(
                "<Button-1>", lambda _e: self._allow_local_network()
            )
        else:
            self.update_label = tk.Label(
                footer, text="Check for updates", bg=BG, fg=MUTED,
                font=(FONT, 8, "underline"), cursor="hand2",
            )
            self.update_label.pack(side="right")
            self.update_label.bind("<Button-1>", lambda _e: self._on_update_click())

        tk.Label(
            outer,
            text="Phone and PC must be on the same Wi-Fi.\nPair once - the phone's home-screen app reconnects by itself.",
            bg=BG, fg=MUTED, font=(FONT, 8), justify="center",
        ).pack(side="bottom", pady=(8, 0))

        if self._driver_banner is not None and not _vigem_driver_installed():
            self._show_driver_banner()

    def _button(self, parent, text, command, accent=False):
        bg = ACCENT if accent else CARD
        fg = "#04140f" if accent else TEXT
        active = "#2bbd8a" if accent else CARD_2
        return tk.Button(
            parent, text=text, command=command, bg=bg, fg=fg,
            activebackground=active, activeforeground=fg,
            relief="flat", bd=0, font=(FONT, 9, "bold"), cursor="hand2",
            padx=12, pady=9, highlightthickness=0,
        )

    # ------------------------------------------------- ViGEmBus banner
    def _make_driver_banner(self, parent):
        """Card explaining that gamepad input needs the ViGEmBus driver.

        Shown only in the Microsoft Store build, where the driver installer
        is never bundled or run: mouse, keyboard, gyro and pen tablet
        features keep working without it.
        """
        banner = tk.Frame(parent, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        text = tk.Frame(banner, bg=CARD)
        text.pack(side="left", fill="both", expand=True, padx=(12, 8), pady=10)
        tk.Label(
            text,
            text="ViGEmBus driver missing - gamepad input is off",
            bg=CARD, fg=RED, font=(FONT, 9, "bold"),
        ).pack(anchor="w")
        tk.Label(
            text,
            text="Mouse, keyboard, gyro and pen work without it.\n"
                 "Install ViGEmBus once, then press Recheck.",
            bg=CARD, fg=MUTED, font=(FONT, 8), justify="left",
        ).pack(anchor="w")
        buttons = tk.Frame(banner, bg=CARD)
        buttons.pack(side="right", padx=(0, 12), pady=10)
        self._button(buttons, "Get ViGEmBus driver", self._open_vigem_page, accent=True).pack(
            fill="x"
        )
        tk.Frame(buttons, bg=CARD, height=6).pack(fill="x")
        self._button(buttons, "Recheck", self._recheck_driver, accent=False).pack(fill="x")
        return banner

    def _show_driver_banner(self):
        if self._driver_banner is None or self._driver_banner.winfo_ismapped():
            return
        self._driver_banner.pack(fill="x", pady=(0, 8), before=self.qr_card)
        self._center_window(420)

    def _open_vigem_page(self):
        try:
            webbrowser.open(VIGEM_URL)
            self.status_label.configure(text="Opening ViGEmBus releases page...", fg=ACCENT)
        except Exception:
            self.status_label.configure(text="Could not open the browser", fg=RED)
        self.after(1800, self._reset_status)

    def _recheck_driver(self):
        if _vigem_driver_installed():
            self._driver_banner.pack_forget()
            self._center_window(420)
            self.status_label.configure(
                text="ViGEmBus found - restart Zynk for gamepad input", fg=ACCENT,
            )
            self.after(4000, self._reset_status)
        else:
            self.status_label.configure(text="ViGEmBus is still missing", fg=RED)
            self.after(1800, self._reset_status)

    # ------------------------------------------------- local network fix
    def _allow_local_network(self):
        """Store build: open inbound :8000 after one consented UAC prompt."""
        if self._firewall_busy:
            return
        self._firewall_busy = True
        self.status_label.configure(
            text="Waiting for administrator permission...", fg=ACCENT
        )

        def worker():
            ok = _allow_local_network_rule()
            self._post(lambda: self._firewall_done(ok))

        threading.Thread(target=worker, daemon=True).start()

    def _firewall_done(self, ok):
        self._firewall_busy = False
        if self._closed:
            return
        if ok:
            self.status_label.configure(
                text="Local network allowed - try your phone now", fg=ACCENT
            )
        else:
            self.status_label.configure(
                text="Administrator permission was declined", fg=RED
            )
        self.after(4000, self._reset_status)

    # -------------------------------------------------------------- data
    def _refresh_pairing(self):
        self.pin_label.configure(text="  ".join(self.pin))
        if self.info.get("local_ok", True):
            self.url_label.configure(text=self.info["url"], fg=TEXT)
            fallback = self.info.get("fallback_url") or ""
            self.fallback_url_label.configure(
                text=f"Fallback IP: {fallback}" if fallback else "",
                fg=MUTED,
            )
        else:
            self.url_label.configure(
                text="No Wi-Fi address - connect this PC to the same network as your phone",
                fg=RED,
            )
            self.fallback_url_label.configure(text="")

        if self.info.get("remote_url"):
            self.remote_label.configure(
                text=f"Remote / Tailscale: {self.info['remote_url']}",
                fg=ACCENT,
            )
        elif self.info.get("remote_status") == "offline":
            self.remote_label.configure(
                text="Tailscale is installed but not connected - open Tailscale and sign in",
                fg=RED if not self.info.get("local_ok", True) else MUTED,
            )
        elif self.info.get("remote_status") == "missing":
            self.remote_label.configure(
                text="Remote / Tailscale: not installed",
                fg=RED if not self.info.get("local_ok", True) else MUTED,
            )
        else:
            self.remote_label.configure(
                text="Remote / Tailscale: not detected",
                fg=RED if not self.info.get("local_ok", True) else MUTED,
            )

        try:
            img = Image.open(self.info["qr_path"]).convert("RGB")
            img = img.resize((180, 180), Image.LANCZOS)
            self._qr_photo = ImageTk.PhotoImage(img)
            self.qr_label.configure(image=self._qr_photo)
        except Exception as exc:
            self.qr_label.configure(text=f"QR error: {exc}", fg="#111111")

    def _poll_pairing(self):
        """Refresh the address when Wi-Fi or Tailscale comes and goes."""
        if self._closed:
            return
        if not self._pairing_busy:
            self._pairing_busy = True
            pin = self.pin

            def worker():
                try:
                    current_pin = server.pairing_pin()  # may have expired
                    current = server.build_pairing(current_pin)
                except Exception:
                    current_pin = pin
                    current = None

                def apply():
                    self._pairing_busy = False
                    if self._closed or current is None:
                        return
                    if current_pin != self.pin:
                        # The server retired an expired PIN: show the new one,
                        # leave the old QR in the past. The 8 s poll is the only
                        # place the window learns about rotation.
                        self.pin = current_pin
                        self.info = current
                        self._refresh_pairing()
                        return
                    changed = (
                        current["ip"] != self.info.get("ip")
                        or current.get("url") != self.info.get("url")
                        or current.get("fallback_url") != self.info.get("fallback_url")
                        or current["remote_url"] != self.info.get("remote_url")
                        or current.get("remote_status") != self.info.get("remote_status")
                        or current["local_ok"] != self.info.get("local_ok")
                    )
                    if changed:
                        self.info = current
                        self._refresh_pairing()

                self._post(apply)

            threading.Thread(target=worker, daemon=True).start()
        self.after(8000, self._poll_pairing)

    def _poll_status(self):
        if self._closed:
            return
        count = server.phone_count()
        connected = count > 0
        if connected != self._connected or count != self._phone_count:
            self._phone_count = count
            self._connected = connected
            if connected:
                self.dot.itemconfigure(self._dot_id, fill=ACCENT)
                self.status_label.configure(
                    text=f"{count} phones connected" if count > 1 else "Phone connected",
                    fg=ACCENT,
                )
            else:
                self.dot.itemconfigure(self._dot_id, fill=MUTED)
                self.status_label.configure(text="Waiting for phone", fg=MUTED)
        self.after(700, self._poll_status)

    def _post(self, func):
        """Queue a callback from a worker thread for the Tk main thread."""
        self._ui_events.put(func)

    def _drain_events(self):
        if self._closed:
            return
        while True:
            try:
                func = self._ui_events.get_nowait()
            except queue.Empty:
                break
            try:
                func()
            except Exception:
                pass
        self.after(120, self._drain_events)

    # ------------------------------------------------------------ actions
    def copy_link(self):
        self._copy(self.info["pair_url"], "Link copied")

    def copy_fallback_link(self):
        fallback_pair = self.info.get("fallback_pair_url")
        if fallback_pair:
            self._copy(fallback_pair, "Fallback link copied")

    def copy_pin(self):
        self._copy(self.pin, "PIN copied")

    def _copy(self, value, message):
        try:
            self.clipboard_clear()
            self.clipboard_append(value)
            self.update()
            self.status_label.configure(text=message, fg=ACCENT)
            self.after(1800, self._reset_status)
        except Exception:
            pass

    def _reset_status(self):
        if self._closed:
            return
        if self._connected:
            text = f"{self._phone_count} phones connected" if self._phone_count > 1 else "Phone connected"
        else:
            text = "Waiting for phone"
        self.status_label.configure(
            text=text,
            fg=ACCENT if self._connected else MUTED,
        )

    def new_pin(self):
        server.disconnect_active()
        self.pin = server.new_pin()
        server.set_pairing_pin(self.pin)
        self.info = server.build_pairing(self.pin)
        self._refresh_pairing()
        self.status_label.configure(text="New PIN ready", fg=ACCENT)
        self.after(1800, self._reset_status)

    def forget_phones(self):
        """Revoke every trusted phone; they fall back to the PIN / QR screen."""
        server.revoke_trusted_devices()
        self.pin = server.pairing_pin()  # revocation retires the old PIN too
        self.info = server.build_pairing(self.pin)
        self._refresh_pairing()
        self.status_label.configure(text="Trusted phones forgotten", fg=ACCENT)
        self.after(1800, self._reset_status)

    # ------------------------------------------------- approved hostnames
    def _refresh_allowed_hosts(self):
        """Show the hostnames the owner approved for remote access."""
        try:
            self.host_list.delete(0, "end")
            for host in sorted(server.load_allowed_hosts()):
                self.host_list.insert("end", host)
        except Exception:
            pass

    def allow_host(self):
        """Approve one hostname so the phone can reach this PC by that name."""
        name = self.host_entry.get().strip()
        if not name:
            return
        try:
            stored = server.add_allowed_host(name)
        except ValueError:
            self.status_label.configure(text=f"Not a valid hostname: {name}", fg=RED)
            self.after(1800, self._reset_status)
            return
        try:
            self.host_entry.delete(0, "end")
        except Exception:
            pass
        self._refresh_allowed_hosts()
        self.status_label.configure(text=f"Allowed {stored}", fg=ACCENT)
        self.after(1800, self._reset_status)

    def forget_host(self):
        """Withdraw an approved hostname (the selected one, or the typed one)."""
        name = ""
        try:
            selection = self.host_list.curselection()
            if selection:
                name = self.host_list.get(selection[0])
        except Exception:
            name = ""
        if not name:
            name = self.host_entry.get().strip()
        if not name:
            return
        if server.remove_allowed_host(name):
            self.status_label.configure(text=f"Removed {name}", fg=ACCENT)
        else:
            self.status_label.configure(text=f"Not allowed: {name}", fg=RED)
        try:
            self.host_entry.delete(0, "end")
        except Exception:
            pass
        self._refresh_allowed_hosts()
        self.after(1800, self._reset_status)

    def quit_app(self):
        if self._closed:
            return
        self._closed = True
        try:
            server.stop_background()
        finally:
            self.destroy()

    # ------------------------------------------------------------ updates
    def _on_update_click(self):
        if self._updating:
            return
        if self._update_info:
            self._install_update()
        else:
            self._start_update_check(manual=True)

    def _start_update_check(self, manual=False):
        if self._closed or self._updating or self._msix:
            return
        if manual:
            self.update_label.configure(text="Checking...", fg=MUTED)
        threading.Thread(
            target=self._check_update_worker, args=(manual,), daemon=True
        ).start()

    def _check_update_worker(self, manual):
        if not updater.manifest_url():
            self._post(lambda: self._update_check_done(None, manual, "not_configured"))
            return
        try:
            info = updater.check_for_update()
            self._post(lambda: self._update_check_done(info, manual, None))
        except Exception as exc:
            error = str(exc)
            self._post(lambda: self._update_check_done(None, manual, error))

    def _update_check_done(self, info, manual, error):
        if self._closed:
            return
        if error == "not_configured":
            self.update_label.configure(text="Check for updates", fg=MUTED)
            if manual:
                messagebox.showinfo(
                    "Zynk",
                    "Update checking is not set up for this build yet.\n\n"
                    "See RELEASING.md to publish update.json.",
                )
            return
        if error:
            self.update_label.configure(text="Check for updates", fg=MUTED)
            if manual:
                messagebox.showwarning(
                    "Zynk", f"Could not check for updates.\n\n{error}"
                )
            return
        if info:
            self._update_info = info
            self.update_label.configure(
                text=f"Update to v{info['version']}", fg=ACCENT, font=(FONT, 9, "bold")
            )
            if manual:
                messagebox.showinfo(
                    "Zynk", f"Version {info['version']} is available.\n\nClick the update link to install it."
                )
        else:
            self.update_label.configure(text="Up to date", fg=MUTED)
            if manual:
                messagebox.showinfo("Zynk", "Zynk is up to date.")
            self.after(4000, self._reset_update_label)

    def _reset_update_label(self):
        if self._closed or self._update_info or self._updating:
            return
        self.update_label.configure(text="Check for updates", fg=MUTED, font=(FONT, 8, "underline"))

    def _install_update(self):
        info = self._update_info
        if not info or self._updating:
            return
        message = (
            f"Update Zynk to version {info['version']}?\n\n"
            "Zynk will close, install the update, and you can reopen it."
        )
        notes = (info.get("notes") or "").strip()
        if notes:
            message += f"\n\nWhat's new:\n{notes}"
        if not messagebox.askyesno("Zynk update", message):
            return

        self._updating = True
        self.update_label.configure(text="Downloading update... 0%", fg=ACCENT)
        threading.Thread(target=self._download_worker, args=(info,), daemon=True).start()

    def _download_worker(self, info):
        def progress(done, total):
            if total:
                percent = int(done * 100 / total)
                self._post(lambda p=percent: self._set_update_progress(p))
            else:
                megabytes = done // (1024 * 1024)
                self._post(
                    lambda mb=megabytes: self.update_label.configure(
                        text=f"Downloading update... {mb} MB", fg=ACCENT
                    )
                )

        try:
            path, _ = updater.download_update(info, progress=progress)
            self._post(lambda p=path: self._update_downloaded(p))
        except Exception as exc:
            error = str(exc)
            self._post(lambda: self._update_failed(error))

    def _set_update_progress(self, percent):
        if self._closed or not self._updating:
            return
        self.update_label.configure(text=f"Downloading update... {percent}%", fg=ACCENT)

    def _update_downloaded(self, path):
        if self._closed:
            return
        self.update_label.configure(text="Installing update...", fg=ACCENT)
        try:
            updater.launch_installer(path)
        except Exception as exc:
            self._update_failed(str(exc))
            return
        self.after(700, self.quit_app)

    def _update_failed(self, error):
        self._updating = False
        if self._closed:
            return
        self.update_label.configure(text="Update failed - retry", fg=RED, font=(FONT, 8, "bold"))
        messagebox.showwarning(
            "Zynk update", f"Could not install the update.\n\n{error}"
        )


def run():
    pin = server.new_pin()
    server.set_pairing_pin(pin)
    info = server.build_pairing(pin)

    try:
        server.start_background()
    except Exception as exc:
        errno = getattr(exc, "errno", None)
        if errno in (98, 10048):
            msg = "Port 8000 is already in use.\n\nClose the other Zynk or Python server and try again."
        else:
            msg = f"Zynk could not start the server:\n\n{exc}"
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Zynk", msg)
        root.destroy()
        raise SystemExit(1)

    app = ZynkApp(pin, info)
    try:
        app.mainloop()
    finally:
        server.stop_background()


if __name__ == "__main__":
    run()
