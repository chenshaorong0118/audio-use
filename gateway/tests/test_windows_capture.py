import asyncio
import ctypes as ct
import sys
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from endpoints.base import AudioEndpoint
from endpoints.windows_capture import (
    ProcessCaptureUnavailable, WindowsCaptureEndpoint, WindowsTarget, _ActivationParams, _Processes,
    _Wasapi, _WasapiStream, list_targets,
)
from gateway.tests.test_macos_capture import FakeBackend, FakeCapture, wait_until


WECHAT = WindowsTarget(10, "WeChat", instance=101, image_path=r"C:\Apps\WeChat\WeChat.exe")
RESTARTED = WindowsTarget(20, "WeChat", instance=102, image_path=WECHAT.image_path)
REUSED = WindowsTarget(10, "WeChat", instance=103, image_path=r"C:\Other\WeChat.exe")


class FakeWindowsBackend(FakeBackend):
    def __init__(self, build=20348):
        super().__init__()
        self.targets = [WECHAT]
        self.windows_build = Mock(return_value=build)
        self.activate_process = Mock(side_effect=super().open_capture)
        self.activate_system = Mock(side_effect=lambda callback: FakeCapture(None, callback))

    def open_capture(self, target, on_buffer):
        return self.activate_process(target, on_buffer)

    def open_system_loopback(self, on_buffer):
        return self.activate_system(on_buffer)


class WindowsCaptureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.backend = FakeWindowsBackend()
        self.on_pcm = AsyncMock()

    def endpoint(self, target="wechat", **kwargs):
        endpoint = WindowsCaptureEndpoint(target, on_pcm=self.on_pcm, backend=self.backend, **kwargs)
        endpoint.POLL_SECONDS = 0.015
        self.addAsyncCleanup(endpoint.stop)
        return endpoint

    def assert_isolated(self, *, endpoint=None, error=None):
        mode = endpoint.capture_mode if endpoint is not None else None
        self.assertTrue(mode == "process" or getattr(error, "code", None) == "process_capture_unavailable")
        self.assertEqual(self.backend.activate_system.call_count, 0)

    async def test_playback_index_zero_is_preserved(self):
        endpoint = self.endpoint(playback=0)
        await endpoint.start()
        self.assertEqual(endpoint.snapshot()["playback_device"], 0)
        self.assertTrue(endpoint.capabilities.playback)
        self.assertEqual(self.backend.playback.device, 0)
        for value in (None, ""):
            capture_only = self.endpoint(playback=value)
            self.assertIsNone(capture_only.snapshot()["playback_device"])
            self.assertFalse(capture_only.capabilities.playback)

    async def test_minimum_build_and_presets(self):
        self.backend.windows_build.return_value = 20347
        for consent in (False, True):
            with self.assertRaisesRegex(ProcessCaptureUnavailable, "20348") as failure:
                await self.endpoint(allow_system_loopback=consent).start()
            self.assert_isolated(error=failure.exception)
        self.backend.activate_process.assert_not_called()

        self.backend.windows_build.return_value = 20348
        self.backend.targets.append(WindowsTarget(30, "ms-teams", instance=2, image_path=r"C:\Teams.exe"))
        self.assertEqual(list_targets("wechat", backend=self.backend), [WECHAT])
        self.assertEqual([target.pid for target in list_targets("meeting", backend=self.backend)], [30])
        endpoint = self.endpoint(10)
        await endpoint.start()
        self.assertIsInstance(endpoint, AudioEndpoint)
        self.assert_isolated(endpoint=endpoint)
        self.assertTrue(endpoint.capabilities.capture)
        self.assertTrue(endpoint.capabilities.process_isolated)
        self.assertFalse(endpoint.capabilities.playback)
        self.assertFalse(endpoint.capabilities.hardware_hook)

    async def test_default_activation_failures_never_open_system_loopback(self):
        for mode in ("missing", "open", "start"):
            with self.subTest(mode=mode):
                self.backend.targets = [] if mode == "missing" else [WECHAT]
                stream = Mock()
                stream.start.side_effect = TimeoutError("Activation did not complete")
                self.backend.activate_process.side_effect = OSError("Activation HRESULT") if mode == "open" else None
                self.backend.activate_process.return_value = stream
                endpoint = self.endpoint()
                with self.assertRaises(ProcessCaptureUnavailable) as failure:
                    await endpoint.start()
                self.assert_isolated(error=failure.exception)
                self.assertFalse(endpoint.snapshot()["connected"])
                if mode == "start":
                    stream.stop.assert_called_once()

    async def test_default_recovery_failures_and_pid_reuse_never_open_system_loopback(self):
        endpoint = self.endpoint()
        await endpoint.start()
        old = self.backend.captures[0]
        endpoint.POLL_SECONDS = 30
        self.backend.targets = [REUSED]
        await endpoint._recover_capture(False)
        self.assertTrue(old.stopped)
        self.assertTrue(endpoint.capture_failed)
        self.assertEqual(endpoint.snapshot()["capture_error"]["code"], "process_capture_unavailable")
        self.assert_isolated(endpoint=endpoint)
        self.backend.activate_process.assert_called_once()

        self.backend.targets = [REUSED, RESTARTED]
        self.backend.activate_process.side_effect = OSError("Process reconnect failed")
        with self.assertRaises(ProcessCaptureUnavailable) as failure:
            await endpoint._recover_capture(False)
        self.assert_isolated(error=failure.exception)
        self.assertEqual(self.backend.activate_process.call_args.args[0], RESTARTED)
        self.assertEqual(endpoint.snapshot()["capture_error"]["code"], "process_capture_unavailable")
        old.emit(0.5)
        self.on_pcm.assert_not_awaited()

    async def test_wake_and_device_failure_preserve_default_privacy(self):
        for woke in (False, True):
            with self.subTest(woke=woke):
                backend = FakeWindowsBackend()
                self.backend = backend
                endpoint = self.endpoint()
                endpoint.POLL_SECONDS = 30
                await endpoint.start()
                old = backend.captures[0]
                old.capture_failed = not woke
                backend.activate_process.side_effect = OSError("Reactivation failed")
                with self.assertRaises(ProcessCaptureUnavailable) as failure:
                    await endpoint._recover_capture(woke)
                self.assertTrue(old.stopped)
                self.assert_isolated(error=failure.exception)
                self.assertEqual(endpoint.capture_mode, "process")

    async def test_explicit_consent_allows_system_capture_and_labels_capabilities(self):
        self.backend.activate_process.side_effect = OSError("Process unavailable")
        system_stream = FakeCapture(None, lambda _: None)

        def activate(callback):
            system_stream.on_buffer = callback
            return system_stream

        self.backend.activate_system.side_effect = activate
        endpoint = self.endpoint(playback="Virtual", allow_system_loopback=True)
        await endpoint.start()
        self.backend.activate_system.assert_called_once()
        self.assertEqual(endpoint.snapshot()["capture_mode"], "system_loopback")
        self.assertFalse(endpoint.capabilities.process_isolated)
        self.assertTrue(endpoint.capabilities.full_duplex)
        self.assertTrue(endpoint.capabilities.dtmf_inband)
        self.assertTrue(endpoint.capabilities.flush_ack)
        self.assertFalse(endpoint.capabilities.hardware_hook)
        system_stream.emit(0.5)
        await wait_until(lambda: self.on_pcm.await_count == 1)
        with self.assertRaises(TypeError):
            self.endpoint(allow_system_loopback="true")

    async def test_opt_in_does_not_widen_a_running_process_stream(self):
        endpoint = self.endpoint(allow_system_loopback=True)
        endpoint.POLL_SECONDS = 30
        await endpoint.start()
        self.assert_isolated(endpoint=endpoint)
        self.backend.activate_process.side_effect = OSError("Process unavailable")
        with self.assertRaises(ProcessCaptureUnavailable) as failure:
            await endpoint._recover_capture(True)
        self.assert_isolated(error=failure.exception)

    async def test_capture_queue_age_resampling_and_playback_flush(self):
        endpoint = self.endpoint(playback="Virtual")
        await endpoint.start()
        capture = self.backend.captures[0]
        clock = SimpleNamespace(monotonic=Mock(return_value=10.0), time=time.time)
        with patch("endpoints.native_desktop.time", clock):
            with patch("endpoints.native_desktop.StreamingResampler") as resampler:
                capture.emit(0.25, frames=7056, rate=44100)
                capture.emit(0.5, frames=882, rate=44100)
                self.assertEqual(endpoint._capture.queued_ms, 160)
                self.assertEqual(endpoint._capture.dropped_frames, 882)
                resampler.assert_not_called()
            await wait_until(lambda: self.on_pcm.await_count == 8)
            last_frame = np.frombuffer(self.on_pcm.await_args.args[0], dtype="<i2")
            self.assertEqual(last_frame[-1], 16384)
            capture.emit(0.75)
            self.assertTrue(endpoint.enqueue_playback(b"\x00\x40" * 320, epoch=0))
            clock.monotonic.return_value = 10.181
            await wait_until(lambda: endpoint._capture.queued_frames == 0)
            self.assertGreater(endpoint._playback.queued_frames, 0)
            clock.monotonic.return_value = 10.301
            out = np.ones(960, dtype=np.float32)
            self.backend.playback.render(out)
        self.assertEqual(self.on_pcm.await_count, 8)
        np.testing.assert_array_equal(out, 0)
        self.assertTrue(endpoint.enqueue_playback(b"\x00\x40" * 320, epoch=0))
        self.assertEqual(await endpoint.flush(1), "flush_completed")
        self.backend.playback.flush.assert_called_once()
        self.assertEqual(endpoint._playback.queued_frames, 0)
        self.assertFalse(endpoint.enqueue_playback(b"\x00\x40" * 320, epoch=0))

    async def test_playback_queue_preserves_burst_and_trims_only_above_260_ms(self):
        self.backend.playback_rate = Mock(return_value=16000)
        endpoint = self.endpoint(playback="Virtual")
        await endpoint.start()
        self.assertTrue(endpoint.enqueue_playback(b"\x00\x20" * 1440, epoch=0))
        self.assertTrue(endpoint.enqueue_playback(b"\x00\x40" * 2400, epoch=0))
        self.assertEqual(endpoint._playback.queued_ms, 240)
        self.assertEqual(endpoint._playback.dropped_frames, 0)
        self.assertTrue(endpoint.enqueue_playback(b"\x00\x60" * 640, epoch=0))
        self.assertEqual(endpoint._playback.queued_ms, 260)
        self.assertEqual(endpoint._playback.dropped_frames, 320)
        out = np.zeros(1120, dtype=np.float32)
        self.backend.playback.render(out)
        np.testing.assert_array_equal(out, 0.25)

    async def test_reconnect_resets_generation_and_clears_silence_warning(self):
        endpoint = self.endpoint()
        endpoint.SILENCE_FRAMES = 2
        await endpoint.start()
        old = self.backend.captures[0]
        with self.assertLogs("endpoints.native_desktop", level="WARNING") as logs:
            old.emit(0, frames=1920)
            await wait_until(lambda: endpoint.silence_warning)
        self.assertIn("Windows capture is all zero", logs.output[0])
        self.backend.targets = [REUSED, RESTARTED]
        await wait_until(lambda: endpoint.target == RESTARTED)
        capture_count = self.on_pcm.await_count
        old.emit(0.25)
        self.backend.captures[-1].emit(0.5)
        await wait_until(lambda: self.on_pcm.await_count == capture_count + 1)
        self.assertFalse(endpoint.silence_warning)
        self.assert_isolated(endpoint=endpoint)


class WindowsProcessIdentityTests(unittest.TestCase):
    def test_pid_is_rechecked_before_activation(self):
        processes = object.__new__(_Processes)
        handle = object()
        processes.handle = Mock(return_value=nullcontext(handle))
        for occupant in (REUSED, WindowsTarget(10, "WeChat", instance=555, image_path=WECHAT.image_path)):
            with self.subTest(occupant=occupant):
                processes.describe = Mock(return_value=occupant)
                with self.assertRaises(ProcessCaptureUnavailable) as failure, processes.pin(WECHAT):
                    self.fail("A reused PID must never reach activation")
                self.assertEqual(failure.exception.code, "process_capture_unavailable")
                processes.describe.assert_called_once_with(WECHAT.pid, handle)
        processes.describe.return_value = WECHAT
        with processes.pin(WECHAT) as pinned:
            self.assertIs(pinned, handle)


class WasapiActivationTests(unittest.TestCase):
    def test_failed_activation_releases_the_same_com_apartment(self):
        calls = []
        controller_thread = threading.get_ident()

        def record(action):
            calls.append((action, threading.get_ident()))

        def fail_activation():
            record("activate")
            raise OSError("Activation HRESULT")

        comtypes = SimpleNamespace(
            COINIT_MULTITHREADED=0,
            CoInitializeEx=Mock(side_effect=lambda _: record("initialize")),
            CoUninitialize=Mock(side_effect=lambda: record("uninitialize")),
        )
        stream = _WasapiStream(comtypes, Mock(), WECHAT, Mock())
        self.addCleanup(stream.stop)
        with patch.object(stream, "_capture", side_effect=fail_activation):
            with self.assertRaisesRegex(ProcessCaptureUnavailable, "Activation HRESULT"):
                stream.start()
        thread_ids = {thread for _, thread in calls}
        self.assertEqual([action for action, _ in calls], ["initialize", "activate", "uninitialize"])
        self.assertEqual(len(thread_ids), 1)
        self.assertNotIn(controller_thread, thread_ids)
        comtypes.CoInitializeEx.assert_called_once_with(comtypes.COINIT_MULTITHREADED)

    def test_activation_uses_process_device_and_include_target_tree_blob(self):
        class Interface(ct.Structure):
            _fields_ = [("placeholder", ct.c_ubyte)]

        pointer = ct.POINTER(Interface)
        unknown = Interface()
        handler = object()
        completion = SimpleNamespace(completed=threading.Event(), QueryInterface=Mock(return_value=handler))
        wasapi = object.__new__(_Wasapi)
        wasapi.audio_client = SimpleNamespace(_iid_=ct.c_ubyte())
        wasapi.comtypes = SimpleNamespace(IUnknown=Interface)
        wasapi.completion = Mock(return_value=completion)
        wasapi.handler = object()
        wasapi.operation = Interface
        activated_client = object()

        def activate(device, iid, variant_ref, supplied_handler, operation):
            self.assertEqual(device, r"VAD\Process_Loopback")
            self.assertIs(iid._obj, wasapi.audio_client._iid_)
            variant = variant_ref._obj
            self.assertEqual(variant.type, 65)  # VT_BLOB
            self.assertEqual(variant.blob.size, ct.sizeof(_ActivationParams))
            params = ct.cast(variant.blob.data, ct.POINTER(_ActivationParams)).contents
            self.assertEqual((params.type, params.loopback.pid, params.loopback.mode), (1, WECHAT.pid, 0))
            self.assertIs(supplied_handler, handler)
            completion.completed.set()

        def get_result(result, output):
            result._obj.value = 0
            ct.cast(output, ct.POINTER(pointer))[0] = ct.pointer(unknown)

        wasapi._activate = Mock(side_effect=activate)
        with patch.object(ct, "HRESULT", getattr(ct, "HRESULT", ct.c_int32), create=True), patch.object(
            pointer, "GetActivateResult", side_effect=get_result, create=True,
        ), patch.object(pointer, "QueryInterface", return_value=activated_client, create=True) as query:
            self.assertIs(wasapi.activate_process(WECHAT.pid), activated_client)
            query.assert_called_once_with(wasapi.audio_client)
        wasapi._activate.assert_called_once()
