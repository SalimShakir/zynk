"""Browser-side test for the Phase 2 phone page.

Launches headless Chrome against the local HTTPS spike server, runs the real
`phone_test.html` page, connects over WebRTC, and executes the 120 Hz test.
This validates the page JavaScript and the browser-to-aiortc path without a
physical phone.

Usage:
    python spike/test_phone_page.py
    python spike/test_phone_page.py --url https://127.0.0.1:8443 --token testtoken123
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

import aiohttp

CHROME_CANDIDATES = [
    os.path.join(os.environ.get("ProgramFiles", ""), "Google", "Chrome", "Application", "chrome.exe"),
    os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
    os.path.join(os.environ.get("ProgramFiles", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
    os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Microsoft", "Edge", "Application", "msedge.exe"),
]


def find_browser() -> str:
    for path in CHROME_CANDIDATES:
        if path and os.path.exists(path):
            return path
    raise RuntimeError("Chrome or Edge not found")


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_http(url: str, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5) as response:
                if response.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


class CDP:
    def __init__(self, ws) -> None:
        self.ws = ws
        self.next_id = 0

    async def cmd(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        message_id = self.next_id
        await self.ws.send_json({"id": message_id, "method": method, "params": params or {}})
        while True:
            message = await self.ws.receive_json()
            if message.get("id") == message_id:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error']}")
                return message.get("result", {})

    async def eval(self, expression: str):
        result = await self.cmd(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
        )
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            text = details.get("exception", {}).get("description") or details.get("text")
            raise RuntimeError(text or "JavaScript exception")
        return result.get("result", {}).get("value")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://127.0.0.1:8443")
    parser.add_argument("--token", default="testtoken123")
    parser.add_argument("--hz", type=float, default=120.0)
    parser.add_argument("--seconds", type=float, default=2.0)
    args = parser.parse_args()

    browser_path = find_browser()
    debug_port = free_port()
    profile = tempfile.mkdtemp(prefix="zynk-spike-chrome-")
    browser = None
    ws_conn = None
    try:
        browser = subprocess.Popen(
            [
                browser_path,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--remote-allow-origins=*",
                "--ignore-certificate-errors",
                "--allow-insecure-localhost",
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
                "--window-size=420,900",
                f"--remote-debugging-port={debug_port}",
                f"--user-data-dir={profile}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        assert wait_http(f"http://127.0.0.1:{debug_port}/json/version"), "browser debug endpoint did not start"
        page_url = f"{args.url}/?t={urllib.parse.quote(args.token)}"
        async with aiohttp.ClientSession() as session:
            new_tab = f"http://127.0.0.1:{debug_port}/json/new?{urllib.parse.quote(page_url, safe='')}"
            async with session.put(new_tab) as response:
                tab = await response.json()
            ws_conn = await session.ws_connect(tab["webSocketDebuggerUrl"], max_msg_size=0)
            cdp = CDP(ws_conn)
            await cdp.cmd("Runtime.enable")
            await cdp.cmd("Log.enable")
            await cdp.cmd("Page.enable")

            ready = False
            for _ in range(150):
                try:
                    ready = await cdp.eval(
                        "document.readyState === 'complete' && !!window.__zynkTest"
                    )
                except Exception:
                    ready = False
                if ready:
                    break
                await asyncio.sleep(0.1)
            assert ready, "phone page did not initialise"

            print("page loaded; connecting over WebRTC…")
            await cdp.eval("window.__zynkTest.connect()")

            connected = False
            for _ in range(200):
                snapshot = json.loads(await cdp.eval("JSON.stringify(window.__zynkTest.snapshot())"))
                if snapshot.get("connection") == "connected" and snapshot.get("control") == "open":
                    connected = True
                    break
                await asyncio.sleep(0.1)
            assert connected, f"page did not connect: {snapshot}"

            print(f"connected in {snapshot.get('connectMs')} ms; running {args.hz} Hz test")
            result = json.loads(
                await cdp.eval(
                    f"(async () => JSON.stringify(await window.__zynkTest.runRateTest({args.hz}, {args.seconds})))()"
                )
            )
            print(json.dumps(result, indent=2))

            server = result.get("server")
            assert result.get("moveSent") == round(args.hz * args.seconds), result
            assert result.get("control") == "open", result
            assert result.get("connection") == "connected", result
            assert result.get("rttMs") is not None and result["rttMs"] < 500, result
            assert server is not None, "server stats missing"
            expected = round(args.hz * args.seconds)
            assert server.get("move_received", 0) >= int(expected * 0.95), server
            assert server.get("move_lost", 0) <= int(expected * 0.05), server
            print(
                f"server received {server.get('move_received')}/{expected}, "
                f"lost {server.get('move_lost')}, rate {server.get('move_rate_hz')} Hz"
            )

            # Button down/up path on the reliable control channel.
            await cdp.eval(
                "(() => { const el = document.getElementById('holdA'); "
                "el.dispatchEvent(new PointerEvent('pointerdown', {pointerId: 1, bubbles: true, isPrimary: true})); "
                "return true; })()"
            )
            await asyncio.sleep(0.2)
            await cdp.eval(
                "(() => { const el = document.getElementById('holdA'); "
                "el.dispatchEvent(new PointerEvent('pointerup', {pointerId: 1, bubbles: true, isPrimary: true})); "
                "return true; })()"
            )
            await asyncio.sleep(0.6)
            button_stats = json.loads(
                await cdp.eval(
                    "(async () => JSON.stringify(await window.__zynkTest.refreshServerStats()))()"
                )
            )
            print(f"button stats: {button_stats.get('buttons')} events, state {button_stats.get('button_state')}")
            assert button_stats.get("buttons", 0) >= 2, button_stats
            assert button_stats.get("button_state", {}).get("A") is False, button_stats

            print("RESULT: PASS")
            return 0
    except Exception:
        print("RESULT: FAIL")
        import traceback

        traceback.print_exc()
        return 1
    finally:
        if ws_conn is not None:
            try:
                await ws_conn.close()
            except Exception:
                pass
        if browser is not None:
            try:
                browser.terminate()
                browser.wait(timeout=5)
            except Exception:
                try:
                    browser.kill()
                except Exception:
                    pass
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
