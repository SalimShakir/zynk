"""End-to-end input test for Linux (Wayland or X11).

Connects to server.py exactly like the phone does (WebSocket /ws, PIN auth)
and sends gamepad, mouse and keyboard messages, then checks they really
arrive:

* gamepad  - reads the virtual X-Box 360 pad's evdev node directly
* mouse    - cursor position via `hyprctl cursorpos` (Hyprland)
* keys/clicks/scroll - a throwaway `foot` terminal window logs every key,
  click and wheel event the compositor delivers to it

Run:  python test_input_linux.py      (moves your cursor and opens a small
window for a few seconds; don't touch mouse/keyboard while it runs)
"""
import asyncio
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time

PROBE_APP_ID = "zynk-probe"


# ----------------------------------------------------------- probe window side
def run_probe(log_path):
    """Runs inside the foot window: log raw terminal input until 'QQ' or 25 s."""
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    # SGR mouse reporting: clicks + wheel arrive as ESC [ < b ; x ; y M/m
    sys.stdout.write("\x1b[?1000h\x1b[?1006h zynk probe - keep focus here\r\n")
    sys.stdout.flush()
    data = b""
    with open(log_path, "wb", buffering=0) as log:
        log.write(b"READY\n")
        end = time.time() + 25
        try:
            while time.time() < end and b"QQ" not in data:
                r, _, _ = select.select([fd], [], [], 0.2)
                if r:
                    chunk = os.read(fd, 1024)
                    data += chunk
                    log.write(chunk)
        finally:
            sys.stdout.write("\x1b[?1000l\x1b[?1006l")
            termios.tcsetattr(fd, termios.TCSADRAIN, old)


# ------------------------------------------------------------------ test side
def hypr(*args):
    return subprocess.check_output(["hyprctl", *args], text=True)


class FocusLost(Exception):
    pass


FOCUS = {"class": PROBE_APP_ID}  # the only window keys may go to


def probe_focused():
    try:
        win = json.loads(hypr("-j", "activewindow"))
    except Exception:
        return False
    return all(win.get(k) == v for k, v in FOCUS.items())


async def xwayland_textarea(send):
    """Type through the phone's messages into an X11 (XWayland) app - Chromium
    forced onto X11 - and return {label: text that arrived}. Native Wayland
    apps (foot) cope with wtype's per-call keymap; many X11 apps did not."""
    import aiohttp

    if not shutil.which("chromium"):
        print("  [SKIP] chromium not installed - XWayland check skipped")
        return None
    prof = tempfile.mkdtemp(prefix="zynk-x11-")
    page = "data:text/html,<title>zynk-x11</title><textarea id=t autofocus></textarea>"
    proc = subprocess.Popen(["chromium", "--ozone-platform=x11", f"--user-data-dir={prof}", "--no-first-run",
                             "--remote-debugging-port=9335", f"--app={page}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    FOCUS.clear()
    FOCUS["pid"] = proc.pid
    out = {}
    try:
        async with aiohttp.ClientSession() as h:
            tab = None
            for _ in range(75):
                try:
                    tabs = await (await h.get("http://127.0.0.1:9335/json")).json()
                    tab = next(t for t in tabs if t["type"] == "page" and "zynk-x11" in t.get("title", "") + t.get("url", ""))
                    if probe_focused():
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.2)
            cdp = await h.ws_connect(tab["webSocketDebuggerUrl"], max_msg_size=0)
            n = 0

            async def value(reset=False):
                nonlocal n
                n += 1
                expr = "(() => { const t = document.getElementById('t'); t.focus(); const v = t.value;" + \
                       (" t.value = '';" if reset else "") + " return v; })()"
                await cdp.send_json({"id": n, "method": "Runtime.evaluate", "params": {"expression": expr, "returnByValue": True}})
                while True:
                    m = await cdp.receive_json(timeout=10)
                    if m.get("id") == n:
                        return m["result"]["result"].get("value")

            await asyncio.sleep(0.5)
            await value(reset=True)
            cases = {
                "lone space": [dict(t="txt", s="x"), dict(t="txt", s=" "), dict(t="txt", s="y")],
                "a b (one message)": [dict(t="txt", s="a b")],
                "a b (per keystroke)": [dict(t="txt", s="a"), dict(t="txt", s=" "), dict(t="txt", s="b")],
                "space as key": [dict(t="key", vk=0x20, d=True), dict(t="key", vk=0x20, d=False)],
            }
            for label, msgs in cases.items():
                for msg in msgs:
                    await send(**msg)
                await asyncio.sleep(0.4)
                out[label] = await value(reset=True)
    finally:
        FOCUS.clear()
        FOCUS["class"] = PROBE_APP_ID
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(prof, ignore_errors=True)
    return out


def cursor():
    x, y = hypr("cursorpos").strip().split(",")
    return int(x), int(y)


def layout_norm(x, y):
    """Hyprland layout coordinates -> 0..1 range of the absolute pointer."""
    mons = json.loads(hypr("-j", "monitors"))
    boxes = [(m["x"], m["y"], m["x"] + m["width"] / m["scale"], m["y"] + m["height"] / m["scale"]) for m in mons]
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    return (x - x0) / (x1 - x0), (y - y0) / (y1 - y0)


def find_event_node(name):
    """/dev/input/eventN of the first input device called `name`, or None."""
    with open("/proc/bus/input/devices") as f:
        blocks = f.read().split("\n\n")
    for block in reversed(blocks):  # newest last
        if f'Name="{name}"' in block:
            for line in block.splitlines():
                if line.startswith("H: Handlers="):
                    for h in line.split("=", 1)[1].split():
                        if h.startswith("event"):
                            return "/dev/input/" + h
    return None


class EventRecorder(threading.Thread):
    """Collects (type, code, value) events from an evdev node."""

    def __init__(self, path):
        super().__init__(daemon=True)
        import evdev
        self.dev = evdev.InputDevice(path)
        self.events = []
        self.stop = False

    def run(self):
        while not self.stop:
            r, _, _ = select.select([self.dev.fd], [], [], 0.1)
            if r:
                for ev in self.dev.read():
                    self.events.append((ev.type, ev.code, ev.value))


async def main():
    import aiohttp
    from aiohttp import web
    from evdev import ecodes as e

    import server

    if os.environ.get("XDG_SESSION_TYPE") != "wayland" or not shutil.which("hyprctl"):
        print("This test checks delivery through Hyprland; run it inside a Hyprland session.")
        return 2

    results = {}

    def check(name, ok, detail=""):
        results[name] = ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}")

    # Server: the real aiohttp app, plain HTTP on a free local port.
    pin = "424242"
    server.set_pairing_pin(pin)
    server.issue_device_token = lambda: "test-token"  # don't add a trusted phone
    runner = web.AppRunner(server.make_app())
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    # Probe window (spawned before connecting so it has focus).
    log_path = tempfile.mktemp(prefix="zynk-probe-", suffix=".log")
    probe = subprocess.Popen(["foot", "--app-id", PROBE_APP_ID, sys.executable, os.path.abspath(__file__),
                              "--probe", log_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def probe_log():
        try:
            with open(log_path, "rb") as f:
                return f.read()
        except OSError:
            return b""

    win = None
    for _ in range(50):
        await asyncio.sleep(0.1)
        clients = [c for c in json.loads(hypr("-j", "clients")) if c.get("class") == PROBE_APP_ID]
        if clients and probe_log().startswith(b"READY"):
            win = clients[0]
            break
    if win is None:
        print("Probe window did not appear")
        probe.kill()
        return 2
    for _ in range(10):  # a new window takes focus on its own
        if probe_focused():
            break
        await asyncio.sleep(0.1)
    wx, wy = win["at"]
    ww, wh = win["size"]
    center = (wx + ww // 2, wy + wh // 2)

    async with aiohttp.ClientSession() as http:
        ws = await http.ws_connect(f"http://127.0.0.1:{port}/ws")
        await ws.send_str(json.dumps({"t": "auth", "pin": pin}))
        auth = json.loads((await ws.receive(timeout=5)).data)
        hello = json.loads((await ws.receive(timeout=5)).data)
        check("auth", auth.get("ok") is True and hello.get("t") == "hello", f"{auth} {hello}")

        async def send(**msg):
            # Never type/click into the user's own windows: keys, clicks and
            # scrolls only go out while the probe window has focus.
            if msg["t"] in ("key", "combo", "txt", "mb", "mouse_down", "mouse_up", "w") and not probe_focused():
                await asyncio.sleep(1.0)
                if not probe_focused():
                    raise FocusLost(f"probe window lost focus before {msg} - stopped, nothing sent")
            await ws.send_str(json.dumps(msg))
            await asyncio.sleep(0.05)

        await asyncio.sleep(0.8)  # let Hyprland pick up freshly created devices

        # --- gamepad -------------------------------------------------------
        print("Gamepad:")
        pad_node = find_event_node("Microsoft X-Box 360 pad")
        check("virtual pad exists", pad_node is not None, str(pad_node))
        rec = None
        if pad_node:
            try:
                rec = EventRecorder(pad_node)
                rec.start()
            except PermissionError:
                print(f"  [SKIP] cannot read {pad_node} (no permission) - only existence checked")
        await send(t="s", x=1.0, y=0.0)
        await send(t="b", b="A", d=True)
        await send(t="b", b="A", d=False)
        await send(t="b", b="RT", d=True)
        await send(t="b", b="RT", d=False)
        await send(t="s", x=0.0, y=0.0)
        await asyncio.sleep(0.3)
        if rec:
            rec.stop = True
            ev = rec.events
            check("left stick X", any(t == e.EV_ABS and c == e.ABS_X and v > 30000 for t, c, v in ev))
            check("button A", (e.EV_KEY, e.BTN_SOUTH, 1) in ev and (e.EV_KEY, e.BTN_SOUTH, 0) in ev)
            check("right trigger", any(t == e.EV_ABS and c == e.ABS_RZ and v == 255 for t, c, v in ev))

        # --- mouse ---------------------------------------------------------
        print("Mouse:")
        nx, ny = layout_norm(*center)
        await send(t="pen", x=nx, y=ny, d=False, ink=False)  # absolute (pen/canvas)
        await asyncio.sleep(0.2)
        cx, cy = cursor()
        check("absolute move", abs(cx - center[0]) <= 3 and abs(cy - center[1]) <= 3,
              f"cursor {cx},{cy} target {center}")
        await send(t="m", dx=20, dy=10)  # relative (touchpad)
        await asyncio.sleep(0.2)
        mx, my = cursor()
        check("relative move", mx > cx and my > cy, f"{cx},{cy} -> {mx},{my}")
        await send(t="pen", x=nx, y=ny, d=False, ink=False)
        await asyncio.sleep(0.2)
        await send(t="mb", b="left", d=True)
        await send(t="mb", b="left", d=False)
        await send(t="mouse_down", b="right")
        await send(t="mouse_up", b="right")
        await send(t="w", dy=1)
        await send(t="w", dy=-1)

        # --- keyboard ------------------------------------------------------
        print("Keyboard:")
        for ch in "ZYNK":
            await send(t="key", vk=ord(ch), d=True)
            await send(t="key", vk=ord(ch), d=False)
        await send(t="combo", vks=[0x10, 0x31])  # Shift+1 -> '!'
        await send(t="key", vk=0x0D, d=True)     # Enter
        await send(t="key", vk=0x0D, d=False)
        await send(t="txt", s="hello wayland")
        # Special keys exactly as the phone sends them: the phone keyboard's
        # space is text {"t":"txt","s":" "}; Desk/quick keys are combos.
        await send(t="txt", s="S[")
        await send(t="txt", s=" ")
        await send(t="txt", s="]")
        await send(t="txt", s="P[a b]")          # "a b" in one message
        for ch in "W[a b]":                      # "a b" one keystroke at a time
            await send(t="txt", s=ch)
        await send(t="txt", s="K[")
        await send(t="key", vk=0x20, d=True)     # Space as a key (Desk/macros)
        await send(t="key", vk=0x20, d=False)
        await send(t="txt", s="]")
        for tag, vks in (("N", [0x0D]), ("B", [0x08]), ("T", [0x09]), ("E", [0x1B]),
                         ("A", [0x25, 0x26, 0x27, 0x28])):
            await send(t="txt", s=tag + "[")
            for vk in vks:
                await send(t="combo", vks=[vk])
            await send(t="txt", s="]")
        await asyncio.sleep(0.3)
        await send(t="txt", s="QQ")              # tells the probe to exit
        await asyncio.sleep(0.5)
        try:
            probe.wait(timeout=5)
        except subprocess.TimeoutExpired:
            probe.kill()
        print("XWayland (X11 app):")
        x11 = await xwayland_textarea(send)
        await ws.close()

    await runner.cleanup()

    got = probe_log()
    os.unlink(log_path)
    print("Probe window received:", got[6:])
    check("vk keys (uinput)", b"zynk" in got, "(letters)")
    check("combo Shift+1", b"!" in got)
    check("Enter", b"\r" in got)
    check("typed text", b"hello wayland" in got)
    check("space as text", b"S[ ]" in got)
    check("space as key", b"K[ ]" in got)
    check("'a b' one message", b"P[a b]" in got)
    check("'a b' per keystroke", b"W[a b]" in got)
    if x11 is not None:
        print("XWayland text field received:", x11)
        # Only the spaces are asserted: letters through wtype are still
        # unreliable in X11 apps (separate issue).
        check("XWayland lone space", x11.get("lone space", "").count(" ") == 1, repr(x11.get("lone space")))
        check("XWayland 'a b' one message space", " " in x11.get("a b (one message)", ""), repr(x11.get("a b (one message)")))
        check("XWayland 'a b' per keystroke space", " " in x11.get("a b (per keystroke)", ""), repr(x11.get("a b (per keystroke)")))
        check("XWayland space as key", x11.get("space as key") == " ", repr(x11.get("space as key")))
    check("Enter (combo)", b"N[\r]" in got)
    check("Backspace (combo)", b"B[\x7f]" in got)
    check("Tab (combo)", b"T[\t]" in got)
    check("Esc (combo)", b"E[\x1b]" in got)
    check("arrows (combo)", b"A[\x1b[D\x1b[A\x1b[C\x1b[B]" in got)
    check("left click", b"\x1b[<0;" in got)
    check("right click", b"\x1b[<2;" in got)
    check("scroll up/down", b"\x1b[<64;" in got and b"\x1b[<65;" in got)

    failed = [k for k, ok in results.items() if not ok]
    print("\nALL PASSED" if not failed else f"\nFAILED: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--probe":
        run_probe(sys.argv[2])
    else:
        try:
            code = asyncio.run(main())
        except FocusLost as exc:
            print(f"ABORTED: {exc}")
            code = 3
        sys.stdout.flush()
        os._exit(code)  # vgamepad's rumble thread can't be joined at shutdown
