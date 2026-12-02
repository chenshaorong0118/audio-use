"""Bridge desktop audio devices to the CallStick Gateway over /ws/device.

The wire format is mono PCM16 LE at 16 kHz: 0x01 for uplink, 0x02 for
downlink, with 320 samples per 20 ms frame. A JSON flush cuts playback.

Usage:
  pip install sounddevice numpy websockets
  python desktop_audio_bridge.py --list
  python desktop_audio_bridge.py --in "CABLE Output" --out "CABLE-B Input" --url ws://127.0.0.1:8765/ws/device
"""

import argparse
import asyncio
from collections import deque
from dataclasses import dataclass
import json
import math
import sys
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import numpy as np

try:
    import websockets
except ImportError:
    websockets = None

sd = None

if __package__:
    from .audio_dsp import StreamingResampler, pcm16_rms
else:
    from audio_dsp import StreamingResampler, pcm16_rms

WS_FRAME_UPLINK_CALLER = 0x01
WS_FRAME_DOWNLINK_AI = 0x02
SAMPLE_RATE = 16000
BLOCK_SAMPLES = 320
BLOCK_BYTES = BLOCK_SAMPLES * 2
BLOCK_SECONDS = BLOCK_SAMPLES / SAMPLE_RATE
RECONNECT_SECONDS = 2.0


@dataclass(frozen=True)
class QueueLimits:
    queued_ms: float = 160.0
    age_ms: float = 180.0


class AudioQueue:
    """FIFO of float32 mono blocks. The caller serializes cross-thread access."""

    def __init__(self, sample_rate: float, limits: QueueLimits = QueueLimits()) -> None:
        if not all(math.isfinite(value) and value > 0
                   for value in (sample_rate, limits.queued_ms, limits.age_ms)):
            raise ValueError("Sample rate and audio queue limits must be positive and finite")
        self.sample_rate = sample_rate
        self.max_frames = int(sample_rate * limits.queued_ms / 1000)
        if self.max_frames < 1:
            raise ValueError("Audio queue limit must hold at least one sample")
        self.age_s = limits.age_ms / 1000
        self.queued_frames = 0
        self.dropped_frames = 0
        self._blocks: deque[tuple[np.ndarray, float]] = deque()

    @property
    def queued_ms(self) -> float:
        return self.queued_frames * 1000 / self.sample_rate

    def push(self, samples: np.ndarray, captured_at: float) -> None:
        """Take ownership of a mono block and trim the oldest excess samples."""
        if not len(samples):
            return
        excess = max(0, self.queued_frames + len(samples) - self.max_frames)
        self.dropped_frames += excess
        while excess and self._blocks:
            excess -= len(self._take_head(excess))
        if excess:
            samples = samples[excess:].copy()
        self._blocks.append((samples, captured_at))
        self.queued_frames += len(samples)

    def pop(self, now: float, max_frames: int) -> np.ndarray:
        self._discard_expired(now)
        out = np.empty(min(max_frames, self.queued_frames), dtype=np.float32)
        self._copy_into(out)
        return out

    def pop_into(self, now: float, out: np.ndarray) -> None:
        """Copy into a device buffer and fill any underrun with silence."""
        self._discard_expired(now)
        self._copy_into(out)

    def _copy_into(self, out: np.ndarray) -> None:
        written = 0
        while written < len(out) and self._blocks:
            samples = self._take_head(len(out) - written)
            out[written:written + len(samples)] = samples
            written += len(samples)
        out[written:].fill(0)

    def pop_block(self, now: float) -> tuple[np.ndarray, float] | None:
        self._discard_expired(now)
        if not self._blocks:
            return None
        samples, captured_at = self._blocks.popleft()
        self.queued_frames -= len(samples)
        return samples, captured_at

    def clear(self) -> None:
        self._blocks.clear()
        self.queued_frames = 0

    def _discard_expired(self, now: float) -> None:
        while self._blocks and now - self._blocks[0][1] > self.age_s:
            samples, _ = self._blocks.popleft()
            self.queued_frames -= len(samples)
            self.dropped_frames += len(samples)

    def _take_head(self, max_frames: int) -> np.ndarray:
        samples, captured_at = self._blocks.popleft()
        if len(samples) > max_frames:
            self._blocks.appendleft((samples[max_frames:], captured_at))
            samples = samples[:max_frames]
        self.queued_frames -= len(samples)
        return samples


@dataclass
class _Downlink:
    resampler: StreamingResampler
    pending: bytes = b""
    pending_at: float = 0.0
    last_received_at: float | None = None


class DesktopAudioBridge:
    def __init__(
        self,
        input_rate: float,
        output_rate: float,
        *,
        capture_limits: QueueLimits = QueueLimits(),
        playback_limits: QueueLimits = QueueLimits(),
        clock=time.monotonic,
    ) -> None:
        self.input_rate = input_rate
        self.output_rate = output_rate
        self.clock = clock
        self.capture = AudioQueue(input_rate, capture_limits)
        self.playback = AudioQueue(output_rate, playback_limits)
        self._max_downlink_bytes = BLOCK_BYTES * math.ceil(playback_limits.queued_ms / (BLOCK_SECONDS * 1000))
        self._loop = asyncio.get_running_loop()
        self._capture_lock = threading.Lock()
        self._capture_ready = asyncio.Event()
        self._capture_notified = False
        self._capture_after = -math.inf
        self._playback_lock = threading.Lock()
        self._generation = 0
        self._downlink = _Downlink(StreamingResampler(SAMPLE_RATE, output_rate))
        self._rms = 0

    def on_input(self, indata: np.ndarray, frames: int, time_info: object, status: object) -> None:
        adc_time = getattr(time_info, "inputBufferAdcTime", 0.0)
        callback_time = getattr(time_info, "currentTime", 0.0)
        capture_delay = callback_time - adc_time if 0 < adc_time < callback_time else frames / self.input_rate
        captured_at = self.clock() - capture_delay
        with self._capture_lock:
            if captured_at < self._capture_after:
                return
            self.capture.push(indata[:, 0].copy(), captured_at)
            if not self._capture_notified:
                self._capture_notified = True
                self._loop.call_soon_threadsafe(self._capture_ready.set)

    def on_output(self, outdata: np.ndarray, frames: int, time_info: object, status: object) -> None:
        with self._playback_lock:
            self.playback.pop_into(self.clock(), outdata[:, 0])

    def flush_playback(self) -> None:
        with self._playback_lock:
            self._generation += 1
            self.playback.clear()
            # The old resampler belongs to any work already in flight.
            self._downlink = _Downlink(StreamingResampler(SAMPLE_RATE, self.output_rate))

    def feed_playback(self, pcm: bytes) -> None:
        received_at = self.clock()
        with self._playback_lock:
            generation = self._generation
            state = self._downlink

        if state.last_received_at is not None and received_at - state.last_received_at > self.playback.age_s:
            state.resampler.reset()
        if state.pending and received_at - state.pending_at > self.playback.age_s:
            state.pending = b""
            state.resampler.reset()
        state.last_received_at = received_at
        started_at = state.pending_at if state.pending else received_at
        pcm = state.pending + pcm
        complete = len(pcm) // BLOCK_BYTES * BLOCK_BYTES
        state.pending = pcm[complete:]
        state.pending_at = received_at if complete else started_at
        if not complete:
            return
        start = max(0, complete - self._max_downlink_bytes)
        if start:
            state.resampler.reset()
            started_at = received_at
        native_pcm = state.resampler.process(pcm[start:complete])
        samples = np.frombuffer(native_pcm, dtype="<i2").astype(np.float32)
        samples *= 1 / 32768.0

        with self._playback_lock:
            if generation == self._generation:
                self.playback.push(samples, started_at)

    def reset_connection(self) -> None:
        with self._capture_lock:
            self._capture_after = self.clock()
            self.capture.clear()
        self.flush_playback()
        self._rms = 0

    async def run_connection(self, ws) -> None:
        self.reset_connection()
        try:
            await run_tasks(self._send_audio(ws), self._heartbeat(ws), self._receive(ws))
        finally:
            self.reset_connection()

    async def _next_capture(self) -> tuple[np.ndarray, float, int]:
        while True:
            await self._capture_ready.wait()
            with self._capture_lock:
                block = self.capture.pop_block(self.clock())
                if block is not None:
                    samples, captured_at = block
                    return samples, captured_at, self.capture.dropped_frames
                # Keep the latch armed until the event loop drains the queue.
                self._capture_ready.clear()
                self._capture_notified = False

    async def _send_audio(self, ws) -> None:
        resampler = StreamingResampler(self.input_rate, SAMPLE_RATE)
        pending = b""
        pending_at = 0.0
        dropped_before = self.capture.dropped_frames
        while True:
            samples, captured_at, dropped = await self._next_capture()
            if dropped != dropped_before or (pending and self.clock() - pending_at > self.capture.age_s):
                resampler.reset()
                pending = b""
            dropped_before = dropped
            pcm = np.clip(np.rint(samples * 32768.0), -32768, 32767).astype("<i2").tobytes()
            if not pending:
                pending_at = captured_at
            pending += resampler.process(pcm)
            while len(pending) >= BLOCK_BYTES:
                remaining = self.capture.age_s - (self.clock() - pending_at)
                if remaining <= 0:
                    resampler.reset()
                    pending = b""
                    break
                frame, pending = pending[:BLOCK_BYTES], pending[BLOCK_BYTES:]
                pending_at = captured_at
                self._rms = pcm16_rms(frame)
                await asyncio.wait_for(ws.send(bytes([WS_FRAME_UPLINK_CALLER]) + frame), remaining)

    async def _heartbeat(self, ws) -> None:
        while True:
            await asyncio.sleep(2.0)
            status = {
                "type": "status",
                "board": "desktop-virtual-audio",
                "usb_mounted": True,
                "spk_active": True,
                "mic_active": True,
                "spk_rms": self._rms,
                "rssi": 0,
            }
            await asyncio.wait_for(ws.send(json.dumps(status)), self.capture.age_s)

    async def _receive(self, ws) -> None:
        async for msg in ws:
            if isinstance(msg, bytes):
                if len(msg) > 1 and msg[0] == WS_FRAME_DOWNLINK_AI:
                    self.feed_playback(msg[1:])
            else:
                try:
                    data = json.loads(msg)
                except (ValueError, RecursionError):
                    continue
                if isinstance(data, dict) and data.get("type") == "flush":
                    self.flush_playback()


def enqueue_audio(queue: asyncio.Queue, pcm: bytes) -> None:
    """Drop the oldest queued block when a bounded asyncio.Queue is full."""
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


def load_sounddevice():
    if sd is not None:
        return sd
    try:
        import sounddevice
    except (ImportError, OSError) as exc:
        raise SystemExit(
            f"Desktop audio requires sounddevice and a working PortAudio installation: {exc}\n"
            "Install Python dependencies with: pip install sounddevice numpy websockets"
        ) from exc
    return sounddevice


def list_devices() -> None:
    print(load_sounddevice().query_devices())


def resolve_device(spec: str | None, kind: str) -> int | None:
    if not spec:
        return None
    if spec.isdigit():
        return int(spec)
    needle = spec.lower()
    for idx, dev in enumerate(load_sounddevice().query_devices()):
        ch_key = "max_input_channels" if kind == "in" else "max_output_channels"
        if dev[ch_key] > 0 and needle in dev["name"].lower():
            return idx
    raise ValueError(f"No audio {kind} device matching '{spec}'. Run --list to see device names.")


async def run_bridge(
    url: str,
    token: str,
    endpoint_id: str,
    in_dev: int | None,
    out_dev: int | None,
    *,
    capture_limits: QueueLimits = QueueLimits(),
    playback_limits: QueueLimits = QueueLimits(),
) -> None:
    audio = load_sounddevice()
    ws_lib = sys.modules.get("websockets") or websockets
    if ws_lib is None:
        try:
            import websockets as ws_lib
        except ImportError as exc:
            raise SystemExit("Desktop audio requires websockets. Install with: pip install websockets") from exc

    parts = urlsplit(url)
    params = dict(parse_qsl(parts.query))
    params["kind"] = "desktop"
    if endpoint_id:
        params["id"] = endpoint_id
    if token:
        params["token"] = token
    url = urlunsplit(parts._replace(query=urlencode(params)))

    if hasattr(audio, "query_devices"):
        input_rate = float(audio.query_devices(in_dev, kind="input")["default_samplerate"])
        output_rate = float(audio.query_devices(out_dev, kind="output")["default_samplerate"])
    else:
        input_rate = float(SAMPLE_RATE)
        output_rate = float(SAMPLE_RATE)
    bridge = DesktopAudioBridge(
        input_rate, output_rate, capture_limits=capture_limits, playback_limits=playback_limits,
    )
    print(f"Opening mono audio streams (in={in_dev} at {input_rate:g} Hz, out={out_dev} at {output_rate:g} Hz)...")
    with audio.InputStream(
        device=in_dev,
        samplerate=input_rate,
        channels=1,
        dtype="float32",
        latency="low",
        blocksize=round(input_rate * BLOCK_SECONDS),
        callback=bridge.on_input,
    ), audio.OutputStream(
        device=out_dev,
        samplerate=output_rate,
        channels=1,
        dtype="float32",
        latency="low",
        blocksize=round(output_rate * BLOCK_SECONDS),
        callback=bridge.on_output,
    ):
        while True:
            try:
                print("Connecting to gateway...")
                async with ws_lib.connect(
                    url, max_size=2 * 1024 * 1024, max_queue=8, write_limit=4096, close_timeout=1,
                ) as ws:
                    print("Desktop audio bridge connected to CallStick Gateway!")
                    await bridge.run_connection(ws)
                print("Bridge disconnected, reconnecting in 2s...")
            except Exception as exc:
                print(f"Bridge disconnected ({type(exc).__name__}), reconnecting in 2s...")
            await asyncio.sleep(RECONNECT_SECONDS)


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
