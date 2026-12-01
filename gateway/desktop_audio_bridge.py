"""Desktop Virtual / Physical Audio Device Bridge for CallStick Gateway.

Allows Windows / macOS PCs to route desktop WeChat Voice, Tencent Meeting,
Zoom, Discord, or any VoIP app directly into the CallStick AI Gateway
WITHOUT needing an ESP32-S3 hardware board (using VB-Cable on Windows or
BlackHole on macOS), OR bridging directly with any local audio interface.

Protocol matches ESP32-S3 (/ws/device):
  - 0x01 + 20ms 16kHz PCM16 LE mono (captured from meeting/WeChat speaker -> AI)
  - 0x02 + 20ms 16kHz PCM16 LE mono (AI voice -> injected into meeting/WeChat mic)
  - JSON {"type":"flush"} clears playback queue immediately on barge-in.

Usage:
  pip install sounddevice numpy websockets
  python desktop_audio_bridge.py --list
  python desktop_audio_bridge.py --in "CABLE Output" --out "CABLE-B Input" --url ws://127.0.0.1:8765/ws/device
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import sys
import threading
from typing import Deque, Optional
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

try:
    import numpy as np
    import sounddevice as sd
    import websockets
except ImportError as exc:
    print(
        f"Missing optional desktop audio dependency: {exc}\n"
        "Install with: pip install sounddevice numpy websockets",
        file=sys.stderr,
    )
    sys.exit(1)

WS_FRAME_UPLINK_CALLER = 0x01
WS_FRAME_DOWNLINK_AI = 0x02
SAMPLE_RATE = 16000
BLOCK_SAMPLES = 320  # 20 ms at 16 kHz
BLOCK_BYTES = BLOCK_SAMPLES * 2


def enqueue_audio(queue: asyncio.Queue[bytes], pcm: bytes) -> None:
    """Runs on the event loop, where QueueFull must be handled."""
    if queue.full():
        queue.get_nowait()
    queue.put_nowait(pcm)


async def run_tasks(*coroutines) -> None:
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            await task
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def list_devices() -> None:
    print(sd.query_devices())


def resolve_device(spec: Optional[str], kind: str) -> Optional[int]:
    if not spec:
        return None
    if spec.isdigit():
        return int(spec)
    needle = spec.lower()
    for idx, dev in enumerate(sd.query_devices()):
        ch_key = "max_input_channels" if kind == "in" else "max_output_channels"
        if dev[ch_key] > 0 and needle in dev["name"].lower():
            return idx
    raise ValueError(f"No audio {kind} device matching '{spec}'. Run --list to see device names.")


async def run_bridge(
    url: str,
    token: str,
    endpoint_id: str,
    in_dev: Optional[int],
    out_dev: Optional[int],
) -> None:
    parts = urlsplit(url)
    params = dict(parse_qsl(parts.query))
    if endpoint_id:
        params["id"] = endpoint_id
    if token:
        params["token"] = token
    url = urlunsplit(parts._replace(query=urlencode(params)))

    loop = asyncio.get_running_loop()
    tx_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)
    play_queue: Deque[bytes] = collections.deque(maxlen=250)  # up to 5s buffer
    play_lock = threading.Lock()
    stats = {"rms": 0}

    def on_input(indata: np.ndarray, frames: int, time_info: object, status: sd.CallbackFlags) -> None:
        del frames, time_info, status
        mono = indata[:, 0] if indata.ndim > 1 else indata
        pcm = mono.astype(np.int16, copy=False).tobytes()
        stats["rms"] = int(np.sqrt(np.mean(mono.astype(np.float32) ** 2)))
        try:
            loop.call_soon_threadsafe(enqueue_audio, tx_queue, pcm)
        except Exception:
            pass

    def on_output(outdata: np.ndarray, frames: int, time_info: object, status: sd.CallbackFlags) -> None:
        del time_info, status
        need = frames * 2
        chunk = bytearray()
        with play_lock:
            while len(chunk) < need and play_queue:
                head = play_queue.popleft()
                take = min(need - len(chunk), len(head))
                chunk.extend(head[:take])
                if take < len(head):
                    play_queue.appendleft(head[take:])
        if len(chunk) < need:
            chunk.extend(b"\x00" * (need - len(chunk)))
        samples = np.frombuffer(chunk, dtype=np.int16)
        outdata[:, 0] = samples

    in_stream = sd.InputStream(
        device=in_dev,
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="int16",
        blocksize=BLOCK_SAMPLES,
        callback=on_input,
    )
    out_stream = sd.OutputStream(
        device=out_dev,
        samplerate=SAMPLE_RATE,
        channels=1,
        dtype="int16",
        blocksize=BLOCK_SAMPLES,
        callback=on_output,
    )

    print(f"Opening audio streams (in={in_dev}, out={out_dev}) at 16kHz mono...")
    with in_stream, out_stream:
        while True:
            try:
                print("Connecting to gateway...")
                while not tx_queue.empty():
                    tx_queue.get_nowait()
                with play_lock:
                    play_queue.clear()
                async with websockets.connect(url, max_size=2 * 1024 * 1024) as ws:
                    print("Desktop audio bridge connected to CallStick Gateway!")

                    async def sender() -> None:
                        while True:
                            pcm = await tx_queue.get()
                            await ws.send(bytes([WS_FRAME_UPLINK_CALLER]) + pcm)

                    async def heartbeat() -> None:
                        while True:
                            await asyncio.sleep(2)
                            await ws.send(
                                json.dumps(
                                    {
                                        "type": "status",
                                        "board": "desktop-virtual-audio",
                                        "usb_mounted": True,
                                        "spk_active": True,
                                        "mic_active": True,
                                        "spk_rms": stats["rms"],
                                        "rssi": 0,
                                    }
                                )
                            )

                    async def receiver() -> None:
                        async for msg in ws:
                            if isinstance(msg, bytes):
                                if len(msg) > 1 and msg[0] == WS_FRAME_DOWNLINK_AI:
                                    with play_lock:
                                        play_queue.append(msg[1:])
                            else:
                                data = json.loads(msg)
                                if isinstance(data, dict) and data.get("type") == "flush":
                                    with play_lock:
                                        play_queue.clear()

                    try:
                        await run_tasks(sender(), heartbeat(), receiver())
                    finally:
                        with play_lock:
                            play_queue.clear()

            except Exception as exc:
                print(f"Bridge disconnected ({type(exc).__name__}), reconnecting in 2s...")
                await asyncio.sleep(2)


def main() -> None:
    p = argparse.ArgumentParser(description="Desktop Virtual/Physical Audio Bridge for CallStick Gateway")
    p.add_argument("--list", action="store_true", help="List all local audio input/output devices")
    p.add_argument("--in", dest="in_dev", default=None, help="Input device index or substring (receives caller voice)")
    p.add_argument("--out", dest="out_dev", default=None, help="Output device index or substring (feeds AI voice to app mic)")
    p.add_argument("--url", default="ws://127.0.0.1:8765/ws/device", help="Gateway WebSocket URL")
    p.add_argument("--token", default="", help="Optional GATEWAY_TOKEN")
    p.add_argument("--id", dest="endpoint_id", default="mac-wechat", help="Endpoint ID shown in Web Console")
    args = p.parse_args()

    if args.list:
        list_devices()
        return

    in_idx = resolve_device(args.in_dev, "in")
    out_idx = resolve_device(args.out_dev, "out")
    asyncio.run(run_bridge(args.url, args.token, args.endpoint_id, in_idx, out_idx))


if __name__ == "__main__":
    main()
