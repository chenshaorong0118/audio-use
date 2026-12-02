import asyncio
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from endpoints.base import AudioEndpoint
from endpoints.macos_capture import MacOSCaptureEndpoint, _CatapBackend, list_targets
from endpoints.native_desktop import AmbiguousTarget, CaptureUnavailable, DesktopTarget, TargetNotFound


class FakeCapture:
    def __init__(self, target, on_buffer):
        self.target = target
        self.on_buffer = on_buffer
        self.capture_failed = False
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def emit(self, level, frames=960, rate=48000):
        self.on_buffer(np.full(frames, level, dtype=np.float32), rate)


class FakeBackend:
    def __init__(self):
        self.targets = [DesktopTarget(1, "WeChat", "com.tencent.xinWeChat", 101)]
        self.captures = []
        self.playback = Mock()

    def list_targets(self):
        return list(self.targets)

    def open_capture(self, target, on_buffer):
        stream = FakeCapture(target, on_buffer)
        self.captures.append(stream)
        return stream

    def playback_rate(self, device):
        return 48000

    def open_playback(self, device, rate, render):
        self.playback.device = device
        self.playback.rate = rate
        self.playback.render = render
        return self.playback


async def wait_until(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.005)
    await asyncio.wait_for(poll(), timeout=2)


class MacOSCaptureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.on_pcm = AsyncMock()

    async def endpoint(self, target="wechat", playback=None):
        endpoint = MacOSCaptureEndpoint(target, on_pcm=self.on_pcm, backend=self.backend, playback=playback)
        endpoint.POLL_SECONDS = 0.015
        self.addAsyncCleanup(endpoint.stop)
        await endpoint.start()
        return endpoint

    async def test_enumeration_and_ambiguous_preset(self):
        self.backend.targets += [DesktopTarget(14, "Weixin"), DesktopTarget(2, "FaceTime"),
                                 DesktopTarget(3, "zoom.us")]
        self.assertEqual([target.pid for target in list_targets("wechat", backend=self.backend)], [1, 14])
        self.assertEqual([target.pid for target in list_targets("phone", backend=self.backend)], [2])
        self.assertEqual([target.pid for target in list_targets("meeting", backend=self.backend)], [3])
        with self.assertRaises(AmbiguousTarget):
            await self.endpoint()
        with self.assertRaises(TargetNotFound):
            await self.endpoint(154)
        with self.assertRaises(ValueError):
            list_targets("missing", backend=self.backend)
        endpoint = await self.endpoint(14)
        self.assertIsInstance(endpoint, AudioEndpoint)
        self.assertEqual(endpoint.target.pid, 14)
        self.assertTrue(endpoint.capabilities.process_isolated)
        self.assertTrue(endpoint.capabilities.capture)
        self.assertFalse(endpoint.capabilities.playback)
        self.assertFalse(endpoint.capabilities.hardware_hook)

    async def test_callback_only_copies_bounded_latest_samples(self):
        endpoint = await self.endpoint()
        stream = self.backend.captures[0]
        raw = np.full(960, 0.5, dtype=np.float32)
        with patch("endpoints.native_desktop.StreamingResampler") as resampler:
            stream.emit(0.25, 7680)
            stream.on_buffer(raw, 48000)
            raw.fill(0)
            resampler.assert_not_called()
            self.on_pcm.assert_not_awaited()
            self.assertFalse(stream.stopped)
            self.assertEqual(endpoint._capture.queued_ms, 160)
            self.assertEqual(endpoint._capture.dropped_frames, 960)
        await wait_until(lambda: self.on_pcm.await_count == 8)
        first = np.frombuffer(self.on_pcm.await_args_list[0].args[0], dtype="<i2")
        last = np.frombuffer(self.on_pcm.await_args_list[-1].args[0], dtype="<i2")
        self.assertEqual(len(first), 320)
        np.testing.assert_array_equal(first, 8192)
        np.testing.assert_array_equal(last, 16384)

    async def test_expired_capture_and_playback_are_discarded(self):
        endpoint = await self.endpoint(playback="Virtual")
        clock = SimpleNamespace(monotonic=Mock(return_value=10.0), time=time.time)
        with patch("endpoints.native_desktop.time", clock):
            self.backend.captures[0].emit(0.5)
            endpoint.enqueue_playback(b"\x00\x40" * 320, epoch=0)
            clock.monotonic.return_value = 10.181
            await wait_until(lambda: endpoint._capture.queued_frames == 0)
            out = np.ones(960, dtype=np.float32)
            self.backend.playback.render(out)
        self.on_pcm.assert_not_awaited()
        np.testing.assert_array_equal(out, 0)

    async def test_native_rate_stereo_and_silence_warning_keep_stream_running(self):
        endpoint = await self.endpoint()
        endpoint.SILENCE_FRAMES = 2
        stream = self.backend.captures[0]
        stream.emit(0, frames=1764, rate=44100)
        with self.assertLogs("endpoints.native_desktop", level="WARNING") as warnings:
            await wait_until(lambda: endpoint.silence_warning)
        self.assertIn("system audio capture permission", warnings.output[0])
        self.assertEqual(self.on_pcm.await_count, 2)
        stereo = np.tile(np.array([0.25, 0.75], dtype=np.float32), (882, 1))
        await asyncio.to_thread(stream.on_buffer, stereo, 44100)
        await wait_until(lambda: self.on_pcm.await_count == 3)
        frame = self.on_pcm.await_args.args[0]
        self.assertEqual(len(frame), 640)
        self.assertEqual(int(np.frombuffer(frame, dtype="<i2")[-1]), 16384)
        self.assertFalse(stream.stopped)
        self.assertFalse(endpoint.silence_warning)

    async def test_restart_failure_and_wake_replace_only_capture(self):
        wall = Mock(side_effect=time.time)
        clock = SimpleNamespace(monotonic=time.monotonic, time=wall)
        with patch("endpoints.native_desktop.time", clock):
            endpoint = await self.endpoint(playback=0)
            old = self.backend.captures[0]
            identity = endpoint.endpoint_id
            self.backend.targets = []
            await wait_until(lambda: old.stopped and endpoint.capture_failed)
            self.backend.targets = [DesktopTarget(42, "WeChat", "com.tencent.xinWeChat", 200)]
            await wait_until(lambda: endpoint.target.pid == 42 and not endpoint.capture_failed)
            restarted = self.backend.captures[-1]
            old.emit(0.25)
            restarted.emit(0.75)
            await wait_until(lambda: self.on_pcm.await_count == 1)
            np.testing.assert_array_equal(np.frombuffer(self.on_pcm.await_args.args[0], dtype="<i2"), 24576)
            restarted.capture_failed = True
            await wait_until(lambda: len(self.backend.captures) == 3 and self.backend.captures[-1].started)
            wall.side_effect = lambda: time.time() + 20
            await wait_until(lambda: len(self.backend.captures) == 4 and self.backend.captures[-1].started)
            self.assertEqual(endpoint.endpoint_id, identity)
            self.assertTrue(endpoint.capabilities.full_duplex)
            self.assertTrue(endpoint.capabilities.dtmf_inband)
            self.assertTrue(endpoint.capabilities.flush_ack)
            self.backend.playback.start.assert_called_once()
            self.backend.playback.stop.assert_not_called()
            await endpoint.stop()
        self.assertTrue(all(stream.stopped for stream in self.backend.captures))
        self.backend.playback.stop.assert_called_once()

    async def test_playback_flush_clears_queue_and_resampling_history(self):
        endpoint = await self.endpoint(playback="Virtual")
        pcm = b"\x00\x40" * 320
        self.assertTrue(endpoint.enqueue_playback(pcm, epoch=0))
        self.assertEqual(self.backend.playback.rate, 48000)
        self.assertGreater(endpoint._playback.queued_frames, 0)
        self.assertEqual(await endpoint.flush(1), "flush_completed")
        self.backend.playback.flush.assert_called_once()
        self.assertFalse(endpoint.enqueue_playback(pcm, epoch=0))
        out = np.ones(960, dtype=np.float32)
        self.backend.playback.render(out)
        np.testing.assert_array_equal(out, 0)
        self.assertTrue(endpoint.enqueue_playback(bytes(640), epoch=1))
        self.backend.playback.render(out)
        np.testing.assert_array_equal(out, 0)
        self.backend.playback.flush.side_effect = OSError("output lost")
        with self.assertLogs("endpoints.native_desktop", level="ERROR"):
            self.assertEqual(await endpoint.flush(2), "outcome_unknown")

    async def test_partial_start_releases_streams(self):
        with patch.object(FakeCapture, "start", side_effect=OSError("capture unavailable")):
            with self.assertRaises(OSError):
                await self.endpoint(playback="Virtual")
        self.assertTrue(self.backend.captures[0].stopped)
        self.backend.playback.stop.assert_called_once()

    async def test_catap_adapter_passes_audio_process_and_bounds_pending_callbacks(self):
        process = SimpleNamespace(pid=55, name="WeChat", bundle_id="com.tencent.xinWeChat", object_id=12)
        session = Mock(capture_failed=False)
        catap = Mock()
        catap.list_audio_processes.return_value = [process]
        catap.record_process.return_value = session
        endpoint = MacOSCaptureEndpoint("wechat", on_pcm=self.on_pcm, backend=_CatapBackend(catap))
        self.addAsyncCleanup(endpoint.stop)
        await endpoint.start()
        args, kwargs = catap.record_process.call_args
        self.assertIs(args[0], process)
        self.assertEqual(kwargs["max_pending_buffers"], 4)
        session.start.assert_called_once()
        kwargs["on_buffer"](SimpleNamespace(data=np.ones(960, dtype=np.float32).tobytes(),
                                            sample_rate=48000, channels=1))
        session.stop.assert_not_called()
        await wait_until(lambda: self.on_pcm.await_count == 1)
        await endpoint.stop()
        session.stop.assert_called_once()

    def test_catap_is_lazy_and_has_platform_version_gate(self):
        with patch("endpoints.macos_capture.sys.platform", "win32"), patch(
            "endpoints.macos_capture.import_module",
        ) as load:
            MacOSCaptureEndpoint("wechat", on_pcm=self.on_pcm)
            with self.assertRaises(CaptureUnavailable):
                list_targets()
            load.assert_not_called()
        with patch("endpoints.macos_capture.sys.platform", "darwin"), patch(
            "endpoints.macos_capture.platform.mac_ver", return_value=("14.1.9", (), ""),
        ), patch("endpoints.macos_capture.import_module") as load:
            with self.assertRaises(CaptureUnavailable):
                list_targets()
            load.assert_not_called()
