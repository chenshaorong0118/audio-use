"""Windows WASAPI Application Loopback with explicit system-loopback consent."""

from __future__ import annotations

import ctypes as ct
import ntpath
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import contextmanager, nullcontext
from ctypes import wintypes as wt
from dataclasses import dataclass, field
from functools import cache, cached_property
from importlib import import_module
from typing import Protocol

import numpy as np

from .native_desktop import (
    QUEUE_LIMITS, CaptureCallback, CaptureStream, CaptureUnavailable, DesktopBackend, DesktopTarget,
    NativeDesktopEndpoint, TargetNotFound, list_targets as _list_targets,
)

_MIN_BUILD = 20348
_VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK = r"VAD\Process_Loopback"
_AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
_PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE = 0
_VT_BLOB = 65
_STREAMFLAGS_LOOPBACK = 0x00020000
_STREAMFLAGS_EVENTCALLBACK = 0x00040000
_STREAMFLAGS_AUTOCONVERTPCM = 0x80000000
_BUFFERFLAGS_SILENT = 0x2
_BUFFERFLAGS_TIMESTAMP_ERROR = 0x4
_WAIT_TIMEOUT = 258


class ProcessCaptureUnavailable(CaptureUnavailable):
    code = "process_capture_unavailable"


class WindowsBackend(DesktopBackend, Protocol):
    def windows_build(self) -> int: ...
    def open_system_loopback(self, on_buffer: CaptureCallback) -> CaptureStream: ...


@dataclass(frozen=True)
class WindowsTarget(DesktopTarget):
    image_path: str = field(kw_only=True)

    @property
    def identity(self) -> str:
        return self.image_path


def list_targets(preset: str | None = None, *, backend: WindowsBackend | None = None) -> list[DesktopTarget]:
    return _list_targets(_WindowsBackend() if backend is None else backend, preset)


class WindowsCaptureEndpoint(NativeDesktopEndpoint):
    SILENCE_MESSAGE = "Windows capture is all zero. Check that the selected app is playing audio."

    def __init__(
        self, target: DesktopTarget | str | int, *, on_pcm: Callable[[bytes], Awaitable[None]],
        playback: str | int | None = None, allow_system_loopback: bool = False,
        backend: WindowsBackend | None = None,
    ) -> None:
        if type(allow_system_loopback) is not bool:
            raise TypeError("allow_system_loopback must be a boolean")
        self._prepare_backend: Callable[[], None] | None = None
        if backend is None:
            backend = _WindowsBackend()
            self._prepare_backend = backend.load_comtypes
        self._windows_backend = backend
        self._allow_system_loopback = allow_system_loopback
        self._capture_error: ProcessCaptureUnavailable | None = None
        super().__init__(
            target, on_pcm=on_pcm, playback=None if playback is None or playback == "" else playback,
            backend=self._windows_backend,
        )

    def snapshot(self) -> dict:
        state = super().snapshot()
        if self._capture_error is not None:
            state["capture_error"] = {"code": self._capture_error.code, "detail": str(self._capture_error)}
        return state

    async def start(self) -> None:
        # comtypes initializes the importing apartment. Load it on the control
        # thread; the WASAPI client itself is created and released on its MTA.
        if self._prepare_backend is not None:
            self._require_supported_build()
            self._prepare_backend()
        await super().start()

    def _require_supported_build(self) -> None:
        if self._windows_backend.windows_build() < _MIN_BUILD:
            raise ProcessCaptureUnavailable("Windows Application Loopback requires build 20348 or newer.")

    def _resolve_capture_target(self) -> DesktopTarget | None:
        self._require_supported_build()
        try:
            if self.target is not None:
                return self.target  # The backend revalidates this instance before activating it.
            return super()._resolve_capture_target()
        except TargetNotFound as exc:
            if self._allow_system_loopback:
                return None
            raise ProcessCaptureUnavailable(str(exc)) from exc
        except OSError as exc:
            raise ProcessCaptureUnavailable("Could not enumerate Windows capture processes.") from exc

    async def _open_capture(self, target: DesktopTarget | None) -> None:
        if target is not None:
            try:
                await super()._open_capture(target)
                self.capture_mode = "process"
                self._capture_error = None
                return
            except Exception as exc:
                if self._monitor is not None or not self._allow_system_loopback:
                    if isinstance(exc, ProcessCaptureUnavailable):
                        raise
                    raise ProcessCaptureUnavailable("Could not activate Windows process capture.") from exc
                # Drop any frames queued by a process stream that failed to start.
                await self._close_capture()
        if not self._allow_system_loopback:
            raise ProcessCaptureUnavailable("No matching Windows capture process.")
        try:
            await self._start_capture_stream(self._windows_backend.open_system_loopback)
        except Exception as exc:
            raise ProcessCaptureUnavailable("Could not activate the authorized Windows system loopback.") from exc
        self.capture_mode = "system_loopback"
        self._capture_error = None

    async def _recover_capture(self, woke: bool) -> None:
        try:
            if self.capture_mode == "system_loopback":
                stream = self._capture_stream
                if woke or stream is None or stream.capture_failed:
                    self.capture_failed = True
                    await self._close_capture()
                    await self._open_capture(None)
                return
            await super()._recover_capture(woke)
        except Exception as exc:
            error = exc if isinstance(exc, ProcessCaptureUnavailable) else ProcessCaptureUnavailable(
                "Could not recover Windows process capture."
            )
            self._capture_error = error
            if error is exc:
                raise
            raise error from exc
        if self.capture_failed:
            self._capture_error = ProcessCaptureUnavailable("The selected Windows process is unavailable.")


def _bind(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


class _Processes:
    def __init__(self) -> None:
        kernel = ct.WinDLL("kernel32", use_last_error=True)
        dword_ptr = ct.POINTER(wt.DWORD)
        filetime_ptr = ct.POINTER(wt.FILETIME)
        self._enumerate = _bind(kernel, "K32EnumProcesses", wt.BOOL, dword_ptr, wt.DWORD, dword_ptr)
        self._open = _bind(kernel, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
        self._image = _bind(kernel, "QueryFullProcessImageNameW", wt.BOOL,
                            wt.HANDLE, wt.DWORD, wt.LPWSTR, dword_ptr)
        self._times = _bind(kernel, "GetProcessTimes", wt.BOOL, wt.HANDLE, *([filetime_ptr] * 4))
        self.wait = _bind(kernel, "WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
        self.close = _bind(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
        self.create_event = _bind(kernel, "CreateEventW", wt.HANDLE,
                                  ct.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)

    @contextmanager
    def handle(self, pid: int):
        if not 0 < pid <= 0xFFFFFFFF:
            raise ValueError("Expected a Windows process ID")
        handle = self._open(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not handle:
            raise ct.WinError(ct.get_last_error())
        try:
            yield handle
        finally:
            self.close(handle)

    def describe(self, pid: int, handle) -> WindowsTarget:
        for capacity in (1024, 32768):
            image = ct.create_unicode_buffer(capacity)
            size = wt.DWORD(capacity)
            if self._image(handle, 0, image, ct.byref(size)):
                break
            error = ct.get_last_error()
            if error != 122 or capacity == 32768:  # ERROR_INSUFFICIENT_BUFFER
                raise ct.WinError(error)
        created, exited, kernel, user = (wt.FILETIME() for _ in range(4))
        if not self._times(
            handle, ct.byref(created), ct.byref(exited), ct.byref(kernel), ct.byref(user),
        ):
            raise ct.WinError(ct.get_last_error())
        self.check_alive(handle)
        instance = created.dwHighDateTime << 32 | created.dwLowDateTime
        return WindowsTarget(pid, ntpath.splitext(ntpath.basename(image.value))[0],
                             instance=instance, image_path=image.value)

    def check_alive(self, handle) -> None:
        if self.wait(handle, 0) != _WAIT_TIMEOUT:
            raise ProcessCaptureUnavailable("The selected Windows process exited.")

    def targets(self) -> list[WindowsTarget]:
        pids = (wt.DWORD * 1024)()
        used = wt.DWORD()
        while True:
            if not self._enumerate(pids, ct.sizeof(pids), ct.byref(used)):
                raise ct.WinError(ct.get_last_error())
            if used.value < ct.sizeof(pids):
                break
            pids = (wt.DWORD * (len(pids) * 2))()
        targets = []
        for pid in pids[:used.value // ct.sizeof(wt.DWORD)]:
            if pid == 0:
                continue
            try:
                with self.handle(pid) as handle:
                    targets.append(self.describe(pid, handle))
            except (OSError, ProcessCaptureUnavailable):
                continue
        return targets

    @contextmanager
    def pin(self, expected: DesktopTarget):
        with self.handle(expected.pid) as handle:
            if self.describe(expected.pid, handle) != expected:
                raise ProcessCaptureUnavailable("The selected Windows PID now identifies a different process.")
            # Keep the process object alive so its PID cannot be reused while
            # the async activation binds that numeric PID or capture drains.
            yield handle


class _WindowsBackend:
    @staticmethod
    def windows_build() -> int:
        return sys.getwindowsversion().build if sys.platform == "win32" else 0

    def load_comtypes(self) -> None:
        try:
            self._comtypes = import_module("comtypes")
        except ImportError as exc:
            raise ProcessCaptureUnavailable(
                'Install Windows process capture with pip install -e ".[windows-capture]".'
            ) from exc
        except Exception as exc:
            raise ProcessCaptureUnavailable("Could not initialize comtypes for Windows audio capture.") from exc

    @cached_property
    def _processes(self) -> _Processes:
        return _Processes()

    def list_targets(self) -> list[DesktopTarget]:
        if self.windows_build() < _MIN_BUILD:
            raise ProcessCaptureUnavailable("Windows Application Loopback requires build 20348 or newer.")
        return self._processes.targets()

    def open_capture(self, target: DesktopTarget, on_buffer: CaptureCallback) -> CaptureStream:
        return _WasapiStream(self._comtypes, self._processes, target, on_buffer)

    def open_system_loopback(self, on_buffer: CaptureCallback) -> CaptureStream:
        return _WasapiStream(self._comtypes, self._processes, None, on_buffer)

    @staticmethod
    def _sounddevice():
        try:
            return import_module("sounddevice")
        except (ImportError, OSError) as exc:
            raise CaptureUnavailable('Install playback support with pip install -e ".[desktop]".') from exc

    def playback_rate(self, device: str | int) -> float:
        return float(self._sounddevice().query_devices(device, "output")["default_samplerate"])

    def open_playback(self, device: str | int, rate: float, render: Callable):
        def callback(out, frames, time_info, status) -> None:
            render(out[:, 0])

        return _PlaybackStream(self._sounddevice().OutputStream(
            device=device, samplerate=rate, channels=1, dtype="float32", latency="low", callback=callback,
        ))


class _PlaybackStream:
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


class _ProcessLoopbackParams(ct.Structure):
    _fields_ = [("pid", wt.DWORD), ("mode", ct.c_int)]


class _ActivationParams(ct.Structure):
    _fields_ = [("type", ct.c_int), ("loopback", _ProcessLoopbackParams)]


class _Blob(ct.Structure):
    _fields_ = [("size", wt.ULONG), ("data", ct.c_void_p)]


class _PropVariant(ct.Structure):
    # VT_BLOB uses the natural x86/x64 BLOB alignment in the variant union.
    # The byte buffer is Python-owned and must never be passed to PropVariantClear.
    _fields_ = [("type", wt.USHORT), ("reserved", wt.USHORT * 3), ("blob", _Blob)]


class _WaveFormat(ct.Structure):
    _pack_ = 1
    _fields_ = [("tag", wt.WORD), ("channels", wt.WORD), ("rate", wt.DWORD),
                ("bytes_per_second", wt.DWORD), ("alignment", wt.WORD),
                ("bits", wt.WORD), ("extra", wt.WORD)]


class _Wasapi:
    def __init__(self, comtypes) -> None:
        IUnknown, GUID, STDMETHOD = comtypes.IUnknown, comtypes.GUID, comtypes.STDMETHOD
        hresult = ct.HRESULT
        pointer = ct.POINTER
        wave_ptr = pointer(_WaveFormat)
        uint_ptr = pointer(wt.UINT)
        unknown_ptr = pointer(pointer(IUnknown))

        class IActivateAudioInterfaceAsyncOperation(IUnknown):
            _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
            _methods_ = [STDMETHOD(hresult, "GetActivateResult", [pointer(hresult), unknown_ptr])]

        class IActivateAudioInterfaceCompletionHandler(IUnknown):
            _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
            # The callback only signals completion. Leave the borrowed operation
            # pointer untouched and retrieve the result on the owning MTA thread.
            _methods_ = [STDMETHOD(hresult, "ActivateCompleted", [ct.c_void_p])]

        class IAgileObject(IUnknown):
            _iid_ = GUID("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
            _methods_ = []

        class IAudioClient(IUnknown):
            _iid_ = GUID("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
            # Slots for unused methods are retained to match the WASAPI vtable.
            _methods_ = [
                STDMETHOD(hresult, "Initialize", [
                    ct.c_int, wt.DWORD, ct.c_int64, ct.c_int64, wave_ptr, pointer(GUID),
                ]),
                STDMETHOD(hresult, "GetBufferSize", []),
                STDMETHOD(hresult, "GetStreamLatency", []),
                STDMETHOD(hresult, "GetCurrentPadding", []),
                STDMETHOD(hresult, "IsFormatSupported", []),
                STDMETHOD(hresult, "GetMixFormat", [pointer(wave_ptr)]),
                STDMETHOD(hresult, "GetDevicePeriod", []),
                STDMETHOD(hresult, "Start", []),
                STDMETHOD(hresult, "Stop", []),
                STDMETHOD(hresult, "Reset", []),
                STDMETHOD(hresult, "SetEventHandle", [wt.HANDLE]),
                STDMETHOD(hresult, "GetService", [pointer(GUID), unknown_ptr]),
            ]

        class IAudioCaptureClient(IUnknown):
            _iid_ = GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
            _methods_ = [
                STDMETHOD(hresult, "GetBuffer", [
                    pointer(ct.c_void_p), uint_ptr, pointer(wt.DWORD),
                    pointer(ct.c_uint64), pointer(ct.c_uint64),
                ]),
                STDMETHOD(hresult, "ReleaseBuffer", [wt.UINT]),
                STDMETHOD(hresult, "GetNextPacketSize", [uint_ptr]),
            ]

        class IMMDevice(IUnknown):
            _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
            _methods_ = [STDMETHOD(hresult, "Activate", [pointer(GUID), wt.DWORD, ct.c_void_p, unknown_ptr])]

        class IMMDeviceEnumerator(IUnknown):
            _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
            _methods_ = [
                STDMETHOD(hresult, "EnumAudioEndpoints", []),
                STDMETHOD(hresult, "GetDefaultAudioEndpoint", [ct.c_int, ct.c_int, pointer(pointer(IMMDevice))]),
            ]

        class Completion(comtypes.COMObject):
            _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

            def __init__(self) -> None:
                super().__init__()
                self.completed = threading.Event()

            def ActivateCompleted(self, this, operation) -> int:
                self.completed.set()
                return 0

        self.audio_client, self.capture_client = IAudioClient, IAudioCaptureClient
        self.enumerator, self.device = IMMDeviceEnumerator, IMMDevice
        self.comtypes, self.completion = comtypes, Completion
        self.operation = IActivateAudioInterfaceAsyncOperation
        self.handler = IActivateAudioInterfaceCompletionHandler
        self._activate = _bind(
            ct.WinDLL("Mmdevapi", use_last_error=True), "ActivateAudioInterfaceAsync", hresult,
            wt.LPCWSTR, pointer(GUID), pointer(_PropVariant), pointer(self.handler),
            pointer(pointer(self.operation)),
        )
        self.free = _bind(ct.WinDLL("ole32"), "CoTaskMemFree", None, ct.c_void_p)

    def activate_process(self, pid: int):
        params = _ActivationParams(
            _AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK,
            _ProcessLoopbackParams(pid, _PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE),
        )
        variant = _PropVariant(_VT_BLOB, blob=_Blob(ct.sizeof(params), ct.addressof(params)))
        completion = self.completion()
        # COM owns a reference to the handler while activation is pending.
        # Keep the blob alive with it even when the wait times out.
        completion.activation_data = variant, params
        handler = completion.QueryInterface(self.handler)
        operation = ct.POINTER(self.operation)()
        self._activate(_VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, ct.byref(self.audio_client._iid_),
                       ct.byref(variant), handler, ct.byref(operation))
        if not completion.completed.wait(4.0):
            raise TimeoutError("Windows audio activation did not complete")
        result = ct.HRESULT()
        unknown = ct.POINTER(self.comtypes.IUnknown)()
        operation.GetActivateResult(ct.byref(result), ct.byref(unknown))
        if result.value < 0 or not unknown:
            raise OSError(f"Windows audio activation failed (HRESULT 0x{result.value & 0xffffffff:08x})")
        return unknown.QueryInterface(self.audio_client)

    def activate_system(self):
        comtypes = self.comtypes
        enumerator = comtypes.CoCreateInstance(
            comtypes.GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), self.enumerator,
            clsctx=comtypes.CLSCTX_INPROC_SERVER,
        )
        device = ct.POINTER(self.device)()
        enumerator.GetDefaultAudioEndpoint(0, 0, ct.byref(device))  # eRender, eConsole
        unknown = ct.POINTER(comtypes.IUnknown)()
        device.Activate(ct.byref(self.audio_client._iid_), comtypes.CLSCTX_INPROC_SERVER, None, ct.byref(unknown))
        return unknown.QueryInterface(self.audio_client)

    @contextmanager
    def capture_format(self, client, process: bool):
        if process:
            # The virtual process endpoint supports this PCM format via
            # AUTOCONVERTPCM. Unlike a render endpoint, it has no mix format.
            yield ct.pointer(_WaveFormat(1, 2, 44100, 176400, 4, 16, 0))
        else:
            mix = ct.POINTER(_WaveFormat)()
            client.GetMixFormat(ct.byref(mix))
            try:
                yield mix
            finally:
                self.free(mix)


def _sample_format(format_ptr) -> tuple[str, float]:
    fmt = format_ptr.contents
    tag = fmt.tag
    if tag == 0xFFFE and fmt.extra >= 22:  # WAVEFORMATEXTENSIBLE.SubFormat
        subtype = ct.string_at(ct.addressof(fmt) + 24, 16)
        if subtype[2:] == bytes.fromhex("000000001000800000aa00389b71"):
            tag = int.from_bytes(subtype[:2], "little")
    if fmt.channels == 0 or fmt.rate == 0 or fmt.alignment * 8 != fmt.channels * fmt.bits:
        raise OSError("Invalid WASAPI audio format")
    if tag == 3 and fmt.bits == 32:
        return "<f4", 1.0
    if tag == 1 and fmt.bits in (16, 32):
        return f"<i{fmt.bits // 8}", float(1 << (fmt.bits - 1))
    raise OSError("Unsupported WASAPI mix format")


@cache
def _wasapi_bindings(comtypes) -> _Wasapi:
    return _Wasapi(comtypes)


class _WasapiStream:
    def __init__(self, comtypes, processes: _Processes, target: DesktopTarget | None, on_buffer: CaptureCallback):
        self._comtypes = comtypes
        self._processes = processes
        self._target = target
        self._on_buffer = on_buffer
        self._ready = threading.Event()
        self._stopping = threading.Event()
        self._start_error: str | None = None
        self.capture_failed = False
        self._thread = threading.Thread(target=self._run, name="audio-use-wasapi", daemon=True)

    def start(self) -> None:
        self._thread.start()
        self._ready.wait()
        if self._start_error is not None:
            raise ProcessCaptureUnavailable(self._start_error)

    def stop(self) -> None:
        self._stopping.set()
        if self._thread.ident is not None:
            self._thread.join()

    def _run(self) -> None:
        try:
            # All endpoint creation, packet access and release use this MTA.
            self._comtypes.CoInitializeEx(self._comtypes.COINIT_MULTITHREADED)
            try:
                self._capture()
            except Exception as exc:
                # Release traceback locals while the apartment is still initialized.
                self._record_failure(exc)
            finally:
                self._comtypes.CoUninitialize()
        except Exception as exc:
            self._record_failure(exc)
        finally:
            self._ready.set()

    def _record_failure(self, exc: Exception) -> None:
        if self._ready.is_set():
            self.capture_failed = True
        else:
            self._start_error = str(exc) or type(exc).__name__

    def _capture(self) -> None:
        target, processes = self._target, self._processes
        with processes.pin(target) if target is not None else nullcontext(None) as process:
            wasapi = _wasapi_bindings(self._comtypes)
            client = wasapi.activate_process(target.pid) if target is not None else wasapi.activate_system()
            capture = unknown = None
            event = None
            started = False
            try:
                flags = _STREAMFLAGS_LOOPBACK | _STREAMFLAGS_EVENTCALLBACK
                if target is not None:
                    flags |= _STREAMFLAGS_AUTOCONVERTPCM
                with wasapi.capture_format(client, target is not None) as wave:
                    fmt = wave.contents
                    dtype, scale = _sample_format(wave)
                    rate, channels, alignment = fmt.rate, fmt.channels, fmt.alignment
                    client.Initialize(0, flags, 0, 0, wave, None)  # AUDCLNT_SHAREMODE_SHARED
                event = processes.create_event(None, False, False, None)
                if not event:
                    raise ct.WinError(ct.get_last_error())
                client.SetEventHandle(event)
                unknown = ct.POINTER(self._comtypes.IUnknown)()
                client.GetService(ct.byref(wasapi.capture_client._iid_), ct.byref(unknown))
                capture = unknown.QueryInterface(wasapi.capture_client)
                if process is not None:
                    processes.check_alive(process)
                client.Start()
                started = True
                if process is not None:
                    processes.check_alive(process)
                self._ready.set()
                while not self._stopping.is_set():
                    wait = processes.wait(event, 50)
                    if process is not None:
                        processes.check_alive(process)
                    if wait == 0:
                        self._drain(capture, process, rate, channels, alignment, dtype, scale)
                    elif wait != _WAIT_TIMEOUT:
                        raise ct.WinError(ct.get_last_error())
            finally:
                try:
                    if started:
                        client.Stop()
                finally:
                    # Drop comtypes pointers before closing the event and COM apartment.
                    capture = unknown = client = None
                    if event:
                        processes.close(event)

    def _drain(self, capture, process, rate, channels, alignment, dtype, scale) -> None:
        frames, flags = wt.UINT(), wt.DWORD()
        data, timestamp = ct.c_void_p(), ct.c_uint64()
        while not self._stopping.is_set():
            capture.GetNextPacketSize(ct.byref(frames))
            if not frames.value:
                return
            capture.GetBuffer(ct.byref(data), ct.byref(frames), ct.byref(flags), None, ct.byref(timestamp))
            if not frames.value:
                return
            try:
                count = min(frames.value, int(rate * QUEUE_LIMITS.queued_ms / 1000))
                skipped = frames.value - count
                now = time.monotonic()
                if timestamp.value and not flags.value & _BUFFERFLAGS_TIMESTAMP_ERROR:
                    # WASAPI timestamps the first packet frame in QPC units of
                    # 100 ns. Carry its age through the shared capture queue.
                    packet_age = max(0.0, (time.perf_counter_ns() // 100 - timestamp.value) / 10_000_000)
                    captured_at = min(now, now - packet_age + skipped / rate)
                else:
                    captured_at = now - count / rate
                if now - captured_at > QUEUE_LIMITS.age_ms / 1000:
                    continue
                if flags.value & _BUFFERFLAGS_SILENT:
                    samples = np.zeros((count, channels), dtype=np.float32)
                else:
                    offset = skipped * alignment
                    raw = ct.string_at(data.value + offset, count * alignment)
                    samples = np.frombuffer(raw, dtype=dtype).reshape(count, channels)
                    if scale != 1.0:
                        samples = samples.astype(np.float32) / scale
                if process is not None:
                    self._processes.check_alive(process)
                self._on_buffer(samples, rate, captured_at)
            finally:
                capture.ReleaseBuffer(frames.value)
