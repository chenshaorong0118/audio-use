import asyncio
import sys
import time
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from endpoints.base import AudioEndpoint
from endpoints.macos_capture import MacOSCaptureEndpoint, _CatapBackend, _CatapStream, list_targets
from endpoints.native_desktop import AmbiguousTarget, CaptureUnavailable, DesktopTarget, TargetNotFound


# Mirror catap 0.6.1's public shapes without requiring macOS or catap in CI.
@dataclass(frozen=True, slots=True, kw_only=True)
class CatapAudioStreamFormat:
    sample_rate: float
    num_channels: int
    bits_per_sample: int
    sample_type: str
    format_id: str = "lpcm"


@dataclass(frozen=True, slots=True, kw_only=True)
class CatapAudioBuffer:
    data: bytes
    frame_count: int
    format: CatapAudioStreamFormat


@dataclass
class CatapAudioProcess:
    audio_object_id: int
    pid: int
    bundle_id: str | None
    name: str
    is_outputting: bool
    is_running: bool = False
    is_inputting: bool = False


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

    async def test_capture_rms_tracks_signal_silence_and_expires(self):
        endpoint = await self.endpoint()
        self.assertEqual(endpoint.capture_rms, 0)
        self.backend.captures[0].emit(0.25)
        await wait_until(lambda: self.on_pcm.await_count == 1)
        self.assertEqual(endpoint.capture_rms, 8192)
        self.assertEqual(endpoint.snapshot()["capture_rms"], 8192)
        with patch("endpoints.native_desktop.time", SimpleNamespace(
            monotonic=lambda: endpoint._last_capture_at + 2.01,
        )):
            self.assertEqual(endpoint.capture_rms, 0)
        self.backend.captures[0].emit(0)
        await wait_until(lambda: self.on_pcm.await_count == 2)
        self.assertEqual(endpoint.capture_rms, 0)
        await endpoint.stop()
        self.assertEqual(endpoint.capture_rms, 0)

    async def test_update_targets_preserves_muting_playback_and_skips_same_set(self):
        original = self.backend.open_capture
        self.backend.open_capture = Mock(side_effect=lambda target, on_buffer, **kw: original(target, on_buffer))
        first = self.backend.targets[0]
        second = DesktopTarget(2, "AudioService", instance=102)
        self.backend.targets.append(second)
        endpoint = MacOSCaptureEndpoint(first, targets=[first], mute=True, playback="Virtual",
                                        on_pcm=self.on_pcm, backend=self.backend)
        self.addAsyncCleanup(endpoint.stop)
        self.assertFalse(await endpoint.update_targets([second]))
        await endpoint.start()
        playback = endpoint._playback_stream
        capture = self.backend.captures[0]
        self.assertEqual(endpoint.capture_targets, (first,))
        self.assertFalse(await endpoint.update_targets([first]))
        self.assertFalse(await endpoint.update_targets([]))
        self.assertTrue(await endpoint.update_targets([first, second]))
        self.assertTrue(capture.stopped)
        self.backend.open_capture.assert_called_with(first, unittest.mock.ANY, mute=True, extra_targets=(second,))
        self.assertIs(endpoint._playback_stream, playback)
        playback.stop.assert_not_called()
        playback.flush.assert_not_called()
        self.assertTrue(endpoint.enqueue_playback(b"\x00\x20" * 320, epoch=0))
        self.assertEqual(endpoint.snapshot()["capture_targets"], [first.snapshot(), second.snapshot()])
        self.assertEqual(endpoint.snapshot()["target"], first.snapshot())
        self.assertFalse(await endpoint.update_targets([second, first]))
        self.assertEqual(len(self.backend.captures), 2)
        replacement = DesktopTarget(2, "AudioService", instance=103)
        self.assertTrue(await endpoint.update_targets([replacement]))
        self.assertEqual(endpoint.capture_targets, (replacement,))
        self.backend.open_capture.assert_called_with(replacement, unittest.mock.ANY, mute=True, extra_targets=())
        self.assertIs(endpoint._playback_stream, playback)
        capture.emit(0.5)  # Late callbacks from the closed tap must be ignored.
        self.backend.captures[-1].emit(0.25)
        await wait_until(lambda: self.on_pcm.await_count == 1)
        self.assertEqual(endpoint.capture_rms, 8192)
        await endpoint.stop()
        playback.stop.assert_called_once()
        self.assertFalse(await endpoint.update_targets([first]))

    async def test_single_target_recovery_updates_capture_targets(self):
        endpoint = await self.endpoint()
        replacement = DesktopTarget(2, "WeChat", "com.tencent.xinWeChat", 102)
        self.backend.targets = [replacement]
        async with endpoint._lifecycle:
            await endpoint._recover_capture(False)
        self.assertEqual(endpoint.capture_targets, (replacement,))
        self.assertEqual(endpoint.snapshot()["capture_targets"], [replacement.snapshot()])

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
            self.assertGreater(endpoint._playback.queued_frames, 0)
            clock.monotonic.return_value = 10.301
            out = np.ones(960, dtype=np.float32)
            self.backend.playback.render(out)
        self.on_pcm.assert_not_awaited()
        np.testing.assert_array_equal(out, 0)

    async def test_playback_keeps_opening_audio_through_pacer_burst_and_jitter(self):
        endpoint = await self.endpoint(playback="Virtual")
        clock = SimpleNamespace(monotonic=Mock(return_value=10.0), time=time.time)
        with patch("endpoints.native_desktop.time", clock):
            # 90 ms pacer burst followed by 150 ms queued during CoreAudio jitter.
            self.assertTrue(endpoint.enqueue_playback(b"\x00\x20" * 1440, epoch=0))
            for _ in range(5):
                self.assertTrue(endpoint.enqueue_playback(b"\x00\x40" * 480, epoch=0))
            self.assertEqual(endpoint._playback.dropped_frames, 0)
            self.assertAlmostEqual(endpoint._playback.queued_ms, 240, delta=0.1)
            clock.monotonic.return_value = 10.299
            out = np.zeros(960, dtype=np.float32)
            self.backend.playback.render(out)
        np.testing.assert_array_equal(out, 0.25)

    async def test_playback_single_chunk_retains_up_to_260_ms(self):
        with patch.object(self.backend, "playback_rate", return_value=16000):
            endpoint = await self.endpoint(playback="Virtual")
        for duration_ms in (240, 260, 300):
            with self.subTest(duration_ms=duration_ms):
                await endpoint.flush(0)
                samples = np.arange(duration_ms * 16, dtype="<i2")
                self.assertTrue(endpoint.enqueue_playback(samples.tobytes(), epoch=0))
                retained = samples[-4160:]
                self.assertEqual(endpoint._playback.queued_frames, len(retained))
                out = np.zeros(len(retained), dtype=np.float32)
                self.backend.playback.render(out)
                np.testing.assert_array_equal(out, retained.astype(np.float32) / 32768)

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
        session = Mock(spec=["start", "stop", "capture_failed"], capture_failed=False)
        catap = Mock()
        catap.list_audio_processes.return_value = [process]
        catap.record_process.return_value = session
        endpoint = MacOSCaptureEndpoint("wechat", on_pcm=self.on_pcm, backend=_CatapBackend(catap))
        self.addAsyncCleanup(endpoint.stop)
        await endpoint.start()
        args, kwargs = catap.record_process.call_args
        self.assertIs(args[0], process)
        self.assertEqual(kwargs["max_pending_buffers"], 64)
        self.assertNotIn("mute", kwargs)
        self.assertEqual(endpoint.target.instance, 12)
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


class CatapAdapterTests(unittest.TestCase):
    def setUp(self):
        self.process = CatapAudioProcess(
            audio_object_id=12, pid=55, bundle_id="com.tencent.xinWeChat", name="WeChat",
            is_outputting=True,
        )
        self.session = Mock(capture_failed=False)
        self.catap = Mock()
        self.catap.list_audio_processes.return_value = [self.process]
        self.catap.record_process.return_value = self.session
        self.backend = _CatapBackend(self.catap)
        self.target = self.backend.list_targets()[0]
        self.on_buffer = Mock()
        self.stream = self.backend.open_capture(self.target, self.on_buffer)
        self.accept_buffer = self.catap.record_process.call_args.kwargs["on_buffer"]

    def test_audio_process_uses_audio_object_id_and_preserves_handle(self):
        self.assertEqual(self.target.instance, 12)
        self.assertIs(self.target.handle, self.process)
        self.catap.record_process.assert_called_once_with(
            self.process, on_buffer=self.accept_buffer, max_pending_buffers=64,
        )
        self.process.object_id = 99
        self.assertEqual(self.backend.list_targets()[0].instance, 12)

    def test_audio_process_object_id_is_optional(self):
        self.catap.list_audio_processes.return_value = [
            SimpleNamespace(pid=55, name="WeChat", bundle_id=None),
        ]
        self.assertIsNone(self.backend.list_targets()[0].instance)

    def test_stereo_pcm_bytes_decode_to_float32_frames(self):
        cases = [
            ("float", 32, np.float32, [-1, -0.5, 0.25, 1], [-1, -0.5, 0.25, 1]),
            ("float", 64, np.float64, [-1, -0.5, 0.25, 1], [-1, -0.5, 0.25, 1]),
            ("signed_integer", 16, np.int16, [-32768, -16384, 8192, 32767],
             [-1, -0.5, 0.25, 32767 / 32768]),
            ("signed_integer", 32, np.int32, [-2147483648, -1073741824, 536870912, 2147483647],
             [-1, -0.5, 0.25, 2147483647 / 2147483648]),
        ]
        for sample_type, bits, dtype, values, expected in cases:
            with self.subTest(sample_type=sample_type, bits=bits):
                self.on_buffer.reset_mock()
                buffer = CatapAudioBuffer(
                    data=np.array(values, dtype=dtype).tobytes(), frame_count=2,
                    format=CatapAudioStreamFormat(
                        sample_rate=44100, num_channels=2, bits_per_sample=bits, sample_type=sample_type,
                    ),
                )
                self.accept_buffer(buffer)
                self.on_buffer.assert_called_once()
                samples, rate = self.on_buffer.call_args.args
                self.assertEqual(rate, 44100)
                self.assertEqual(samples.shape, (2, 2))
                self.assertEqual(samples.dtype, np.dtype(np.float32))
                np.testing.assert_array_equal(samples, np.array(expected, dtype=np.float32).reshape(2, 2))
                self.assertTrue(np.all((-1 <= samples) & (samples <= 1)))

    def test_float_pcm_is_clipped_to_unit_range(self):
        for bits, dtype in ((32, np.float32), (64, np.float64)):
            with self.subTest(bits=bits):
                self.accept_buffer(CatapAudioBuffer(
                    data=np.array([-1.5, 1.5], dtype=dtype).tobytes(), frame_count=1,
                    format=CatapAudioStreamFormat(
                        sample_rate=48000, num_channels=2, bits_per_sample=bits, sample_type="float",
                    ),
                ))
                np.testing.assert_array_equal(self.on_buffer.call_args.args[0], [[-1, 1]])

    def test_format_metadata_takes_precedence_over_legacy_fields(self):
        self.accept_buffer(SimpleNamespace(
            data=np.array([0.25, 0.75], dtype=np.float32).tobytes(), sample_rate=16000, channels=1,
            format=CatapAudioStreamFormat(
                sample_rate=48000, num_channels=2, bits_per_sample=32, sample_type="float",
            ),
        ))
        samples, rate = self.on_buffer.call_args.args
        self.assertEqual(rate, 48000)
        np.testing.assert_array_equal(samples, [[0.25, 0.75]])

    def test_legacy_buffers_without_format_keep_working(self):
        values = np.array([0.25, 0.75, -0.25, -0.75], dtype=np.float32)
        cases = [
            SimpleNamespace(samples=values, sample_rate=48000, channels=2),
            SimpleNamespace(data=values, sample_rate=48000, channels=2),
            SimpleNamespace(data=values.tobytes(), sample_rate=48000, channels=2),
            SimpleNamespace(data=bytearray(values.tobytes()), sample_rate=48000, channels=2),
            SimpleNamespace(data=memoryview(values), sample_rate=48000, channels=2),
            SimpleNamespace(data=values.tobytes(), sample_rate=48000),
        ]
        for buffer in cases:
            with self.subTest(buffer=buffer):
                self.accept_buffer(buffer)
                samples, rate = self.on_buffer.call_args.args
                self.assertEqual(rate, 48000)
                np.testing.assert_array_equal(samples, values.reshape(-1, getattr(buffer, "channels", 1)))
        np.testing.assert_array_equal(values, [0.25, 0.75, -0.25, -0.75])

    def test_only_reshape_complete_frames_with_positive_channels(self):
        for channels in (0, -1, 2):
            with self.subTest(channels=channels):
                self.accept_buffer(SimpleNamespace(
                    samples=np.array([0.25, 0.5, 0.75], dtype=np.float32), sample_rate=48000,
                    channels=channels,
                ))
                self.assertEqual(self.on_buffer.call_args.args[0].shape, (3,))
        stereo = np.array([[0.25, 0.75]], dtype=np.float32)
        self.accept_buffer(SimpleNamespace(samples=stereo, sample_rate=48000, channels=2))
        np.testing.assert_array_equal(self.on_buffer.call_args.args[0], stereo)

    def test_unsupported_pcm_format_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unsupported catap PCM format"):
            self.accept_buffer(CatapAudioBuffer(
                data=bytes(6), frame_count=1,
                format=CatapAudioStreamFormat(
                    sample_rate=48000, num_channels=2, bits_per_sample=24, sample_type="signed_integer",
                ),
            ))
        self.on_buffer.assert_not_called()

    def test_stop_uses_idempotent_close_when_available(self):
        self.stream.start()
        self.stream.stop()
        self.stream.stop()
        self.session.start.assert_called_once_with()
        self.assertEqual(self.session.close.call_count, 2)
        self.session.stop.assert_not_called()

    def test_stop_falls_back_to_stop_for_legacy_sessions(self):
        session = SimpleNamespace(start=Mock(), stop=Mock())
        stream = _CatapStream(session)
        stream.start()
        stream.stop()
        session.start.assert_called_once_with()
        session.stop.assert_called_once_with()


class CatapCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_multi_target_and_mute_forwarding_and_cleanup(self):
        for multiple in (False, True):
            for mute in (False, True):
                with self.subTest(multiple=multiple, mute=mute):
                    session = Mock(capture_failed=False)
                    module = SimpleNamespace(record_process=Mock(return_value=session),
                                             record_processes=Mock(return_value=session))
                    targets = [DesktopTarget(1, "audio", handle="one")]
                    if multiple:
                        targets.append(DesktopTarget(2, "audio", handle="two"))
                    endpoint = MacOSCaptureEndpoint(targets[0], on_pcm=AsyncMock(), mute=mute,
                                                    targets=targets, backend=_CatapBackend(module))
                    await endpoint.start()
                    record = module.record_processes if multiple else module.record_process
                    self.assertEqual(record.call_args.args, (["one", "two"],) if multiple else ("one",))
                    self.assertEqual(record.call_args.kwargs["max_pending_buffers"], 64)
                    self.assertEqual(record.call_args.kwargs.get("mute", False), mute)
                    if not mute:
                        self.assertNotIn("mute", record.call_args.kwargs)
                    await endpoint.stop()
                    await endpoint.stop()
                    session.close.assert_called_once()

    async def test_mute_unsupported_fails_closed_and_releases_playback(self):
        for multiple in (False, True):
            for failure in ("signature", "runtime"):
                def old_record(handle, *, on_buffer, max_pending_buffers):
                    self.fail("Legacy function must reject mute before opening a tap")
                record = old_record if failure == "signature" else Mock(side_effect=TypeError("mute unsupported"))
                backend = _CatapBackend(SimpleNamespace(record_process=record, record_processes=record))
                playback = Mock()
                backend.playback_rate = Mock(return_value=16000)
                backend.open_playback = Mock(return_value=playback)
                targets = [DesktopTarget(1, "audio", handle="one"), DesktopTarget(2, "audio", handle="two")]
                endpoint = MacOSCaptureEndpoint(targets[0], on_pcm=AsyncMock(), mute=True,
                                                targets=targets if multiple else targets[:1], playback=0, backend=backend)
                with self.subTest(multiple=multiple, failure=failure), self.assertRaisesRegex(CaptureUnavailable, "CATapMuted"):
                    await endpoint.start()
                await endpoint.stop()
                playback.stop.assert_called_once()

    async def test_multi_target_requires_record_processes(self):
        module = SimpleNamespace(record_process=Mock())
        targets = [DesktopTarget(1, "a"), DesktopTarget(2, "b")]
        endpoint = MacOSCaptureEndpoint(targets[0], on_pcm=AsyncMock(), targets=targets, backend=_CatapBackend(module))
        with self.assertRaisesRegex(CaptureUnavailable, "record_processes"):
            await endpoint.start()
        module.record_process.assert_not_called()
        await endpoint.stop()

    async def test_cancelled_multi_mute_start_closes_late_tap(self):
        import threading
        entered, release = threading.Event(), threading.Event()
        def start():
            entered.set()
            release.wait(2)
        session = Mock(start=Mock(side_effect=start), capture_failed=False)
        targets = [DesktopTarget(1, "a"), DesktopTarget(2, "b")]
        module = SimpleNamespace(record_process=Mock(), record_processes=Mock(return_value=session))
        endpoint = MacOSCaptureEndpoint(targets[0], on_pcm=AsyncMock(), targets=targets, mute=True, backend=_CatapBackend(module))
        task = asyncio.create_task(endpoint.start())
        try:
            await wait_until(entered.is_set)
            task.cancel()
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await endpoint.stop()
        session.close.assert_called_once()

    async def test_multi_mute_partial_start_closes_tap_and_playback(self):
        session = Mock(start=Mock(side_effect=OSError("tap start failed")), capture_failed=False)
        module = SimpleNamespace(record_process=Mock(), record_processes=Mock(return_value=session))
        backend = _CatapBackend(module)
        playback = Mock()
        backend.playback_rate = Mock(return_value=16000)
        backend.open_playback = Mock(return_value=playback)
        targets = [DesktopTarget(1, "a"), DesktopTarget(2, "b")]
        endpoint = MacOSCaptureEndpoint(targets[0], targets=targets, mute=True, playback=0,
                                        on_pcm=AsyncMock(), backend=backend)
        with self.assertRaisesRegex(OSError, "tap start failed"):
            await endpoint.start()
        await endpoint.stop()
        session.close.assert_called_once()
        playback.stop.assert_called_once()

    async def test_multi_recovery_does_not_reuse_missing_peer_handle(self):
        session = Mock(capture_failed=False)
        targets = [DesktopTarget(1, "a", handle="one"), DesktopTarget(2, "b", handle="two")]
        module = SimpleNamespace(record_process=Mock(), record_processes=Mock(return_value=session))
        backend = _CatapBackend(module)
        backend.list_targets = Mock(return_value=targets)
        endpoint = MacOSCaptureEndpoint(targets[0], targets=targets, mute=True,
                                        on_pcm=AsyncMock(), backend=backend)
        self.addAsyncCleanup(endpoint.stop)
        await endpoint.start()
        backend.list_targets.return_value = targets[:1]
        await endpoint._recover_capture(False)
        self.assertTrue(endpoint.capture_failed)
        session.close.assert_called_once()
        module.record_processes.assert_called_once()
        module.record_process.assert_not_called()

    async def test_partial_start_uses_close_and_preserves_original_error(self):
        session = Mock(
            start=Mock(side_effect=OSError("capture unavailable")),
            stop=Mock(side_effect=RuntimeError("Not recording")), capture_failed=False,
        )
        process = CatapAudioProcess(
            audio_object_id=12, pid=55, bundle_id="com.tencent.xinWeChat", name="WeChat",
            is_outputting=True,
        )
        catap = Mock()
        catap.list_audio_processes.return_value = [process]
        catap.record_process.return_value = session
        endpoint = MacOSCaptureEndpoint("wechat", on_pcm=AsyncMock(), backend=_CatapBackend(catap))
        self.addAsyncCleanup(endpoint.stop)
        with self.assertRaisesRegex(OSError, "capture unavailable"):
            await endpoint.start()
        session.close.assert_called_once_with()
        session.stop.assert_not_called()

    async def test_phone_preset_prefers_avconferenced_and_silence_log_stops_after_audio(self):
        backend = FakeBackend()
        backend.targets = [
            DesktopTarget(1118, "avconferenced", "com.apple.avconferenced", 101),
            DesktopTarget(42491, "callservicesd", "com.apple.TelephonyUtilities", 102),
            DesktopTarget(1430, "电话", "com.apple.mobilephone", 103),
        ]
        on_pcm = AsyncMock()
        endpoint = MacOSCaptureEndpoint("phone", on_pcm=on_pcm, backend=backend, playback=None)
        endpoint.POLL_SECONDS = 0.015
        endpoint.SILENCE_FRAMES = 3
        self.addAsyncCleanup(endpoint.stop)
        await endpoint.start()
        self.assertEqual(endpoint.target.pid, 1118)
        with patch("endpoints.native_desktop.logger.warning") as warn:
            backend.captures[0].emit(0.25, frames=960, rate=48000)
            await wait_until(lambda: on_pcm.await_count >= 1)
            for _ in range(5):
                backend.captures[0].emit(0.0, frames=960, rate=48000)
            await wait_until(lambda: endpoint.silence_warning)
            warn.assert_not_called()
