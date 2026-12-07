"""Shared bounded audio queues and lazily loaded desktop playback."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from importlib import import_module

import numpy as np

SAMPLE_RATE = 16000
BLOCK_MS = 20
BLOCK_SECONDS = 0.02
BLOCK_SAMPLES = 320
BLOCK_BYTES = 640


class CaptureUnavailable(RuntimeError):
    pass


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


class _SoundDeviceStream:
    def __init__(self, stream) -> None:
        self._stream = stream

    def start(self) -> None:
        self._stream.start()

    def stop(self) -> None:
        try:
            self._stream.abort()
        finally:
            self._stream.close()

    def flush(self) -> None:
        self._stream.abort()
        self._stream.start()


class SoundDevicePlayback:
    """Mono float32 playback shared by native desktop backends."""

    @staticmethod
    def _sounddevice():
        try:
            return import_module("sounddevice")
        except (ImportError, OSError) as exc:
            raise CaptureUnavailable('Install playback support with pip install -e ".[desktop]".') from exc

    def playback_rate(self, device: str | int) -> float:
        return float(self._sounddevice().query_devices(device, "output")["default_samplerate"])

    def open_playback(self, device: str | int, rate: float, render: Callable) -> _SoundDeviceStream:
        def callback(out, frames, time_info, status) -> None:
            render(out[:, 0])

        return _SoundDeviceStream(self._sounddevice().OutputStream(
            device=device, samplerate=rate, channels=1, dtype="float32",
            latency="low", callback=callback,
        ))
