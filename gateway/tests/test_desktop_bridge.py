import asyncio
import importlib
import os
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ["AUDIO_USE_DISABLE_LOGS"] = "1"

import desktop_audio_bridge as bridge
import pacer
import server
from audio_dsp import StreamingResampler


FRAME = np.full(320, 4000, dtype="<i2").tobytes()
HEADER = bytes([bridge.WS_FRAME_DOWNLINK_AI])


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeWebSocket:
    def __init__(self, block_send=False):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.changed = asyncio.Event()
        self.send_started = asyncio.Event()
        self.connected = asyncio.Event()
        self.closed = asyncio.Event()
        self.block_send = block_send

    async def __aenter__(self):
        self.connected.set()
        return self

    async def __aexit__(self, *exc):
        self.closed.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        packet = await self.incoming.get()
        if packet is None:
            raise StopAsyncIteration
        return packet

    async def send(self, packet):
        self.send_started.set()
        if self.block_send:
            await asyncio.Future()
        self.sent.append(packet)
        self.changed.set()

    async def wait_for_packets(self, count):
        async def wait():
            while len(self.sent) < count:
                self.changed.clear()
                await self.changed.wait()

        await asyncio.wait_for(wait(), 2.0)


class AudioQueueTests(unittest.TestCase):
    def test_module_import_does_not_require_portaudio(self):
        with patch.dict(sys.modules, {"sounddevice": None}):
            importlib.reload(bridge)
            with self.assertRaisesRegex(SystemExit, "PortAudio"):
                bridge.load_sounddevice()

    def test_watermarks_count_remaining_samples_and_drop_oldest(self):
        for rate in (48000, 44100):
            with self.subTest(rate=rate):
                q = bridge.AudioQueue(rate)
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
        q = bridge.AudioQueue(1000, bridge.QueueLimits(queued_ms=3, age_ms=10))
        q.push(np.arange(12, dtype=np.float32), 0)
        self.assertEqual(q.queued_ms, 3)
        self.assertEqual(q.dropped_frames, 9)
        np.testing.assert_array_equal(q.pop(0.010, 2), [9, 10])
        self.assertEqual(q.pop(0.011, 2).size, 0)

    def test_capture_and_playback_remain_bounded_under_clock_drift(self):
        capture = bridge.AudioQueue(48000)
        playback = bridge.AudioQueue(44100)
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


class DesktopBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_capture_handoff_coalesces_wakes_while_loop_is_busy(self):
        clock = Clock()
        desktop = bridge.DesktopAudioBridge(48000, 44100, clock=clock)
        indata = np.ones((960, 1), dtype=np.float32)
        with patch.object(desktop._loop, "call_soon_threadsafe",
                          wraps=desktop._loop.call_soon_threadsafe) as wake:
            for _ in range(25):
                clock.advance(0.02)
                desktop.on_input(indata, len(indata), None, None)
            self.assertEqual(wake.call_count, 1)
            self.assertEqual(desktop.capture.queued_ms, 160)
            consumer = asyncio.create_task(desktop._send_audio(FakeWebSocket()))
            try:
                async def wait_for_rearm():
                    while desktop._capture_notified:
                        await asyncio.sleep(0)

                await asyncio.wait_for(wait_for_rearm(), 2.0)
                clock.advance(0.02)
                desktop.on_input(indata, len(indata), None, None)
                self.assertEqual(wake.call_count, 2)
            finally:
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)

    async def test_uplink_resamples_across_irregular_native_blocks(self):
        for rate in (48000, 44100):
            with self.subTest(rate=rate):
                clock = Clock()
                desktop = bridge.DesktopAudioBridge(rate, rate, clock=clock)
                ws = FakeWebSocket()
                native = (np.sin(np.arange(6 * rate // 50) * 0.031) * 21000).astype("<i2")
                expected = StreamingResampler(rate, 16000).process(native.tobytes())
                count = len(expected) // bridge.BLOCK_BYTES
                for chunk in np.array_split(native, 11):
                    clock.advance(len(chunk) / rate)
                    indata = chunk.astype(np.float32).reshape(-1, 1) / 32768.0
                    desktop.on_input(indata, len(chunk), None, None)
                sender = asyncio.create_task(desktop._send_audio(ws))
                try:
                    await ws.wait_for_packets(count)
                    self.assertEqual(len(ws.sent), count)
                    for packet in ws.sent:
                        self.assertEqual(packet[0], bridge.WS_FRAME_UPLINK_CALLER)
                        self.assertEqual(len(packet), 641)
                    wire = b"".join(packet[1:] for packet in ws.sent)
                    np.testing.assert_allclose(
                        np.frombuffer(wire, dtype="<i2"),
                        np.frombuffer(expected[:len(wire)], dtype="<i2"),
                        atol=1, rtol=0,
                    )
                finally:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)

    async def test_downlink_resamples_across_partial_wire_frames_and_pads_underrun(self):
        for rate in (48000, 44100):
            with self.subTest(rate=rate):
                clock = Clock()
                desktop = bridge.DesktopAudioBridge(rate, rate, clock=clock)
                wire = (np.sin(np.arange(1600) * 0.041) * 21000).astype("<i2").tobytes()
                expected_pcm = StreamingResampler(16000, rate).process(wire)
                expected = np.frombuffer(expected_pcm, dtype="<i2").astype(np.float32) / 32768
                for start in range(0, len(wire), 252):
                    desktop.feed_playback(wire[start:start + 252])
                    clock.advance(0.001)
                output = np.full((len(expected) + 17, 1), -1, dtype=np.float32)
                desktop.on_output(output, len(output), None, None)
                np.testing.assert_allclose(output[:len(expected), 0], expected, atol=1 / 32768, rtol=0)
                np.testing.assert_array_equal(output[-17:], 0)
                self.assertEqual(desktop.playback.queued_ms, 0)

    async def test_flush_message_cuts_old_queue_partial_frame_and_inflight_dsp(self):
        desktop = bridge.DesktopAudioBridge(48000, 44100, clock=Clock())
        desktop.feed_playback(FRAME)
        old_state = desktop._downlink
        process = old_state.resampler.process
        entered, release = threading.Event(), threading.Event()

        def blocked_process(pcm):
            entered.set()
            if not release.wait(2.0):
                raise AssertionError("flush did not release the old DSP call")
            return process(pcm)

        ws = FakeWebSocket()
        with patch.object(old_state.resampler, "process", side_effect=blocked_process):
            old_feed = asyncio.create_task(asyncio.to_thread(desktop.feed_playback, FRAME + FRAME[:320]))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2.0))
                self.assertEqual(len(old_state.pending), 320)
                ws.incoming.put_nowait('{"type":"flush"}')
                ws.incoming.put_nowait(None)
                await desktop._receive(ws)
                silent = np.ones((882, 1), dtype=np.float32)
                desktop.on_output(silent, len(silent), None, None)
                np.testing.assert_array_equal(silent, 0)
                self.assertEqual(desktop._downlink.pending, b"")
                replacement = np.full(320, -8000, dtype="<i2").tobytes()
                desktop.feed_playback(replacement)
            finally:
                release.set()
                await old_feed
        actual = desktop.playback.pop(0.0, 2000)
        expected = StreamingResampler(16000, 44100).process(replacement)
        np.testing.assert_array_equal(actual, np.frombuffer(expected, dtype="<i2") / 32768)

    async def test_native_streams_and_reconnect_after_send_backpressure(self):
        first, second = FakeWebSocket(block_send=True), FakeWebSocket()
        sounddevice = Mock()
        sounddevice.query_devices.side_effect = lambda device, kind: {
            "default_samplerate": {"input": 48000, "output": 44100}[kind],
        }
        sounddevice.InputStream.return_value = _DeviceStream()
        sounddevice.OutputStream.return_value = _DeviceStream()
        connect = Mock(side_effect=[first, second])
        clock = Clock()
        desktop = bridge.DesktopAudioBridge(48000, 44100, clock=clock)
        with (
            patch.dict(sys.modules, {"sounddevice": sounddevice,
                                     "websockets": SimpleNamespace(connect=connect)}),
            patch.object(bridge, "DesktopAudioBridge", return_value=desktop),
            patch.object(bridge, "RECONNECT_SECONDS", 0.01),
        ):
            runner = asyncio.create_task(bridge.run_bridge(
                "ws://localhost/ws/device?existing=1", "test token", "local audio", None, 9,
            ))
            try:
                await asyncio.wait_for(first.connected.wait(), 2.0)
                capture = sounddevice.InputStream.call_args.kwargs["callback"]
                render = sounddevice.OutputStream.call_args.kwargs["callback"]
                clock.advance(0.03)
                capture(np.full((962, 1), 0.25, dtype=np.float32), 962, None, None)
                await asyncio.wait_for(first.send_started.wait(), 2.0)
                clock.advance(0.02)
                capture(np.full((960, 1), 0.25, dtype=np.float32), 960, None, None)
                desktop.feed_playback(FRAME + FRAME[:320])
                self.assertGreater(desktop.capture.queued_ms, 0)
                self.assertGreater(desktop.playback.queued_ms, 0)
                await asyncio.wait_for(second.connected.wait(), 2.0)
                self.assertTrue(first.closed.is_set())
                self.assertEqual(desktop.capture.queued_ms, 0)
                self.assertEqual(desktop.playback.queued_ms, 0)
                self.assertEqual(desktop._downlink.pending, b"")
                output = np.ones((882, 1), dtype=np.float32)
                render(output, len(output), None, None)
                np.testing.assert_array_equal(output, 0)
                self.assertEqual(second.sent, [])

                clock.advance(0.03)
                capture(np.full((960, 1), -0.5, dtype=np.float32), 960, None, None)
                await second.wait_for_packets(1)
                expected = np.full(320, -16384, dtype="<i2").tobytes()
                self.assertEqual(second.sent, [bytes([bridge.WS_FRAME_UPLINK_CALLER]) + expected])
                self.assertEqual(connect.call_count, 2)
                for call in connect.call_args_list:
                    self.assertEqual(parse_qs(urlsplit(call.args[0]).query), {
                        "existing": ["1"], "id": ["local audio"],
                        "kind": ["desktop"], "token": ["test token"],
                    })
                for stream, device, rate in ((sounddevice.InputStream, None, 48000),
                                              (sounddevice.OutputStream, 9, 44100)):
                    kwargs = stream.call_args.kwargs
                    self.assertEqual(kwargs["device"], device)
                    self.assertEqual(kwargs["samplerate"], rate)
                    self.assertEqual(kwargs["dtype"], "float32")
                    self.assertEqual(kwargs["latency"], "low")
                    self.assertEqual(kwargs["blocksize"], rate // 50)
                sounddevice.query_devices.assert_any_call(None, kind="input")
                sounddevice.query_devices.assert_any_call(9, kind="output")
                self.assertNotIn("default", sounddevice.__dict__)
            finally:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)


class _DeviceStream:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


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
    async def test_desktop_pacer_feeds_burst_without_overrunning_bridge(self):
        timer = PacerClock()
        desktop = bridge.DesktopAudioBridge(48000, 48000, clock=timer.time)
        output = np.empty((960, 1), dtype=np.float32)
        levels, sent_at, packets, rendered = [], [], [], []
        last_render = 0.0

        class AllFramesSent(Exception):
            pass

        async def send_bytes(packet):
            nonlocal last_render
            while last_render + 0.02 <= timer.time() + 1e-9:
                last_render += 0.02
                desktop.on_output(output, len(output), None, None)
                rendered.append(output.copy())
            packets.append(packet)
            desktop.feed_playback(packet[1:])
            sent_at.append(timer.time())
            levels.append(desktop.playback.queued_ms)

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
        self.assertEqual(desktop.playback.dropped_frames, 0)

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
