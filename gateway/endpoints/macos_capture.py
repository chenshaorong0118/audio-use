"""Single-process capture through Core Audio taps (macOS 14.2+)."""

from __future__ import annotations

import platform
import sys
from collections.abc import Awaitable, Callable
from importlib import import_module

import numpy as np

from .native_desktop import (
    CaptureCallback, CaptureUnavailable, DesktopBackend, DesktopTarget,
    NativeDesktopEndpoint, list_targets as _list_targets,
)


class _CatapStream:
    def __init__(self, session) -> None:
        self._session = session

    def start(self) -> None:
        self._session.start()

    def stop(self) -> None:
        self._session.stop()

    @property
    def capture_failed(self) -> bool:
        failed = getattr(self._session, "capture_failed", False)
        return bool(failed() if callable(failed) else failed)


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


class _CatapBackend:
    def __init__(self, catap=None) -> None:
        self._module = catap

    def _catap(self):
        if self._module is None:
            if sys.platform != "darwin":
                raise CaptureUnavailable("Native process capture requires macOS 14.2 or newer.")
            version = platform.mac_ver()[0].split(".")
            if len(version) < 2 or not all(part.isdigit() for part in version[:2]) or (
                int(version[0]), int(version[1])
            ) < (14, 2):
                raise CaptureUnavailable("Native process capture requires macOS 14.2 or newer.")
            if sys.version_info < (3, 11):
                raise CaptureUnavailable("catap requires Python 3.11 or newer.")
            try:
                self._module = import_module("catap")
            except (ImportError, OSError) as exc:
                raise CaptureUnavailable('Install the macOS capture extra with pip install -e ".[macos-capture]".') from exc
        return self._module

    def list_targets(self) -> list[DesktopTarget]:
        return [
            DesktopTarget(process.pid, process.name or f"PID {process.pid}",
                          process.bundle_id, getattr(process, "object_id", None), process)
            for process in self._catap().list_audio_processes()
            if process.pid > 0
        ]

    def open_capture(self, target: DesktopTarget, on_buffer: CaptureCallback) -> _CatapStream:
        def accept_buffer(buffer) -> None:
            # Only expose the borrowed buffer as a view. The shared callback
            # takes a bounded copy before Core Audio can reuse its memory.
            samples = getattr(buffer, "samples", None)
            if samples is None:
                samples = buffer.data
            if isinstance(samples, (bytes, bytearray, memoryview)):
                samples = np.frombuffer(samples, dtype=np.float32)
            if samples.ndim == 1:
                samples = samples.reshape(-1, getattr(buffer, "channels", 1))
            on_buffer(samples, buffer.sample_rate)

        session = self._catap().record_process(target.handle, on_buffer=accept_buffer, max_pending_buffers=4)
        return _CatapStream(session)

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


def list_targets(preset: str | None = None, *, backend: DesktopBackend | None = None) -> list[DesktopTarget]:
    return _list_targets(_CatapBackend() if backend is None else backend, preset)


class MacOSCaptureEndpoint(NativeDesktopEndpoint):
    def __init__(
        self, target: DesktopTarget | str | int, *, on_pcm: Callable[[bytes], Awaitable[None]],
        playback: str | int | None = None, backend: DesktopBackend | None = None,
    ) -> None:
        super().__init__(
            target, on_pcm=on_pcm, playback=playback, backend=_CatapBackend() if backend is None else backend,
        )
