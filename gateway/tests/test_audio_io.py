import asyncio
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ["AUDIO_USE_DISABLE_LOGS"] = "1"

from endpoints import audio_io
import pacer
import server
from audio_dsp import StreamingResampler
from protocol import WS_FRAME_DOWNLINK_AI


FRAME = np.full(320, 4000, dtype="<i2").tobytes()
HEADER = bytes([WS_FRAME_DOWNLINK_AI])


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class AudioQueueTests(unittest.TestCase):
    def test_watermarks_count_remaining_samples_and_drop_oldest(self):
        for rate in (48000, 44100):
            with self.subTest(rate=rate):
                q = audio_io.AudioQueue(rate)
                block = rate // 50
                for index in range(8):
                    q.push(np.full(block, index, dtype=np.float32), index * 0.02)
                self.assertEqual(q.queued_ms, 160)
                np.testing.assert_array_equal(q.pop(0.15, block // 2), 0)
                self.assertEqual(q.queued_ms, 150)
                q.push(np.full(block, 8, dtype=np.float32), 0.16)
                self.assertEqual(q.queued_ms, 160)
                self.assertEqual(q.dropped_frames, block // 2)
                np.testing.assert_array_equal(q.pop(0.17, block), 1)
                self.assertEqual(q.queued_ms, 140)
                # Indices 2 and 3 are older than 180 ms. Index 4 is fresh.
                np.testing.assert_array_equal(q.pop(0.250, block), 4)
                self.assertEqual(q.dropped_frames, 2 * block + block // 2)
                q.clear()
                self.assertEqual(q.queued_ms, 0)
                self.assertEqual(q.pop(0.251, block).size, 0)

    def test_custom_bounds_and_oversized_block(self):
        q = audio_io.AudioQueue(1000, audio_io.QueueLimits(queued_ms=3, age_ms=10))
        q.push(np.arange(12, dtype=np.float32), 0)
        self.assertEqual(q.queued_ms, 3)
        self.assertEqual(q.dropped_frames, 9)
        np.testing.assert_array_equal(q.pop(0.010, 2), [9, 10])
        self.assertEqual(q.pop(0.011, 2).size, 0)

    def test_capture_and_playback_remain_bounded_under_clock_drift(self):
        capture = audio_io.AudioQueue(48000)
        playback = audio_io.AudioQueue(44100)
        captured = np.ones(960, dtype=np.float32)
        received = np.ones(882, dtype=np.float32)
        out = np.empty(881, dtype=np.float32)
        # Accumulate one extra sample per period per direction for ten minutes.
        now = 0.0
        for i in range(30000):
            now = i * 0.020
            capture.push(captured, now)
            playback.push(received, now)
            self.assertLessEqual(capture.queued_ms, 160)
            self.assertLessEqual(playback.queued_ms, 160)
            capture.pop(now, 959)
            playback.pop_into(now, out)
        self.assertGreater(capture.dropped_frames, 0)
        self.assertGreater(playback.dropped_frames, 0)
        self.assertEqual(capture.pop(now + 0.2, 959).size, 0)
        playback.pop_into(now + 0.2, out)
        np.testing.assert_array_equal(out, 0)


class SoundDevicePlaybackTests(unittest.TestCase):
    def test_module_import_does_not_require_portaudio(self):
        result = subprocess.run([
            sys.executable, "-c",
            'import sys; sys.modules["sounddevice"] = None; '
            'from gateway.endpoints import audio_io, native_desktop; '
            'assert audio_io.CaptureUnavailable is native_desktop.CaptureUnavailable; '
            'audio_io.SoundDevicePlayback()',
        ], cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_sounddevice_or_portaudio_reports_capture_unavailable(self):
        from endpoints.native_desktop import CaptureUnavailable

        playback = audio_io.SoundDevicePlayback()
        for error in (ImportError("sounddevice"), OSError("PortAudio")):
            for operation in (lambda: playback.playback_rate("output"),
                              lambda: playback.open_playback("output", 48000, Mock())):
                with self.subTest(error=error, operation=operation), patch.object(
                    audio_io, "import_module", side_effect=error,
                ) as load:
                    with self.assertRaises(CaptureUnavailable) as raised:
                        operation()
                    self.assertEqual(str(raised.exception),
                                     'Install playback support with pip install -e ".[desktop]".')
                    self.assertIs(raised.exception.__cause__, error)
                    load.assert_called_once_with("sounddevice")

    def test_native_backends_share_playback_and_preserve_device_hook(self):
        from endpoints.macos_capture import _CatapBackend
        from endpoints.windows_capture import _WindowsBackend

        for backend in (audio_io.SoundDevicePlayback(), _CatapBackend(), _WindowsBackend()):
            with self.subTest(backend=type(backend).__name__):
                device = Mock()
                device.query_devices.return_value = {"default_samplerate": 44100}
                render = Mock(side_effect=lambda out: out.fill(0.25))
                with patch.object(backend, "_sounddevice", return_value=device):
                    self.assertEqual(backend.playback_rate(7), 44100.0)
                    stream = backend.open_playback(7, 44100, render)
                device.query_devices.assert_called_once_with(7, "output")
                callback = device.OutputStream.call_args.kwargs["callback"]
                device.OutputStream.assert_called_once_with(
                    device=7, samplerate=44100, channels=1, dtype="float32",
                    latency="low", callback=callback,
                )
                output = np.zeros((882, 1), dtype=np.float32)
                callback(output, len(output), None, None)
                render.assert_called_once()
                np.testing.assert_array_equal(output, 0.25)
                native = device.OutputStream.return_value
                stream.start()
                stream.flush()
                stream.stop()
                self.assertEqual(native.method_calls, [
                    call.start(), call.abort(), call.start(), call.abort(), call.close(),
                ])

    def test_stop_closes_stream_even_if_abort_fails(self):
        device = Mock()
        playback = audio_io.SoundDevicePlayback()
        with patch.object(playback, "_sounddevice", return_value=device):
            stream = playback.open_playback("output", 48000, Mock())
        device.OutputStream.return_value.abort.side_effect = OSError("device lost")
        with self.assertRaisesRegex(OSError, "device lost"):
            stream.stop()
        device.OutputStream.return_value.close.assert_called_once_with()


class PacerClock:
    """Drive the real pacer without wall-clock sleeps."""

    def __init__(self):
        self.clock = Clock()
        self.event_wait = object()

    def time(self):
        return self.clock()

    async def wait_for(self, awaitable, delay):
        if awaitable is not self.event_wait:
            return await awaitable
        if delay < 0.000000001:
            delay = 0.000000001
        self.clock.advance(delay)
        raise asyncio.TimeoutError


class PacerTargetTests(unittest.IsolatedAsyncioTestCase):
    async def test_desktop_pacer_feeds_burst_without_overrunning_playback(self):
        timer = PacerClock()
        queue = audio_io.AudioQueue(48000)
        resampler = StreamingResampler(audio_io.SAMPLE_RATE, 48000)
        device = Mock()
        playback = audio_io.SoundDevicePlayback()
        with patch.object(playback, "_sounddevice", return_value=device):
            playback.open_playback("test output", 48000, lambda out: queue.pop_into(timer.time(), out))
        render = device.OutputStream.call_args.kwargs["callback"]
        output = np.empty((960, 1), dtype=np.float32)
        levels, sent_at, packets, rendered = [], [], [], []
        last_render = 0.0

        class AllFramesSent(Exception):
            pass

        async def send_bytes(packet):
            nonlocal last_render
            while last_render + 0.02 <= timer.time() + 1e-9:
                last_render += 0.02
                render(output, len(output), None, None)
                rendered.append(output.copy())
            packets.append(packet)
            samples = np.frombuffer(resampler.process(packet[1:]), dtype="<i2").astype(np.float32) / 32768
            queue.push(samples, timer.time())
            sent_at.append(timer.time())
            levels.append(queue.queued_ms)

        def wait_for_source():
            if not hub._out_buf:
                raise AllFramesSent
            return timer.event_wait

        with patch.object(server, "CallTelemetry"):
            hub = server.CallHub()
        hub.register_endpoint(SimpleNamespace(send_bytes=send_bytes), "desk", kind="desktop")
        hub._out_event = SimpleNamespace(wait=wait_for_source, clear=lambda: None)
        hub._out_buf.extend(FRAME * 40)
        fake_asyncio = SimpleNamespace(
            get_running_loop=lambda: timer, wait_for=timer.wait_for, TimeoutError=asyncio.TimeoutError,
        )
        with patch.object(pacer, "asyncio", fake_asyncio), self.assertRaises(AllFramesSent):
            await hub._downlink_pacer_loop()
        self.assertEqual(len(sent_at), 40)
        self.assertEqual(packets, [HEADER + FRAME] * 40)
        self.assertTrue(rendered)
        np.testing.assert_array_equal(rendered, 4000 / 32768)
        self.assertLess(sent_at[5] - sent_at[0], 0.02)
        self.assertGreater(sent_at[6] - sent_at[0], 0.02)
        self.assertGreaterEqual(max(levels), 90.0)
        self.assertLessEqual(max(levels), 120.0)
        self.assertEqual(queue.dropped_frames, 0)

    async def test_default_hardware_endpoint_and_monkeypatch_targets(self):
        with patch.object(server, "CallTelemetry"):
            hub = server.CallHub()
        desk, hardware, legacy = Mock(), Mock(), Mock()
        hub.register_endpoint(desk, "desk", kind="desktop")
        self.assertEqual(hub._target_lead_ms(), 90.0)
        hub.register_endpoint(hardware, "sticks3")
        self.assertEqual(hub._target_lead_ms(), 650.0)
        with patch.object(server, "TARGET_LEAD_MS", 45.0):
            self.assertEqual(hub._target_lead_ms(), 45.0)
            hub.active_endpoint_id = "desk"
            self.assertEqual(hub._target_lead_ms(), 45.0)
        with patch.object(server, "TARGET_LEAD_MS", float("650.0")):
            self.assertEqual(hub._target_lead_ms(), 650.0)
        self.assertEqual(hub._target_lead_ms(), 90.0)
        hub.register_endpoint(legacy, "desk")
        self.assertFalse(hub.unregister_endpoint("desk", desk))
        self.assertEqual(hub._target_lead_ms(), 650.0)
        self.assertTrue(hub.unregister_endpoint("desk", legacy))
        self.assertEqual(hub._target_lead_ms(), 650.0)

    async def test_ws_device_passes_explicit_kind(self):
        with patch.object(server, "CallTelemetry"):
            hub = server.CallHub()
        ws = Mock(client=None, accept=AsyncMock())

        async def receive():
            self.assertEqual(hub._target_lead_ms(), 90.0)
            return {"type": "websocket.disconnect"}

        ws.receive = AsyncMock(side_effect=receive)
        with patch.object(server, "hub", hub), patch.object(hub, "_ensure_pacer"), \
                patch.dict(os.environ, {"GATEWAY_TOKEN": ""}):
            await server.ws_device(ws, token="", id="desk", kind="desktop")
        ws.receive.assert_awaited_once()
        self.assertEqual(hub._target_lead_ms(), 650.0)


if __name__ == "__main__":
    unittest.main()
