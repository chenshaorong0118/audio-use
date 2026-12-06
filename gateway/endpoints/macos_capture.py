"""Single-process capture through Core Audio taps (macOS 14.2+)."""

from __future__ import annotations

import asyncio
import platform
import sys
from collections.abc import Awaitable, Callable, Sequence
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
        close = getattr(self._session, "close", None)
        if callable(close):
            close()
        else:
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
                          process.bundle_id,
                          getattr(process, "audio_object_id", getattr(process, "object_id", None)), process)
            for process in self._catap().list_audio_processes()
            if process.pid > 0
        ]

    def open_capture(
        self, target: DesktopTarget, on_buffer: CaptureCallback, *,
        mute: bool = False, extra_targets=None,
    ) -> _CatapStream:
        def accept_buffer(buffer) -> None:
            stream_format = getattr(buffer, "format", None)
            rate = getattr(stream_format, "sample_rate", getattr(buffer, "sample_rate", None))
            channels = getattr(stream_format, "num_channels", getattr(buffer, "channels", 1))
            samples = getattr(buffer, "samples", None)
            if samples is None:
                samples = buffer.data
            if isinstance(samples, (bytes, bytearray, memoryview)):
                sample_type = getattr(stream_format, "sample_type", "float")
                bits = getattr(stream_format, "bits_per_sample", 32)
                dtype = {
                    ("float", 32): np.float32, ("float", 64): np.float64,
                    ("signed_integer", 16): np.int16, ("signed_integer", 32): np.int32,
                }.get((sample_type, bits))
                if dtype is None:
                    raise ValueError(f"Unsupported catap PCM format: {sample_type} {bits}-bit")
                samples = np.frombuffer(samples, dtype=dtype).astype(np.float32, copy=False)
                if sample_type == "signed_integer":
                    samples /= float(1 << (bits - 1))
                samples = np.clip(samples, -1.0, 1.0)
            if samples.ndim == 1 and channels > 0 and len(samples) % channels == 0:
                samples = samples.reshape(-1, channels)
            # The shared callback takes a bounded copy of borrowed arrays.
            on_buffer(samples, rate)

        targets = [target, *(extra_targets or ())]
        module = self._catap()
        handles = target.handle
        if len(targets) > 1:
            record = getattr(module, "record_processes", None)
            if not callable(record):
                raise CaptureUnavailable("Multi-process capture requires catap.record_processes (catap 0.6.1).")
            handles = [t.handle for t in targets]
        else:
            record = module.record_process
        kwargs = {"on_buffer": accept_buffer, "max_pending_buffers": 64}
        if mute:
            kwargs["mute"] = True
        try:
            session = record(handles, **kwargs)
        except TypeError as exc:
            if mute:
                raise CaptureUnavailable("catap cannot enable mute=True (CATapMuted); capture was not started.") from exc
            raise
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
        mute: bool = False, targets: Sequence[DesktopTarget] | None = None,
    ) -> None:
        if targets is not None and not targets:
            raise ValueError("targets must contain at least one audio process")
        self._mute = mute
        self._targets = tuple(targets) if targets is not None else ()
        super().__init__(
            self._targets[0] if self._targets else target,
            on_pcm=on_pcm, playback=playback, backend=_CatapBackend() if backend is None else backend,
        )

    @property
    def capture_targets(self) -> tuple[DesktopTarget, ...]:
        return self._targets or ((self.target,) if self.target is not None else ())

    def snapshot(self) -> dict:
        return {**super().snapshot(), "capture_targets": [t.snapshot() for t in self.capture_targets]}

    async def update_targets(self, targets: Sequence[DesktopTarget]) -> bool:
        targets = tuple(targets)
        async with self._lifecycle:
            if not self._running or not targets:
                return False
            if {(t.pid, t.instance) for t in targets} == {(t.pid, t.instance) for t in self.capture_targets}:
                return False
            await self._close_capture()
            self._targets = targets
            self.target = targets[0]
            try:
                await self._open_capture(self._targets[0])
            except BaseException:
                self.capture_failed = True
                raise
            return True

    async def _open_capture(self, target: DesktopTarget | None) -> None:
        if not self._mute and len(self._targets) <= 1:
            await super()._open_capture(target)
            return
        assert target is not None
        await self._start_capture_stream(lambda on_buffer: self._backend.open_capture(
            target, on_buffer, mute=self._mute, extra_targets=self._targets[1:],
        ))
        self.target = target

    async def _recover_capture(self, woke: bool) -> None:
        if len(self._targets) <= 1:
            await super()._recover_capture(woke)
            if self.target is not None:
                self._targets = (self.target,)
            return
        # A mixed tap must retain every selected process, including on wake.
        # Never restart with an expired helper handle or silently narrow scope.
        available = await asyncio.to_thread(self._backend.list_targets)
        current = [next((item for item in available if item == old), None) for old in self._targets]
        stream = self._capture_stream
        if any(item is None for item in current):
            self.capture_failed = True
            await self._close_capture()
            return
        if woke or (stream is not None and await asyncio.to_thread(lambda: stream.capture_failed)):
            self.capture_failed = True
            await self._close_capture()
        if self._capture_stream is None:
            self._targets = tuple(current)
            await self._open_capture(current[0])
