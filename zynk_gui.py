"""Zynk desktop window.

Shows the pairing QR code, PIN, address and live phone status. The HTTPS
server runs on a background thread from zynk_server.py.
"""

import os
import queue
import threading
import tkinter as tk
from tkinter import messagebox

from PIL import Image, ImageTk

import zynk_server as server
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


def _resource(*parts):
    return os.path.join(server.RESOURCE_DIR, *parts)


class ZynkApp(tk.Tk):
    def __init__(self, pin, info):
        super().__init__()
        self.pin = pin
        self.info = info
        self._qr_photo = None
        self._qr_source = "signal" if self._signal_link() else "local"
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
        self._center_window(420, 700)
        self._refresh_pairing()
        self._poll_status()
        self.after(100, self._drain_events)
        self.after(3000, self._poll_pairing)
        self.after(1500, lambda: self._start_update_check(manual=False))

    def _center_window(self, width, height):
        self.update_idletasks()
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

        # QR card
        qr_card = tk.Frame(outer, bg="#ffffff", bd=0, highlightthickness=0)
        qr_card.pack(pady=(2, 8))
        self.qr_label = tk.Label(qr_card, bg="#ffffff", bd=0)
        self.qr_label.pack(padx=8, pady=8)

        # PIN
        tk.Label(outer, text="PAIRING PIN", bg=BG, fg=MUTED, font=(FONT, 8, "bold")).pack()
        self.pin_label = tk.Label(outer, text="", bg=BG, fg=ACCENT, font=(MONO, 26, "bold"))
        self.pin_label.pack(pady=(0, 8))

        # Address (click copies the pairing link)
        self.url_label = tk.Label(
            outer, text="", bg=CARD_2, fg=TEXT, font=(MONO, 10), padx=12, pady=8,
            highlightbackground=BORDER, highlightthickness=1, cursor="hand2",
        )
        self.url_label.pack(fill="x")
        self.url_label.bind("<Button-1>", lambda _e: self.copy_link())

        self.room_label = tk.Label(outer, text="", bg=BG, fg=MUTED, font=(FONT, 8), wraplength=350, cursor="hand2")
        self.room_label.pack(pady=(2, 0))
        self.room_label.bind("<Button-1>", lambda _e: self.copy_room_link())

        self.remote_label = tk.Label(outer, text="", bg=BG, fg=MUTED, font=(FONT, 8), wraplength=350)
        self.remote_label.pack(pady=(6, 0))

        # Actions
        actions = tk.Frame(outer, bg=BG)
        actions.pack(fill="x", pady=(10, 0))
        self._button(actions, "Copy link", self.copy_link, accent=True).pack(
            side="left", expand=True, fill="x"
        )
        tk.Frame(actions, bg=BG, width=8).pack(side="left")
        self._button(actions, "Copy PIN", self.copy_pin, accent=False).pack(
            side="left", expand=True, fill="x"
        )

        secondary = tk.Frame(outer, bg=BG)
        secondary.pack(fill="x", pady=(7, 0))
        self.qr_toggle = None
        if self._signal_link():
            self.qr_toggle = self._button(
                secondary, self._qr_toggle_text(), self.toggle_qr, accent=False
            )
            self.qr_toggle.pack(side="left", expand=True, fill="x")
            tk.Frame(secondary, bg=BG, width=8).pack(side="left")
        self._button(secondary, "New PIN", self.new_pin, accent=False).pack(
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
        self.update_label = tk.Label(
            footer, text="Check for updates", bg=BG, fg=MUTED,
            font=(FONT, 8, "underline"), cursor="hand2",
        )
        self.update_label.pack(side="right")
        self.update_label.bind("<Button-1>", lambda _e: self._on_update_click())

        tk.Label(
            outer,
            text=(
                "Scan the QR with your phone camera.\n"
                "Vercel QR works anywhere; Local QR needs the same Wi-Fi."
                if self._signal_link()
                else "Phone and PC must be on the same Wi-Fi.\nAccept the certificate warning, then enter the PIN."
            ),
            bg=BG, fg=MUTED, font=(FONT, 8), justify="center",
        ).pack(side="bottom", pady=(8, 0))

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

    # -------------------------------------------------------------- data
    def _signal_link(self):
        """Vercel PWA room link, even for older build_pairing() dicts."""
        link = self.info.get("signal_link")
        if link:
            return str(link)
        base = self.info.get("signal_url")
        room = self.info.get("webrtc_room")
        if base and room:
            return str(base).rstrip("/") + "/#room=" + str(room)
        return ""

    def _qr_toggle_text(self):
        return "Local QR" if self._qr_source == "signal" else "Vercel QR"

    def toggle_qr(self):
        if not self._signal_link():
            return
        self._qr_source = "local" if self._qr_source == "signal" else "signal"
        if self.qr_toggle is not None:
            self.qr_toggle.configure(text=self._qr_toggle_text())
        self._refresh_pairing()
        self.status_label.configure(
            text="Local Wi-Fi QR" if self._qr_source == "local" else "Vercel PWA QR",
            fg=ACCENT,
        )
        self.after(1800, self._reset_status)

    def _refresh_pairing(self):
        self.pin_label.configure(text="  ".join(self.pin))
        if self.info.get("local_ok", True):
            self.url_label.configure(text=self.info["url"], fg=TEXT)
        else:
            self.url_label.configure(
                text="No Wi-Fi address - connect this PC to the same network as your phone",
                fg=RED,
            )

        signal_link = self._signal_link()
        if signal_link:
            self.room_label.configure(
                text="Open on phone: " + signal_link,
                fg=ACCENT,
            )
            self.room_label.bind("<Button-1>", lambda _e: self.copy_room_link())
        elif self.info.get("webrtc_room"):
            self.room_label.configure(
                text="WebRTC room: " + self.info["webrtc_room"] + "  (local Wi-Fi, accept the cert once)",
                fg=MUTED,
            )
        else:
            self.room_label.configure(text="")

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
            qr_path = self.info["qr_path"]
            if self._qr_source == "signal" and self.info.get("qr_signal_path"):
                qr_path = self.info["qr_signal_path"]
            img = Image.open(qr_path).convert("RGB")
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
                    current = server.build_pairing(pin)
                except Exception:
                    current = None

                def apply():
                    self._pairing_busy = False
                    if self._closed or current is None or pin != self.pin:
                        return
                    changed = (
                        current["ip"] != self.info.get("ip")
                        or current["remote_url"] != self.info.get("remote_url")
                        or current.get("remote_status") != self.info.get("remote_status")
                        or current["local_ok"] != self.info.get("local_ok")
                        or current.get("signal_link") != self.info.get("signal_link")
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
        signal_link = self._signal_link()
        if self._qr_source == "signal" and signal_link:
            self._copy(signal_link, "Link copied")
        else:
            self._copy(self.info["pair_url"], "Link copied")

    def copy_pin(self):
        self._copy(self.pin, "PIN copied")

    def copy_room_link(self):
        self._copy(self._signal_link(), "Signal link copied")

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
        self.pin = server.rotate_pairing_pin()
        self.info = server.build_pairing(self.pin)
        self._refresh_pairing()
        self.status_label.configure(text="New PIN ready", fg=ACCENT)
        self.after(1800, self._reset_status)

    def quit_app(self):
        if self._closed:
            return
        self._closed = True
        try:
            server.unregister_pairing_pin()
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
        if self._closed or self._updating:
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

    # PIN registration may have picked a new PIN after a 409 collision.
    pin = server.PAIRING_PIN
    info = server.build_pairing(pin)
    app = ZynkApp(pin, info)
    try:
        app.mainloop()
    finally:
        server.stop_background()
