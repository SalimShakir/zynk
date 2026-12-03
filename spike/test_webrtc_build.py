"""Standalone aiortc DataChannel + PyInstaller feasibility spike.

This does not import Zynk. It creates two RTCPeerConnections in one process,
exchanges SDP directly (no signaling server), opens the three channels the
proposed design needs, and exercises them:

  zynk-move     unreliable, unordered   (movement / gyro / mouse deltas)
  zynk-control  reliable, ordered       (buttons, keys, macros, rumble)
  zynk-state    reliable, unordered     (periodic full-state snapshots)

It prints the runtime, ICE candidates, channel configuration, round-trip
latency, unreliable packet loss, and a reliable payload round-trip. It exits
non-zero on failure so a packaged build can be smoke-tested in CI or by hand.

By default it uses no STUN server (pure LAN, no internet dependency), which is
the proposed production configuration. Set ZYNK_SPIKE_STUN=1 to test with
Google STUN and see the difference in ICE gathering time.

Run from a venv with:  python test_webrtc_build.py
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import statistics
import sys
import time
import traceback


def _module_version(name: str) -> str:
    try:
        return getattr(__import__(name), "__version__", "?")
    except Exception as exc:  # pragma: no cover - diagnostic only
        return f"unavailable ({exc})"


def print_runtime() -> None:
    print("=" * 68)
    print("Zynk WebRTC build spike")
    print("=" * 68)
    print(f"python        : {platform.python_version()} ({platform.architecture()[0]})")
    print(f"platform      : {platform.platform()}")
    print(f"executable    : {sys.executable}")
    print(f"frozen        : {getattr(sys, 'frozen', False)}")
    print(f"cwd           : {os.getcwd()}")
    print(f"aiortc        : {_module_version('aiortc')}")
    print(f"av            : {_module_version('av')}")
    print(f"pylibsrtp     : {_module_version('pylibsrtp')}")
    print(f"cryptography  : {_module_version('cryptography')}")
    print(f"google-crc32c : {_module_version('google_crc32c')}")
    print(f"stun enabled  : {os.environ.get('ZYNK_SPIKE_STUN') == '1'}")
    if getattr(sys, "frozen", False):
        try:
            exe_size = os.path.getsize(sys.executable) / (1024 * 1024)
            print(f"exe size      : {exe_size:.1f} MiB")
        except OSError:
            pass
    print("-" * 68)


async def wait_until(predicate, timeout: float, label: str) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError(label)
        await asyncio.sleep(0.02)


async def gather_ice(pc, timeout: float = 10.0) -> None:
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
    finally:
        try:
            pc.remove_listener("icegatheringstatechange", check)
        except Exception:
            pass


def print_candidates(pc, label: str) -> list[str]:
    sdp = pc.localDescription.sdp if pc.localDescription else ""
    lines = [line.strip() for line in sdp.splitlines() if line.startswith("a=candidate:")]
    print(f"{label} candidates ({len(lines)}):")
    for line in lines:
        parts = line.split()
        # a=candidate:<foundation> <component> <transport> <priority> <addr> <port> typ <type> ...
        addr = parts[4] if len(parts) > 4 else "?"
        port = parts[5] if len(parts) > 5 else "?"
        typ = parts[7] if len(parts) > 7 else "?"
        print(f"  - {typ:8s} {addr}:{port}")
    if not lines:
        print("  (none)")
    return lines


def _decode(message) -> str:
    if isinstance(message, bytes):
        return message.decode("utf-8", "replace")
    return message


async def main() -> int:
    print_runtime()

    offerer = None
    answerer = None
    try:
        from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection

        if os.environ.get("ZYNK_SPIKE_STUN") == "1":
            config = RTCConfiguration(
                iceServers=[RTCIceServer("stun:stun.l.google.com:19302")]
            )
        else:
            # aiortc otherwise defaults to Google STUN, adding seconds to
            # gathering and an internet dependency for a pure-LAN feature.
            config = RTCConfiguration(iceServers=[])

        offerer = RTCPeerConnection(configuration=config)
        answerer = RTCPeerConnection(configuration=config)

        # Messages arriving at the Python (answerer) side, and messages
        # arriving back at the client (offerer) side.
        server_rx: dict[str, asyncio.Queue] = {
            "zynk-move": asyncio.Queue(),
            "zynk-control": asyncio.Queue(),
            "zynk-state": asyncio.Queue(),
        }
        client_rx: dict[str, asyncio.Queue] = {
            "zynk-move": asyncio.Queue(),
            "zynk-control": asyncio.Queue(),
            "zynk-state": asyncio.Queue(),
        }
        remote_channels: dict[str, object] = {}

        @answerer.on("datachannel")
        def on_datachannel(channel) -> None:
            remote_channels[channel.label] = channel

            @channel.on("message")
            def on_message(message, ch=channel) -> None:
                text = _decode(message)
                try:
                    data = json.loads(text)
                except Exception:
                    data = {"type": "raw", "length": len(text)}
                q = server_rx.get(ch.label)
                if q is not None:
                    q.put_nowait(data)
                if ch.label == "zynk-control" and data.get("type") == "ping":
                    ch.send(json.dumps({"type": "pong", "seq": data.get("seq")}))

        move = offerer.createDataChannel("zynk-move", ordered=False, maxRetransmits=0)
        control = offerer.createDataChannel("zynk-control", ordered=True)
        state = offerer.createDataChannel("zynk-state", ordered=False)

        for channel in (move, control, state):
            @channel.on("message")
            def on_client_message(message, ch=channel) -> None:
                text = _decode(message)
                try:
                    data = json.loads(text)
                except Exception:
                    data = {"type": "raw", "length": len(text)}
                q = client_rx.get(ch.label)
                if q is not None:
                    q.put_nowait(data)

        t_offer = time.perf_counter()
        await offerer.setLocalDescription(await offerer.createOffer())
        await gather_ice(offerer)
        print(f"SDP offer gathered in {(time.perf_counter() - t_offer) * 1000:.0f} ms")

        await answerer.setRemoteDescription(offerer.localDescription)
        t_answer = time.perf_counter()
        await answerer.setLocalDescription(await answerer.createAnswer())
        await gather_ice(answerer)
        print(f"SDP answer gathered in {(time.perf_counter() - t_answer) * 1000:.0f} ms")

        await offerer.setRemoteDescription(answerer.localDescription)

        print_candidates(offerer, "offerer")
        print_candidates(answerer, "answerer")

        print("-" * 68)
        print("channel configuration:")
        for ch in (move, control, state):
            print(
                f"  {ch.label:14s} ordered={ch.ordered!s:5s} "
                f"maxRetransmits={ch.maxRetransmits!s:4s} "
                f"maxPacketLifeTime={ch.maxPacketLifeTime}"
            )

        t_connect = time.perf_counter()
        await wait_until(
            lambda: all(
                ch.readyState == "open"
                for ch in (
                    move,
                    control,
                    state,
                    remote_channels.get("zynk-move"),
                    remote_channels.get("zynk-control"),
                    remote_channels.get("zynk-state"),
                )
            ),
            15.0,
            "data channels did not open",
        )
        connect_ms = (time.perf_counter() - t_connect) * 1000
        print(f"\nall three DataChannels open in {connect_ms:.0f} ms")

        # The unreliable channel must really be unreliable/unordered.
        assert move.ordered is False, "zynk-move must be unordered"
        assert move.maxRetransmits == 0, "zynk-move must not retransmit"
        remote_move = remote_channels["zynk-move"]
        assert remote_move.ordered is False, "remote zynk-move must be unordered"
        assert remote_move.maxRetransmits == 0, "remote zynk-move must not retransmit"

        # Round-trip pings over the reliable control channel.
        rtts: list[float] = []
        for seq in range(40):
            t0 = time.perf_counter()
            control.send(json.dumps({"type": "ping", "seq": seq}))
            while True:
                msg = await asyncio.wait_for(client_rx["zynk-control"].get(), 3.0)
                if msg.get("type") == "pong" and msg.get("seq") == seq:
                    break
            rtts.append((time.perf_counter() - t0) * 1000)

        rtts_sorted = sorted(rtts)
        p95 = rtts_sorted[min(len(rtts_sorted) - 1, int(len(rtts_sorted) * 0.95))]
        print(
            f"control RTT    : min={min(rtts):.2f} ms  "
            f"median={statistics.median(rtts):.2f} ms  p95={p95:.2f} ms  "
            f"max={max(rtts):.2f} ms"
        )

        # Flood the unreliable channel. On loopback most packets arrive, but
        # the point is that the path works and loss is measurable.
        total = 3000
        sent: set[int] = set()
        for seq in range(total):
            move.send(json.dumps({"type": "move", "seq": seq}))
            sent.add(seq)
        await asyncio.sleep(1.5)

        received: set[int] = set()
        while not server_rx["zynk-move"].empty():
            msg = server_rx["zynk-move"].get_nowait()
            if msg.get("type") == "move":
                received.add(int(msg["seq"]))
        lost = len(sent - received)
        print(
            f"unreliable     : sent={total} received={len(received)} "
            f"lost={lost} ({(lost / total) * 100:.2f}%) "
            "(instant flood, no backpressure)"
        )

        # Realistic input rate: 120 Hz for two seconds. This is what a phone
        # actually produces, and it should not lose packets on a healthy link.
        await asyncio.sleep(0.2)
        while not server_rx["zynk-move"].empty():
            server_rx["zynk-move"].get_nowait()

        paced_total = 240
        paced_sent: set[int] = set()
        interval = 1.0 / 120.0
        t_paced = time.perf_counter()
        for seq in range(paced_total):
            move.send(json.dumps({"type": "paced", "seq": seq}))
            paced_sent.add(seq)
            sleep_for = interval - (time.perf_counter() - t_paced - seq * interval)
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)
        await asyncio.sleep(0.5)

        paced_received: set[int] = set()
        while not server_rx["zynk-move"].empty():
            msg = server_rx["zynk-move"].get_nowait()
            if msg.get("type") == "paced":
                paced_received.add(int(msg["seq"]))
        paced_lost = len(paced_sent - paced_received)
        print(
            f"unreliable     : 120 Hz for 2 s -> sent={paced_total} "
            f"received={len(paced_received)} lost={paced_lost} "
            f"({(paced_lost / paced_total) * 100:.2f}%)"
        )

        # Reliable unordered state snapshot.
        state.send(json.dumps({"type": "state", "buttons": 0, "lx": 0.0, "ly": 0.0}))
        snapshot = await asyncio.wait_for(server_rx["zynk-state"].get(), 3.0)
        assert snapshot.get("type") == "state", snapshot
        print("state channel  : snapshot delivered")

        # A larger reliable payload, closer to a macro/config message.
        payload = "z" * 16_384
        t0 = time.perf_counter()
        control.send(json.dumps({"type": "bulk", "data": payload}))
        while True:
            msg = await asyncio.wait_for(server_rx["zynk-control"].get(), 3.0)
            if msg.get("type") == "bulk":
                break
        bulk_ms = (time.perf_counter() - t0) * 1000
        assert len(msg.get("data", "")) == len(payload), "bulk payload was truncated"
        print(f"reliable bulk  : 16 KiB round-trip in {bulk_ms:.1f} ms")

        print("-" * 68)
        print("RESULT: PASS")
        return 0
    except Exception:
        print("-" * 68)
        print("RESULT: FAIL")
        traceback.print_exc()
        return 1
    finally:
        for pc in (offerer, answerer):
            if pc is not None:
                try:
                    await pc.close()
                except Exception:
                    pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
