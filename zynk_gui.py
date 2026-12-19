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
from tkinter import filedialog, messagebox

from PIL import Image, ImageTk

import server
import updater
from features import (
    CAP_AUDIO, CAP_AUTOMATION, CAP_DEVACTIVITY, CAP_DISPLAY,
    CAP_MONITOR, CAP_NOTIFY, CAP_PC, CAP_TRANSFER,
)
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
        self._refresh_grants()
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
            height = max(height, 720)  # always tall enough for the QR card + all rows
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
        # Single container so we can swap the whole screen between "main"
        # and "settings" with a slide animation instead of an instant flip.
        self._view = tk.Frame(self, bg=BG)
        self._view.pack(fill="both", expand=True, padx=20, pady=12)
        self._animating = False

        # Main view: pairing + connection.
        self._main_frame = tk.Frame(self._view, bg=BG)
        # Settings view: hostnames + permissions.
        self._settings_frame = tk.Frame(self._view, bg=BG)

        self._build_main_view()
        self._build_settings_view()

        # Main starts packed so the window sizes to fit all content.
        # Settings sits unpacked; during the slide both are temporarily
        # placed, then the visible one is packed again.
        self._main_frame.pack(fill="both", expand=True)

    def _build_main_view(self):
        f = self._main_frame

        # Brand row: brand on left, settings gear icon on right (no background).
        brand_row = tk.Frame(f, bg=BG)
        brand_row.pack(fill="x", pady=(0, 8))

        brand = tk.Frame(brand_row, bg=BG)
        brand.pack(side="left")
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

        self.settings_icon = tk.Label(
            brand_row, text="Settings", bg=BG, fg=MUTED,
            font=(FONT, 11), cursor="hand2",
        )
        self.settings_icon.pack(side="right", padx=(0, 4))
        self.settings_icon.bind("<Enter>", lambda _e: self.settings_icon.configure(fg=ACCENT))
        self.settings_icon.bind("<Leave>", lambda _e: self.settings_icon.configure(fg=MUTED))
        self.settings_icon.bind("<Button-1>", lambda _e: self._show_settings())

        # Status pill: moved up, directly under the brand row.
        self.status = tk.Frame(f, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        self.status.pack(fill="x", pady=(0, 8))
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
            self._driver_banner = self._make_driver_banner(f)

        # QR card: white box that the QR code fills as much as possible.
        qr_card = self.qr_card = tk.Frame(f, bg="#ffffff", bd=0, highlightthickness=0)
        qr_card.pack(pady=(0, 10))
        self.qr_label = tk.Label(qr_card, bg="#ffffff", bd=0)
        self.qr_label.pack(padx=3, pady=3)

        # PIN
        tk.Label(f, text="PAIRING PIN", bg=BG, fg=MUTED, font=(FONT, 8, "bold")).pack()
        self.pin_label = tk.Label(f, text="", bg=BG, fg=ACCENT, font=(MONO, 26, "bold"))
        self.pin_label.pack(pady=(0, 6))

        # Address (click copies the pairing link)
        self.url_label = tk.Label(
            f, text="", bg=CARD_2, fg=TEXT, font=(MONO, 10), padx=12, pady=8,
            highlightbackground=BORDER, highlightthickness=1, cursor="hand2",
        )
        self.url_label.pack(fill="x")
        self.url_label.bind("<Button-1>", lambda _e: self.copy_link())

        self.fallback_url_label = tk.Label(
            f, text="", bg=BG, fg=MUTED, font=(MONO, 8), cursor="hand2",
        )
        self.fallback_url_label.pack(pady=(5, 0))
        self.fallback_url_label.bind("<Button-1>", lambda _e: self.copy_fallback_link())

        self.remote_label = tk.Label(f, text="", bg=BG, fg=MUTED, font=(FONT, 8), wraplength=350)
        self.remote_label.pack(pady=(4, 0))

        # Actions
        actions = tk.Frame(f, bg=BG)
        actions.pack(fill="x", pady=(8, 0))
        self._button(actions, "Copy link", self.copy_link, accent=True).pack(
            side="left", expand=True, fill="x"
        )
        tk.Frame(actions, bg=BG, width=8).pack(side="left")
        self._button(actions, "Copy PIN", self.copy_pin, accent=False).pack(
            side="left", expand=True, fill="x"
        )

        # Send a file to the phone. The file is copied into the shared
        # transfer folder; the phone picks it up from its Files card. The
        # copy runs on a worker thread so the window never freezes.
        self._button(actions, "Send file to phone", self.send_file_to_phone,
                     accent=False).pack(side="left", expand=True, fill="x")

        secondary = tk.Frame(f, bg=BG)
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
        footer = tk.Frame(f, bg=BG)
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
            f,
            text="Phone and PC must be on the same Wi-Fi.\nPair once - the phone's home-screen app reconnects by itself.",
            bg=BG, fg=MUTED, font=(FONT, 8), justify="center",
        ).pack(side="bottom", pady=(8, 0))

        if self._driver_banner is not None and not _vigem_driver_installed():
            self._show_driver_banner()

    # Plain-language descriptions for each capability, shown in settings.
    CAP_DESCRIPTIONS = {
        CAP_TRANSFER: "Send and receive files between this PC and your phone.",
        CAP_NOTIFY: "Show phone alerts from this PC (toasts, reminders, etc.).",
        CAP_AUDIO: "Change volume and audio apps on this PC.",
        CAP_PC: "See open windows and running apps on this PC.",
        CAP_DISPLAY: "Change screen brightness on this PC.",
        CAP_MONITOR: "See CPU, RAM, disk and network usage on this PC.",
        CAP_AUTOMATION: "Create and edit automation rules on this PC.",
        CAP_DEVACTIVITY: "See coding project activity from this PC.",
    }

    def _build_settings_view(self):
        """Settings screen: remote access + paired device permissions.

        Scrollable canvas so long device lists never run off the bottom.
        Smaller headings so nothing gets cut off horizontally.
        Cards, inline toggles and truncated IDs — nothing clipped or
        cramped, no raw debug output.
        """
        f = self._settings_frame = tk.Frame(self._view, bg=BG)

        # Scrollable canvas wrapper.
        self._settings_canvas = tk.Canvas(
            f, bg=BG, highlightthickness=0, bd=0,
        )
        self._settings_scroll = tk.Scrollbar(
            f, orient="vertical", command=self._settings_canvas.yview,
            bg=CARD_2, troughcolor=BG, width=10,
        )
        self._settings_inner = tk.Frame(self._settings_canvas, bg=BG)
        self._settings_inner.bind(
            "<Configure>",
            lambda _e: self._settings_canvas.configure(
                scrollregion=self._settings_canvas.bbox("all")
            ),
        )
        self._settings_canvas.create_window(
            (0, 0), window=self._settings_inner, anchor="nw",
            tags="inner",
        )
        self._settings_canvas.configure(yscrollcommand=self._settings_scroll.set)

        # Keep the inner frame width matching the canvas so nothing
        # scrolls horizontally (only vertical scrolling is needed).
        def _fit_inner_width(_e):
            canvas_w = self._settings_canvas.winfo_width()
            if canvas_w > 1:
                self._settings_canvas.itemconfig(
                    "inner", width=canvas_w
                )
        self._settings_canvas.bind("<Configure>", _fit_inner_width)

        self._settings_canvas.pack(side="left", fill="both", expand=True)
        self._settings_scroll.pack(side="right", fill="y")

        # Header bar with back button.
        head = tk.Frame(self._settings_inner, bg=BG)
        head.pack(fill="x", pady=(0, 14))
        back = tk.Label(
            head, text="← Back", bg=BG, fg=ACCENT,
            font=(FONT, 12), cursor="hand2",
        )
        back.pack(side="left")
        back.bind("<Button-1>", lambda _e: self._show_main())
        tk.Label(head, text="Settings", bg=BG, fg=TEXT,
                 font=(FONT, 14, "bold")).pack(side="left", padx=(14, 0))

        # ===== Remote access =====
        card = tk.Frame(self._settings_inner, bg=CARD,
                        highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="x", pady=(0, 16))
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=16, pady=14)

        row = tk.Frame(inner, bg=CARD)
        row.pack(fill="x", pady=(0, 12))
        self.remote_toggle_var = tk.BooleanVar(value=False)
        self.remote_toggle = tk.Checkbutton(
            row, text="Enable remote access", variable=self.remote_toggle_var,
            bg=CARD, fg=TEXT, selectcolor=CARD_2, activebackground=CARD,
            activeforeground=TEXT, font=(FONT, 11, "bold"),
            command=self._toggle_remote_access,
        )
        self.remote_toggle.pack(side="left")

        tk.Label(
            inner, text="Approved addresses your phone can use to reach this PC "
                        "when you're away from home Wi-Fi.",
            bg=CARD, fg=MUTED, font=(FONT, 8), justify="left",
            wraplength=330,
        ).pack(anchor="w", pady=(0, 10))

        self.remote_hosts_inner = tk.Frame(inner, bg=CARD)
        self.remote_hosts_inner.pack(fill="x", pady=(0, 10))

        host_row = tk.Frame(inner, bg=CARD)
        host_row.pack(fill="x")
        self.host_entry = tk.Entry(
            host_row, bg=CARD_2, fg=TEXT, insertbackground=TEXT, relief="flat",
            font=(MONO, 9), highlightthickness=1, highlightbackground=BORDER,
        )
        self.host_entry.pack(side="left", expand=True, fill="x", ipady=4)
        self.host_entry.bind("<Return>", lambda _e: self.allow_host())
        self._button(host_row, "Add", self.allow_host, accent=False).pack(
            side="left", padx=(8, 0)
        )

        # ===== Paired devices =====
        tk.Label(
            self._settings_inner, text="Paired phones & permissions",
            bg=BG, fg=TEXT, font=(FONT, 14, "bold"),
        ).pack(anchor="w", pady=(0, 8))
        tk.Label(
            self._settings_inner,
            text="Each phone below can do different things on this PC. "
                 "Turn a permission on or off for any phone.",
            bg=BG, fg=MUTED, font=(FONT, 8), justify="left",
            wraplength=330,
        ).pack(anchor="w", pady=(0, 14))

        self.devices_inner = tk.Frame(self._settings_inner, bg=BG)
        self.devices_inner.pack(fill="x")

    def _refresh_remote_hosts(self):
        """Refresh the approved hostnames list with inline remove buttons."""
        for widget in self.remote_hosts_inner.winfo_children():
            widget.destroy()
        try:
            hosts = server.load_allowed_hosts()
        except Exception:
            hosts = []
        if not hosts:
            empty = tk.Label(
                self.remote_hosts_inner, text="No addresses approved yet.",
                bg=CARD, fg=MUTED, font=(FONT, 8, "italic"),
            )
            empty.pack(anchor="w", pady=(2, 0))
            return
        for host in hosts:
            row = tk.Frame(self.remote_hosts_inner, bg=CARD_2)
            row.pack(fill="x", pady=(0, 4))
            chip = tk.Label(
                row, text=host, bg=CARD_2, fg=TEXT, font=(MONO, 9),
                anchor="w", wraplength=240,
            )
            chip.pack(side="left", fill="x", expand=True, padx=(8, 0), pady=4)
            remove = tk.Label(
                row, text="×", bg=CARD_2, fg=MUTED, font=(FONT, 12, "bold"),
                cursor="hand2",
            )
            remove.pack(side="right", padx=(0, 8), pady=4)
            remove.bind("<Button-1>", lambda _e, h=host: self.forget_host_by_name(h))
        self._after_idle_scroll_top()

    def _refresh_devices(self):
        """Rebuild device permission cards for connected phones only."""
        for widget in self.devices_inner.winfo_children():
            widget.destroy()
        try:
            connected = server.connected_device_ids()
        except Exception:
            connected = []
        try:
            capabilities = server.feature_capabilities()
        except Exception:
            capabilities = []

        if not connected:
            empty = tk.Label(
                self.devices_inner, text="No phones connected right now. "
                                         "Pair a phone to manage its permissions.",
                bg=BG, fg=MUTED, font=(FONT, 9, "italic"),
            )
            empty.pack(anchor="w", pady=(2, 0))
            return

        # Build a map of device -> friendly index (based on connected order)
        for i, device in enumerate(connected, 1):
            self._build_device_card(device, i, capabilities)
        self._after_idle_scroll_top()

    def _after_idle_scroll_top(self):
        """Scroll settings back to top after content changes."""
        self.after_idle(lambda: self._settings_canvas.yview_moveto(0))

    def _build_device_card(self, device, index, capabilities):
        """One card per paired phone with permission toggles and inline remove."""
        short = device[-8:] if len(device) > 8 else device
        held = set()
        try:
            held = set(server.feature_grants(device))
        except Exception:
            held = set()

        card = tk.Frame(self.devices_inner, bg=CARD,
                        highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="x", pady=(0, 10))

        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=14, pady=12)

        # Header row: nickname + short ID + copy button
        header = tk.Frame(inner, bg=CARD)
        header.pack(fill="x", pady=(0, 8))

        name_label = tk.Label(
            header, text=f"Phone {index}", bg=CARD, fg=TEXT,
            font=(FONT, 11, "bold"),
        )
        name_label.pack(side="left")

        id_label = tk.Label(
            header, text=f"· {short}", bg=CARD, fg=MUTED,
            font=(MONO, 9),
        )
        id_label.pack(side="left", padx=(6, 0))

        copy_btn = tk.Label(
            header, text="📋", bg=CARD, fg=MUTED, font=(FONT, 10),
            cursor="hand2",
        )
        copy_btn.pack(side="right", padx=(4, 0))
        copy_btn.bind("<Button-1>", lambda _e, d=device: self._copy_device_id(d))

        # Permissions: toggle switches, two columns
        gated_caps = [(cap, label) for cap, label in capabilities
                      if cap not in (CAP_AUDIO, CAP_DISPLAY)]
        head_row = tk.Frame(inner, bg=CARD)
        head_row.pack(fill="x", pady=(8, 6))
        tk.Label(
            head_row, text="Permissions", bg=CARD, fg=MUTED,
            font=(FONT, 8, "bold"),
        ).pack(side="left")
        gated_ids = [cap for cap, _ in gated_caps]
        all_on = bool(gated_ids) and all(cap in held for cap in gated_ids)
        enable_all = tk.Label(
            head_row, text="Disable all" if all_on else "Enable all",
            bg=CARD, fg=RED if all_on else ACCENT,
            font=(FONT, 8, "bold"), cursor="hand2",
        )
        enable_all.pack(side="right")
        enable_all.bind(
            "<Button-1>",
            lambda _e, d=device, caps=gated_ids:
                self._toggle_all_permissions(d, caps),
        )
        self._device_perm_buttons = getattr(
            self, '_device_perm_buttons', {}
        )
        self._device_perm_buttons[device] = (enable_all, gated_ids)

        perms_inner = tk.Frame(inner, bg=CARD)
        perms_inner.pack(fill="x")

        self._device_toggles = getattr(self, '_device_toggles', {})
        self._device_toggles[device] = {}

        max_cols = 2
        r = 0
        c = 0
        # Audio volume and brightness work by default — they are not gated
        # behind a permission grant, so they are not shown as toggles here.
        for cap, label in gated_caps:
            desc = self.CAP_DESCRIPTIONS.get(cap, "")
            enabled = cap in held

            var = tk.BooleanVar(value=enabled)
            cb = tk.Checkbutton(
                perms_inner, text=label, variable=var,
                bg=CARD, fg=TEXT if enabled else MUTED,
                selectcolor=CARD_2, activebackground=CARD,
                activeforeground=TEXT, font=(FONT, 9),
                command=lambda c=cap, d=device, v=var: self._toggle_device_permission(d, c, v),
            )
            cb.grid(row=r, column=c, sticky="w", padx=(0, 12), pady=2)

            desc_label = tk.Label(
                perms_inner, text=desc, bg=CARD, fg=MUTED,
                font=(FONT, 7), justify="left",
                wraplength=150,
            )
            desc_label.grid(row=r, column=c, sticky="w", padx=(22, 0),
                            pady=(10, 2))

            self._device_toggles[device][cap] = (var, cb)

            c += 1
            if c >= max_cols:
                c = 0
                r += 1

        # Remove this phone
        revoke = tk.Label(
            inner, text="Remove this phone", bg=CARD, fg=RED,
            font=(FONT, 8), cursor="hand2",
        )
        revoke.pack(anchor="e", pady=(10, 0))
        revoke.bind("<Button-1>", lambda _e, d=device: self._forget_device(d))

    def _device_all_enabled(self, device, caps):
        """True when every gated permission is currently granted."""
        if not caps:
            return False
        try:
            held = set(server.feature_grants(device))
        except Exception:
            held = set()
        return all(cap in held for cap in caps)

    def _update_enable_all_button(self, device):
        """Flip the per-device Enable/Disable all label to match grants."""
        entry = getattr(self, '_device_perm_buttons', {}).get(device)
        if not entry:
            return
        button, caps = entry
        all_on = self._device_all_enabled(device, caps)
        try:
            button.configure(
                text="Disable all" if all_on else "Enable all",
                fg=RED if all_on else ACCENT,
            )
        except Exception:
            pass

    def _toggle_all_permissions(self, device, caps):
        """Enable every gated permission, or disable them all if already on."""
        disabling = self._device_all_enabled(device, caps)
        all_ok = True
        for cap in caps:
            try:
                if disabling:
                    server.revoke_feature_capability(device, cap)
                elif not server.grant_feature_capability(device, cap):
                    all_ok = False
            except Exception:
                all_ok = False
        toggles = getattr(self, '_device_toggles', {}).get(device, {})
        for cap in caps:
            if cap not in toggles:
                continue
            var, cb = toggles[cap]
            var.set(not disabling)
            cb.configure(fg=MUTED if disabling else TEXT)
        self._update_enable_all_button(device)
        if disabling:
            msg, fg = "All permissions disabled", ACCENT
        elif all_ok:
            msg, fg = "All permissions enabled", ACCENT
        else:
            msg, fg = "Some permissions could not be enabled", RED
        self.status_label.configure(text=msg, fg=fg)
        self.after(2000, self._reset_status)

    def _toggle_device_permission(self, device, cap, var):
        """Enable or disable one permission for one device."""
        enabled = var.get()
        try:
            if enabled:
                server.grant_feature_capability(device, cap)
            else:
                server.revoke_feature_capability(device, cap)
        except Exception:
            var.set(not enabled)
            return
        if device in self._device_toggles and cap in self._device_toggles[device]:
            _, cb = self._device_toggles[device][cap]
            cb.configure(fg=TEXT if enabled else MUTED)
        self._update_enable_all_button(device)
        self.status_label.configure(text="Permissions updated", fg=ACCENT)
        self.after(2000, self._reset_status)

    def _copy_device_id(self, device):
        try:
            self.clipboard_clear()
            self.clipboard_append(device)
            self.status_label.configure(text="Device ID copied", fg=ACCENT)
            self.after(1800, self._reset_status)
        except Exception:
            pass

    def _forget_device(self, device):
        try:
            capabilities = server.feature_capabilities()
            for cap, _ in capabilities:
                try:
                    server.revoke_feature_capability(device, cap)
                except Exception:
                    pass
        except Exception:
            pass
        self._refresh_devices()
        self.status_label.configure(text="Phone removed", fg=ACCENT)
        self.after(2000, self._reset_status)

    def _toggle_remote_access(self):
        enabled = self.remote_toggle_var.get()
        self.status_label.configure(
            text=f"Remote access {'enabled' if enabled else 'disabled'}",
            fg=ACCENT,
        )
        self.after(2000, self._reset_status)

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
        self._refresh_remote_hosts()
        self.status_label.configure(text=f"Allowed {stored}", fg=ACCENT)
        self.after(1800, self._reset_status)

    def forget_host_by_name(self, host):
        try:
            server.remove_allowed_host(host)
        except Exception:
            pass
        self._refresh_remote_hosts()
        self.status_label.configure(text=f"Removed {host}", fg=ACCENT)
        self.after(2000, self._reset_status)

    def _refresh_grants(self):
        """Refresh both remote hosts and device permission cards."""
        self._refresh_remote_hosts()
        self._refresh_devices()

    def _slide(self, from_frame, to_frame, to_settings):
        """Slide `from_frame` out and `to_frame` in smoothly.

        The visible frame is packed; during animation both frames are
        placed and animated, then the incoming frame is packed again.
        No pack_forget flash after the animation completes.
        """
        if self._animating:
            return
        self._animating = True

        view_w = self._view.winfo_width() or 420
        steps = 10
        step_delay = 14  # ~140 ms total

        if to_settings:
            from_start, from_end = 0, -view_w
            to_start, to_end = view_w, 0
        else:
            from_start, from_end = 0, view_w
            to_start, to_end = -view_w, 0

        # Place both frames for the animation.
        from_frame.pack_forget()
        from_frame.place(x=from_start, y=0, relwidth=1, relheight=1)
        to_frame.place(x=to_start, y=0, relwidth=1, relheight=1)
        to_frame.lift()

        def step(i):
            if i > steps:
                from_frame.place_forget()
                to_frame.place_forget()
                to_frame.pack(fill="both", expand=True)
                self._animating = False
                return
            t = i / steps
            t = 1 - (1 - t) ** 2  # ease-out
            from_frame.place(
                x=int(from_start + (from_end - from_start) * t), y=0,
                relwidth=1, relheight=1,
            )
            to_frame.place(
                x=int(to_start + (to_end - to_start) * t), y=0,
                relwidth=1, relheight=1,
            )
            self.after(step_delay, lambda: step(i + 1))

        step(0)

    def _show_main(self):
        """Show the main pairing screen with a slide back."""
        self._slide(self._settings_frame, self._main_frame, to_settings=False)
        self.settings_icon.configure(fg=MUTED)

    def _show_settings(self):
        """Show the settings screen (hostnames + permissions) with a slide."""
        if self._animating:
            return
        self._refresh_grants()
        self._slide(self._main_frame, self._settings_frame, to_settings=True)
        self.settings_icon.configure(fg=ACCENT)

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
            img = img.resize((260, 260), Image.LANCZOS)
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

    def send_file_to_phone(self):
        """Pick a file and put it in the phone's shared folder."""
        try:
            path = filedialog.askopenfilename(
                parent=self,
                title="Send file to phone",
            )
        except Exception:
            return
        if not path:
            return
        name = os.path.basename(path)

        def worker():
            try:
                with open(path, "rb") as fh:
                    info = server.TRANSFER.save_bytes(name, fh.read())
            except Exception as exc:
                self._post(lambda: self.status_label.configure(
                    text="Could not send that file", fg=RED))
                return
            try:
                server.publish_transfer_ready(info)
            except Exception:
                pass
            self._post(lambda: self.status_label.configure(
                text=f"Ready for the phone: {info.get('name', name)}", fg=ACCENT))
            self._post(lambda: self.after(2400, self._reset_status))

        threading.Thread(target=worker, daemon=True, name="zynk-send-file").start()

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
        # A forgotten phone's permissions go with it. (They would also
        # stop working on their own, because re-pairing mints a new
        # token and therefore a new fingerprint - but leaving dead grants
        # behind in the store would be untidy and confusing.)
        try:
            server.revoke_all_feature_capabilities()
        except Exception:
            pass
        self.pin = server.pairing_pin()  # revocation retires the old PIN too
        self.info = server.build_pairing(self.pin)
        self._refresh_pairing()
        self._refresh_grants()
        self.status_label.configure(text="Trusted phones forgotten", fg=ACCENT)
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
