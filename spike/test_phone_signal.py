"""Python-side test for the Phase 2 phone test server.

This talks to `phone_test_server.py` exactly like the browser page does:
create an offer, POST it to `/offer`, apply the answer, then exercise the three
DataChannels. It is useful for CI and for checking the server without a phone.

Usage:
    python spike/test_phone_signal.py
    python spike/test_phone_signal.py --url https://127.0.0.1:8443 --token testtoken123
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time

import aiohttp
from aiortc import (
    RTCConfiguration,
    RTCPeerConnection,
    RTCSessionDescription,
)


async def wait_until(predicate, timeout: float, label: str) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError(label)
        await asyncio.sleep(0.02)


async def gather_ice(pc: RTCPeerConnection, timeout: float = 10.0) -> None:
    if pc.iceGatheringState == "complete":
        return
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def check(*_args) -> None:
        if pc.iceGatheringState == "complete" and not done.done():
            done.set_result(None)

    pc.on("icegatheringstatechange", check)
    check()
    try:
        await asyncio.wait_for(done, timeout)
    except asyncio.TimeoutError:
        print("[!] ICE gathering timed out; continuing")
    finally:
        try:
            pc.remove_listener("icegatheringstatechange", check)
        except Exception:
            pass


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="https://127.0.0.1:8443")
    parser.add_argument("--token", default="testtoken123")
    parser.add_argument("--hz", type=float, default=120.0)
    parser.add_argument("--seconds", type=float, default=2.0)
    args = parser.parse_args()

    pc = None
    try:
        pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        remote: dict[str, object] = {}
        pongs: asyncio.Queue = asyncio.Queue()

        @pc.on("datachannel")
        def on_datachannel(channel) -> None:
            remote[channel.label] = channel

        def on_control_message(message) -> None:
            if isinstance(message, bytes):
                message = message.decode("utf-8", "replace")
            try:
                data = json.loads(message)
            except Exception:
                return
            if data.get("t") == "pong":
                pongs.put_nowait(data)
            elif data.get("t") in ("hello", "hello-ack"):
                print(f"[i] server said {data}")

        move = pc.createDataChannel("zynk-move", ordered=False, maxRetransmits=0)
        control = pc.createDataChannel("zynk-control", ordered=True)
        state = pc.createDataChannel("zynk-state", ordered=False)
        control.on("message", on_control_message)

        await pc.setLocalDescription(await pc.createOffer())
        await gather_ice(pc)
        offer = pc.localDescription
        print(f"offer gathered, {len(offer.sdp)} bytes")

        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{args.url}/offer?t={args.token}",
                json={"type": "offer", "sdp": offer.sdp, "client": "python-test"},
                ssl=False,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                text = await response.text()
                if response.status != 200:
                    raise RuntimeError(f"signaling HTTP {response.status}: {text[:300]}")
                answer = json.loads(text)
        print(f"answer received, {len(answer['sdp'])} bytes")

        await pc.setRemoteDescription(
            RTCSessionDescription(sdp=answer["sdp"], type=answer["type"])
        )
        await wait_until(
            lambda: all(
                channel.readyState == "open"
                for channel in (move, control, state)
            ),
            15.0,
            "data channels did not open",
        )
        print("all three data channels open")

        # Control RTT.
        rtts: list[float] = []
        for sequence in range(20):
            started = time.perf_counter()
            control.send(json.dumps({"t": "ping", "ts": time.perf_counter(), "seq": sequence}))
            await asyncio.wait_for(pongs.get(), 3.0)
            rtts.append((time.perf_counter() - started) * 1000)
        print(
            f"control RTT median {statistics.median(rtts):.2f} ms, "
            f"p95 {sorted(rtts)[int(len(rtts) * 0.95)]:.2f} ms"
        )

        # Paced movement, matching the phone page.
        total = max(1, round(args.hz * args.seconds))
        epoch = int(time.time() * 1000)
        started = time.perf_counter()
        for sequence in range(total):
            move.send(
                json.dumps(
                    {
                        "t": "move",
                        "seq": sequence,
                        "epoch": epoch,
                        "ts": time.perf_counter(),
                        "x": 0.5,
                        "y": 0.5,
                    }
                )
            )
            target = started + sequence * (1.0 / args.hz)
            delay = target - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
        await asyncio.sleep(0.7)

        # Buttons and a reliable state snapshot.
        control.send(json.dumps({"t": "b", "b": "A", "d": True}))
        control.send(json.dumps({"t": "b", "b": "A", "d": False}))
        state.send(json.dumps({"t": "state", "buttons": 0, "lx": 0.0, "ly": 0.0, "epoch": epoch}))
        control.send(json.dumps({"t": "test-end", "sent": total, "hz": args.hz, "seconds": args.seconds}))
        await asyncio.sleep(0.5)

        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{args.url}/stats?t={args.token}",
                ssl=False,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                stats = await response.json()

        client = next(
            (item for item in stats.get("clients", []) if item.get("client") == "python-test"),
            None,
        )
        if client is None:
            raise AssertionError("server did not report the client session")
        print(json.dumps(client, indent=2))

        assert client["move_received"] >= int(total * 0.95), client
        assert client["buttons"] == 2, client
        assert client["states"] >= 1, client
        assert client["pongs_sent"] >= 20, client
        assert set(client["channels"]) == {
            "zynk-move",
            "zynk-control",
            "zynk-state",
        }, client

        print("RESULT: PASS")
        return 0
    except Exception:
        print("RESULT: FAIL")
        import traceback

        traceback.print_exc()
        return 1
    finally:
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
