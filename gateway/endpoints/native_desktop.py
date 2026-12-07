"""Shared process capture, playback buffering, and recovery for desktop endpoints."""

from __future__ import annotations

import asyncio
import logging
import math
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol, TypeVar
from uuid import uuid4

import numpy as np

from .base import EndpointCapabilities, FlushStatus
from .audio_io import AudioQueue, BLOCK_BYTES, BLOCK_SECONDS, CaptureUnavailable, QueueLimits, SAMPLE_RATE

if __package__ == "gateway.endpoints":
    from ..audio_dsp import StreamingResampler, pcm16_rms
else:
    from audio_dsp import StreamingResampler, pcm16_rms

logger = logging.getLogger(__name__)
QUEUE_LIMITS = QueueLimits(queued_ms=160.0, age_ms=180.0)
# Allow the desktop pacer's initial burst plus native output scheduling jitter.
PLAYBACK_QUEUE_LIMITS = QueueLimits(queued_ms=260.0, age_ms=300.0)
_PRESETS = {
    "wechat": ("wechat", "weixin", "com.tencent.xinwechat"),
    "phone": ("phone", "facetime", "avconferenced", "telephonyutilities",
              "callservicesd", "incallservice", "macincallservice",
              "com.apple.mobilephone", "com.apple.facetime", "com.apple.avconferenced",
              "com.apple.telephonyutilities"),
    "meeting": ("zoom", "zoom.us", "us.zoom.xos", "teams", "microsoft teams",
                "com.microsoft.teams", "com.microsoft.teams2", "tencent meeting",
                "voov meeting", "wemeet", "com.tencent.wemeet", "webex", "com.cisco.webexmeetingsapp",
                "ms-teams", "voovmeeting", "wemeetapp", "ciscowebexstart"),
}
DESKTOP_PRESETS = tuple(_PRESETS)
IGNORED_SETTINGS_BUNDLES = frozenset({
    "com.apple.sound-settings.extension",
    "com.apple.accessibility-settings.extension",
    "com.apple.siri-settings.extension",
    "com.apple.systempreferences",
    "com.apple.controlcenter",
})


def is_ignored_settings_bundle(bundle_id: str | None) -> bool:
    bundle = (bundle_id or "").casefold()
    return bundle in IGNORED_SETTINGS_BUNDLES or bundle.endswith("-settings.extension")


class TargetNotFound(ValueError):
    pass


class AmbiguousTarget(ValueError):
    pass


class UnsupportedPlatformOption(ValueError):
    pass


@dataclass(frozen=True)
class DesktopTarget:
    pid: int
    name: str
    bundle_id: str | None = None
    # Use the platform's process-instance identifier when it is available.
    instance: int | None = None
    handle: object = field(default=None, repr=False, compare=False)

    def snapshot(self) -> dict:
        return {"pid": self.pid, "name": self.name, "bundle_id": self.bundle_id}

    @property
    def identity(self) -> str:
        return (self.bundle_id or self.name).casefold()


class CaptureCallback(Protocol):
    def __call__(self, samples: np.ndarray, rate: float, captured_at: float | None = None, /) -> None: ...


PlaybackCallback = Callable[[np.ndarray], None]


class CaptureStream(Protocol):
    @property
    def capture_failed(self) -> bool: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...


class PlaybackStream(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def flush(self) -> None: ...


_Stream = TypeVar("_Stream", CaptureStream, PlaybackStream)


class DesktopBackend(Protocol):
    def list_targets(self) -> Sequence[DesktopTarget]: ...
    def open_capture(self, target: DesktopTarget, on_buffer: CaptureCallback) -> CaptureStream: ...
    def playback_rate(self, device: str | int) -> float: ...
    def open_playback(self, device: str | int, rate: float, render: PlaybackCallback) -> PlaybackStream: ...


def list_targets(backend: DesktopBackend, preset: str | None = None) -> list[DesktopTarget]:
    aliases = None if preset is None else _PRESETS.get(preset.casefold())
    if preset is not None and aliases is None:
        raise ValueError("Unknown preset. Choose wechat, phone, or meeting.")
    return sorted(
        (target for target in backend.list_targets()
         if aliases is None or target.identity in aliases or target.name.casefold() in aliases),
        key=lambda target: (target.name.casefold(), target.pid),
    )


def resolve_target(backend: DesktopBackend, selector: DesktopTarget | str | int) -> DesktopTarget:
    if isinstance(selector, DesktopTarget):
        return selector
    if isinstance(selector, int):
        candidates = [target for target in list_targets(backend) if target.pid == selector]
    else:
        name = selector.strip().casefold()
        candidates = list_targets(backend, name) if name in _PRESETS else [
            target for target in list_targets(backend)
            if name in (target.name.casefold(), target.identity)
        ]
    if not candidates:
        raise TargetNotFound("No matching audio process. Open the call app and list desktop targets.")
    if len(candidates) > 1 and isinstance(selector, str) and selector.strip().casefold() == "phone":
        avconf = [
            target for target in candidates
            if target.identity == "com.apple.avconferenced" or target.name.casefold() == "avconferenced"
        ]
        if len(avconf) == 1:
            return avconf[0]
    if len(candidates) != 1:
        raise AmbiguousTarget("Multiple audio processes match. List desktop targets and specify a PID.")
    return candidates[0]


def windows_capture_platform() -> bool:
    return sys.platform == "win32"


def list_platform_targets(preset: str | None = None) -> list[DesktopTarget]:
    if windows_capture_platform():
        from .windows_capture import list_targets as enumerate_targets
    else:
        from .macos_capture import list_targets as enumerate_targets
    return enumerate_targets(preset)


# Retain the original import and monkeypatch target.
platform_targets = list_platform_targets


def create_platform_endpoint(
    target: DesktopTarget | str | int, *, on_pcm: Callable[[bytes], Awaitable[None]],
    playback: str | int | None = None, allow_system_loopback: bool = False,
    is_windows=None, windows_factory=None, macos_factory=None,
):
    """Construct the platform endpoint, retaining injectable legacy factories."""
    if (is_windows or windows_capture_platform)():
        return (windows_factory or create_windows_endpoint)(
            target, on_pcm=on_pcm, playback=playback, allow_system_loopback=allow_system_loopback,
        )
    if allow_system_loopback:
        raise UnsupportedPlatformOption("allow_system_loopback is only available on Windows")
    if macos_factory is None:
        from .macos_capture import MacOSCaptureEndpoint
        macos_factory = MacOSCaptureEndpoint
    return macos_factory(target, on_pcm=on_pcm, playback=playback)


def create_windows_endpoint(
    target: DesktopTarget | str | int, *, on_pcm: Callable[[bytes], Awaitable[None]],
    playback: str | int | None = None, allow_system_loopback: bool = False,
) -> NativeDesktopEndpoint:
    from .windows_capture import WindowsCaptureEndpoint

    return WindowsCaptureEndpoint(
        target, on_pcm=on_pcm, playback=playback, allow_system_loopback=allow_system_loopback,
    )


class NativeDesktopEndpoint:
    """Own one process capture stream and an optional independent playback stream."""

    POLL_SECONDS = 0.5
    WAKE_GAP_SECONDS = 3.0
    SILENCE_FRAMES = 150
    SILENCE_MESSAGE = "Capture is all zero. On macOS, check system audio capture permission."

    def __init__(
        self, target: DesktopTarget | str | int, *,
        on_pcm: Callable[[bytes], Awaitable[None]], playback: str | int | None, backend: DesktopBackend,
    ) -> None:
        self.endpoint_id = f"native-{uuid4().hex}"
        self.capture_mode = "process"
        self._selector = target
        self.target: DesktopTarget | None = None
        self._on_pcm = on_pcm
        self._playback_device = playback
        self._backend = backend
        self._lifecycle = asyncio.Lock()
        self._capture_lock = threading.Lock()
        self._playback_lock = threading.Lock()
        self._capture_event = asyncio.Event()
        self._capture: AudioQueue | None = None
        self._playback: AudioQueue | None = None
        self._playback_resampler: StreamingResampler | None = None
        self._capture_stream: CaptureStream | None = None
        self._playback_stream: PlaybackStream | None = None
        self._reader: asyncio.Task | None = None
        self._monitor: asyncio.Task | None = None
        self._running = False
        self._generation = 0
        self._notified = False
        self._epoch = 0
        self._playback_flushing = False
        self.on_capture_reset: Callable[[], None] | None = None
        self.capture_failed = False
        self.silence_warning = False
        self._last_capture_rms = 0
        self._last_capture_at = 0.0

    @property
    def capture_rms(self) -> int:
        return self._last_capture_rms if time.monotonic() - self._last_capture_at < 2.0 else 0

    @property
    def capabilities(self) -> EndpointCapabilities:
        playback = self._playback_device is not None
        return EndpointCapabilities(
            process_isolated=self.capture_mode == "process", capture=True, playback=playback,
            full_duplex=playback, hardware_hook=False, dtmf_inband=playback, flush_ack=playback,
        )

    def snapshot(self) -> dict:
        return {
            "id": self.endpoint_id, "kind": "desktop", "board": "desktop", "capture_mode": self.capture_mode,
            "connected": self._running, "target": self.target.snapshot() if self.target else None,
            "playback_device": self._playback_device,
            "capture_failed": self.capture_failed, "silence_warning": self.silence_warning,
            "capture_rms": self.capture_rms,
        }

    async def start(self) -> None:
        async with self._lifecycle:
            if self._running:
                return
            self.target = await asyncio.to_thread(self._resolve_capture_target)
            self._running = True
            try:
                if self._playback_device is not None:
                    device = self._playback_device
                    rate = await asyncio.to_thread(self._backend.playback_rate, device)
                    self._playback = AudioQueue(rate, PLAYBACK_QUEUE_LIMITS)
                    self._playback_resampler = StreamingResampler(SAMPLE_RATE, rate)
                    self._playback_stream = await self._open_stream(
                        lambda: self._backend.open_playback(device, rate, self._render),
                    )
                await self._open_capture(self.target)
            except BaseException:
                await self._close_streams()
                raise
            self._reader = asyncio.create_task(self._read_capture())
            self._monitor = asyncio.create_task(self._watch_capture())

    def _resolve_capture_target(self) -> DesktopTarget | None:
        return resolve_target(self._backend, self._selector)

    async def _open_capture(self, target: DesktopTarget | None) -> None:
        assert target is not None
        await self._start_capture_stream(lambda on_buffer: self._backend.open_capture(target, on_buffer))
        self.target = target

    async def _start_capture_stream(self, open_capture: Callable[[CaptureCallback], CaptureStream]) -> None:
        loop = asyncio.get_running_loop()
        generation = self._generation

        def on_buffer(samples: np.ndarray, rate: float, captured_at: float | None = None) -> None:
            self._copy_capture(samples, rate, generation, loop, captured_at)

        self._capture_stream = await self._open_stream(lambda: open_capture(on_buffer))
        self.capture_failed = False

    @staticmethod
    async def _open_stream(open_stream: Callable[[], _Stream]) -> _Stream:
        def open_and_start() -> _Stream:
            stream = open_stream()
            try:
                stream.start()
            except BaseException:
                stream.stop()
                raise
            return stream

        task = asyncio.create_task(asyncio.to_thread(open_and_start))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The native operation can complete after its caller is cancelled.
            result, = await asyncio.gather(task, return_exceptions=True)
            if not isinstance(result, BaseException):
                await asyncio.to_thread(result.stop)
            raise

    def _copy_capture(
        self, samples: np.ndarray, rate: float, generation: int, loop, captured_at: float | None = None,
    ) -> None:
        if not self._capture_lock.acquire(blocking=False):
            return
        try:
            if not self._running or generation != self._generation or not len(samples):
                return
            if not math.isfinite(rate) or rate * QUEUE_LIMITS.queued_ms < 1000:
                return
            if self._capture is None or self._capture.sample_rate != rate:
                self._capture = AudioQueue(rate, QUEUE_LIMITS)
            # Native audio can own the source memory. Copy at most one queue's worth.
            limit = self._capture.max_frames
            self._capture.dropped_frames += max(0, len(samples) - limit)
            self._capture.push(samples[-limit:].copy(), time.monotonic() if captured_at is None else captured_at)
            if not self._notified:
                self._notified = True
                loop.call_soon_threadsafe(self._capture_event.set)
        finally:
            self._capture_lock.release()

    async def _read_capture(self) -> None:
        pending = bytearray()
        pending_at = 0.0
        resampler = None
        previous = None
        zero_run = 0
        had_audio = False
        while True:
            await self._capture_event.wait()
            with self._capture_lock:
                queue = self._capture
                generation = self._generation
                block = queue.pop_block(time.monotonic()) if queue is not None else None
                if block is None:
                    self._notified = False
                    self._capture_event.clear()
                    continue
                source = (queue, generation, queue.dropped_frames)
            samples, captured_at = block
            if source != previous or captured_at - pending_at > QUEUE_LIMITS.age_ms / 1000:
                pending.clear()
                resampler = StreamingResampler(queue.sample_rate, SAMPLE_RATE)
                zero_run = 0
            previous = source
            if not pending:
                pending_at = captured_at
            if samples.ndim == 2:
                samples = samples.mean(axis=1, dtype=np.float32)
            pcm = np.rint(np.clip(samples * 32768.0, -32768, 32767)).astype("<i2").tobytes()
            pending.extend(resampler.process(pcm))
            while len(pending) >= BLOCK_BYTES:
                if generation != self._generation or time.monotonic() - pending_at > QUEUE_LIMITS.age_ms / 1000:
                    pending.clear()
                    break
                frame = bytes(pending[:BLOCK_BYTES])
                self._last_capture_rms = pcm16_rms(frame)
                self._last_capture_at = time.monotonic()
                del pending[:BLOCK_BYTES]
                pending_at += BLOCK_SECONDS
                has_signal = any(frame)
                if has_signal:
                    had_audio = True
                zero_run = 0 if has_signal else zero_run + 1
                warning = zero_run >= self.SILENCE_FRAMES
                if warning and not self.silence_warning and not had_audio:
                    logger.warning(self.SILENCE_MESSAGE)
                self.silence_warning = warning
                try:
                    await self._on_pcm(frame)
                except Exception:
                    logger.exception("Native desktop uplink failed")
            await asyncio.sleep(0)

    async def _close_capture(self) -> None:
        with self._capture_lock:
            self._generation += 1
            self._capture = None
            self.silence_warning = False
            self._last_capture_rms = 0
            self._last_capture_at = 0.0
        stream, self._capture_stream = self._capture_stream, None
        if stream is not None:
            if self._running and self.on_capture_reset is not None:
                self.on_capture_reset()
            await asyncio.to_thread(stream.stop)

    async def _watch_capture(self) -> None:
        last_wall, last_mono = time.time(), time.monotonic()
        while True:
            await asyncio.sleep(self.POLL_SECONDS)
            wall, mono = time.time(), time.monotonic()
            # Wall time detects suspension even if the monotonic clock pauses.
            woke = (mono - last_mono >= self.WAKE_GAP_SECONDS
                    or wall - last_wall - (mono - last_mono) >= self.WAKE_GAP_SECONDS)
            last_wall, last_mono = wall, mono
            async with self._lifecycle:
                try:
                    await self._recover_capture(woke)
                except Exception:
                    self.capture_failed = True
                    logger.exception("Native desktop capture recovery failed")
                    try:
                        await self._close_capture()
                    except Exception:
                        logger.exception("Could not close failed native capture")

    async def _recover_capture(self, woke: bool) -> None:
        assert self.target is not None
        stream = self._capture_stream
        if woke or (stream is not None and await asyncio.to_thread(lambda: stream.capture_failed)):
            self.capture_failed = True
            await self._close_capture()
        targets = await asyncio.to_thread(self._backend.list_targets)
        current = next((target for target in targets if target == self.target), None)
        if current is not None and self._capture_stream is not None:
            return
        self.capture_failed = True
        if self._capture_stream is not None:
            await self._close_capture()
        matches = [target for target in targets if target.identity == self.target.identity]
        replacement = current or (matches[0] if len(matches) == 1 else None)
        if replacement is not None:
            await self._open_capture(replacement)

    def enqueue_playback(self, pcm16: bytes, *, epoch: int) -> bool:
        """Accept gateway PCM without waiting for an output device or callback."""
        queue = self._playback
        if not self._running or queue is None or self._playback_flushing or epoch < self._epoch:
            return False
        if epoch > self._epoch:
            self._reset_playback(epoch)
        limit = int(SAMPLE_RATE * PLAYBACK_QUEUE_LIMITS.queued_ms / 1000) * 2
        pcm = pcm16[:len(pcm16) & ~1]
        if not pcm:
            return False
        if len(pcm) > limit:
            self._playback_resampler.reset()
        native = self._playback_resampler.process(pcm[-limit:])
        samples = np.frombuffer(native, dtype="<i2").astype(np.float32) / 32768
        with self._playback_lock:
            queue.push(samples, time.monotonic())
        return True

    def _render(self, out: np.ndarray) -> None:
        if not self._playback_lock.acquire(blocking=False):
            out.fill(0)
            return
        try:
            if self._playback is None:
                out.fill(0)
            else:
                self._playback.pop_into(time.monotonic(), out)
        finally:
            self._playback_lock.release()

    async def flush(self, epoch: int) -> FlushStatus:
        async with self._lifecycle:
            if not self._running or epoch < self._epoch:
                return "outcome_unknown"
            self._reset_playback(epoch)
            stream = self._playback_stream
            if stream is not None:
                self._playback_flushing = True
                task = asyncio.create_task(asyncio.to_thread(stream.flush))
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    await asyncio.gather(task, return_exceptions=True)
                    raise
                except Exception:
                    logger.exception("Native desktop playback flush failed")
                    return "outcome_unknown"
                finally:
                    self._playback_flushing = False
            return "flush_completed"

    def _reset_playback(self, epoch: int) -> None:
        self._epoch = epoch
        with self._playback_lock:
            if self._playback is not None:
                self._playback.clear()
                self._playback_resampler.reset()

    async def _close_streams(self) -> None:
        self._running = False
        try:
            await self._close_capture()
        finally:
            with self._playback_lock:
                self._playback = None
                self._playback_resampler = None
            stream, self._playback_stream = self._playback_stream, None
            if stream is not None:
                await asyncio.to_thread(stream.stop)

    async def stop(self) -> None:
        async with self._lifecycle:
            tasks = [task for task in (self._reader, self._monitor) if task is not None]
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                self._reader = self._monitor = None
                await self._close_streams()
