import asyncio
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ["AUDIO_USE_DISABLE_LOGS"] = "1"

import server


FRAME = b"\x01\x02" * (server.CHUNK_FRAME_BYTES // 2)
PEER = ("127.0.0.1", 9000)


class RecordingTransport:
    def __init__(self):
        self.packets = []
        self.changed = asyncio.Event()

    def sendto(self, packet, peer):
        self.packets.append((asyncio.get_running_loop().time(), packet, peer))
        self.changed.set()

    @property
    def audio(self):
        return [item for item in self.packets if not server.UDP_AUDIO_HDR.unpack_from(item[1])[2]]

    @property
    def flushes(self):
        return [item for item in self.packets if server.UDP_AUDIO_HDR.unpack_from(item[1])[2]]

    async def wait_audio(self, count):
        async def wait():
            while len(self.audio) < count:
                self.changed.clear()
                await self.changed.wait()

        await asyncio.wait_for(wait(), 2.0)


class PacerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.object(server, "CallTelemetry"):
            self.hub = server.CallHub()
        self.transport = RecordingTransport()
        self.hub.udp_transport = self.transport
        self.hub.active_endpoint_id = "sticks3"
        self.hub.udp_peers["sticks3"] = PEER

    async def asyncTearDown(self):
        tasks = [self.hub._pacer_task, self.hub._metrics_task, *self.hub._ui_audio_tasks.values()]
        if self.hub._udp_flush_handle is not None:
            self.hub._udp_flush_handle.cancel()
        for task in tasks:
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in tasks if task is not None), return_exceptions=True)

    def leads(self, audio=None):
        audio = self.transport.audio if audio is None else audio
        return [(i + 1) * server.CHUNK_FRAME_MS - (t - audio[0][0]) * 1000
                for i, (t, _, _) in enumerate(audio)]

    async def test_start_builds_target_lead_with_spaced_burst_then_steady_pacing(self):
        await self.hub.broadcast_audio_downlink(FRAME * 100)
        await self.transport.wait_audio(50)
        audio = self.transport.audio[:50]
        times = [item[0] for item in audio]
        # Regression: the old seventh frame slept until 120ms, erasing the burst.
        self.assertLess(times[6] - times[0], 0.060)
        self.assertTrue(all(b - a >= server.BURST_STEP_S - 0.0005
                            for a, b in zip(times, times[1:])))
        lead = self.leads(audio)
        primed = next(i for i, value in enumerate(lead) if value >= 630)
        self.assertLess(times[primed] - times[0], 0.300)
        for value in lead[-5:]:
            self.assertGreaterEqual(value, 620)
            self.assertLessEqual(value, server.TARGET_LEAD_MS + server.CHUNK_FRAME_MS + 5)
        for _, packet, peer in audio:
            self.assertEqual(peer, PEER)
            self.assertEqual(packet[server.UDP_AUDIO_HDR.size:], FRAME)
            self.assertEqual(server.UDP_AUDIO_HDR.unpack_from(packet)[:3],
                             (server.UDP_MAGIC, server.UDP_TYPE_DOWNLINK, 0))

    async def test_short_source_pauses_keep_existing_cushion_and_refill_to_target(self):
        await self.hub.broadcast_audio_downlink(FRAME * 40)
        await self.transport.wait_audio(40)
        self.assertEqual(self.hub._out_buf, b"")
        for pause, total in ((0.200, 70), (0.400, 100)):
            await asyncio.sleep(pause)
            start = len(self.transport.audio)
            await self.hub.broadcast_audio_downlink(FRAME * 30)
            await self.transport.wait_audio(total)
            refill = self.transport.audio[start:total]
            self.assertLess(refill[5][0] - refill[0][0], 0.060)
            # Resetting at the empty source buffer would add another entire cushion.
            self.assertTrue(all(value <= 675 for value in self.leads()))
            self.assertGreaterEqual(self.leads()[-1], 620)

    async def test_flush_drops_queued_audio_and_resets_lead_before_new_speech(self):
        await self.hub.broadcast_audio_downlink(FRAME * 100)
        await self.transport.wait_audio(40)
        self.assertTrue(self.hub._out_buf)
        generation = self.hub._pacer_gen
        before = len(self.transport.audio)
        await self.hub.send_flush()
        self.assertEqual(self.hub._pacer_gen, generation + 1)
        self.assertEqual(self.hub._out_buf, b"")
        self.assertEqual(len(self.transport.flushes), 1)
        replacement = b"\x03\x04" * (server.CHUNK_FRAME_BYTES // 2)
        await self.hub.broadcast_audio_downlink(replacement * 45)
        await self.transport.wait_audio(before + 45)
        flushes = self.transport.flushes
        self.assertEqual(len(flushes), 2)
        self.assertGreaterEqual(flushes[1][0] - flushes[0][0], 0.0045)
        for _, packet, _ in flushes:
            self.assertEqual(len(packet), server.UDP_AUDIO_HDR.size)
            self.assertEqual(server.UDP_AUDIO_HDR.unpack(packet)[:3],
                             (server.UDP_MAGIC, server.UDP_TYPE_DOWNLINK, server.UDP_FLAG_FLUSH))
        new_audio = self.transport.audio[before:]
        self.assertGreaterEqual(new_audio[0][0], flushes[1][0])
        self.assertLess(new_audio[6][0] - new_audio[0][0], 0.060)
        self.assertTrue(all(packet[server.UDP_AUDIO_HDR.size:] == replacement
                            for _, packet, _ in new_audio))
        self.assertGreaterEqual(self.leads(new_audio)[-1], 620)
        seqs = [server.UDP_AUDIO_HDR.unpack_from(packet)[3] for _, packet, _ in self.transport.packets]
        self.assertEqual(seqs, list(range(1, len(seqs) + 1)))

    async def test_blocked_ui_does_not_stall_udp_and_queue_drops_oldest(self):
        blocked = asyncio.Event()
        entered = asyncio.Event()

        async def blocked_send(packet):
            entered.set()
            await blocked.wait()

        slow = Mock(send_bytes=AsyncMock(side_effect=blocked_send), send_text=AsyncMock())
        fast = Mock(send_bytes=AsyncMock(), send_text=AsyncMock())
        self.hub.register_ui(slow)
        self.hub.register_ui(fast)
        frames = [bytes([i, 0]) * (server.CHUNK_FRAME_BYTES // 2) for i in range(60)]
        await self.hub.broadcast_audio_downlink(b"".join(frames))
        await asyncio.wait_for(entered.wait(), 1.0)
        await self.transport.wait_audio(60)
        await asyncio.sleep(0)  # Let the fast UI sender consume the final queued frame.
        self.assertEqual(slow.send_bytes.await_count, 1)
        self.assertEqual(fast.send_bytes.await_count, 60)
        queue = self.hub._ui_audio_queues[slow]
        self.assertEqual(queue.qsize(), server.UI_AUDIO_QUEUE_SIZE)
        queued = [queue.get_nowait() for _ in range(queue.qsize())]
        self.assertEqual(queued, [b"\x02" + frame for frame in frames[-40:]])
        self.assertGreaterEqual(self.leads()[-1], 620)
        self.assertLess(self.transport.audio[6][0] - self.transport.audio[0][0], 0.060)
        task = self.hub._ui_audio_tasks[slow]
        self.hub.unregister_ui(slow)
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(task.cancelled())
        self.assertNotIn(slow, self.hub._ui_audio_queues)

    async def test_failed_ui_sender_is_removed(self):
        ws = Mock(send_bytes=AsyncMock(side_effect=RuntimeError("disconnected")))
        self.hub.register_ui(ws)
        task = self.hub._ui_audio_tasks[ws]
        await self.hub.broadcast_audio_downlink(FRAME * 10)
        await self.transport.wait_audio(10)
        await task
        self.assertNotIn(ws, self.hub.ui_clients)
        self.assertNotIn(ws, self.hub._ui_audio_tasks)
        self.assertNotIn(ws, self.hub._ui_audio_queues)

    async def test_partial_tail_is_padded_after_idle_without_another_turn(self):
        tail = FRAME[:320]
        started = asyncio.get_running_loop().time()
        await self.hub.broadcast_audio_downlink(FRAME + tail)
        await self.transport.wait_audio(1)
        self.assertEqual(self.hub._out_buf, tail)
        await self.transport.wait_audio(2)
        self.assertEqual(self.hub._out_buf, b"")
        timestamp, packet, _ = self.transport.audio[1]
        self.assertGreaterEqual(timestamp - started, server.TAIL_IDLE_S - 0.001)
        self.assertLess(timestamp - started, 0.200)
        self.assertEqual(packet[server.UDP_AUDIO_HDR.size:], tail + b"\x00" * 320)

    async def test_new_audio_before_tail_timeout_completes_frame_without_padding(self):
        await self.hub.broadcast_audio_downlink(FRAME[:320])
        await asyncio.sleep(0.025)
        self.assertEqual(self.transport.audio, [])
        await self.hub.broadcast_audio_downlink(FRAME[320:])
        await self.transport.wait_audio(1)
        self.assertEqual(self.transport.audio[0][1][server.UDP_AUDIO_HDR.size:], FRAME)
        await asyncio.sleep(0.070)
        self.assertEqual(len(self.transport.audio), 1)

    async def test_tail_idle_timeout_restarts_when_more_partial_audio_arrives(self):
        await self.hub.broadcast_audio_downlink(FRAME[:160])
        await asyncio.sleep(0.040)
        last_arrival = asyncio.get_running_loop().time()
        await self.hub.broadcast_audio_downlink(FRAME[:160])
        await self.transport.wait_audio(1)
        timestamp, packet, _ = self.transport.audio[0]
        self.assertGreaterEqual(timestamp - last_arrival, server.TAIL_IDLE_S - 0.001)
        self.assertEqual(packet[server.UDP_AUDIO_HDR.size:], FRAME[:320] + b"\x00" * 320)

    async def test_flush_wakes_tail_wait_and_discards_partial_frame(self):
        await self.hub.broadcast_audio_downlink(FRAME[:320])
        await asyncio.sleep(0.020)
        await self.hub.send_flush()
        await asyncio.sleep(0.080)
        self.assertEqual(self.transport.audio, [])
        self.assertEqual(len(self.transport.flushes), 2)
        self.assertEqual(self.hub._out_buf, b"")

    async def test_long_event_loop_stall_refills_only_one_cushion(self):
        await self.hub.broadcast_audio_downlink(FRAME * 150)
        await self.transport.wait_audio(40)
        before = len(self.transport.audio)
        loop = asyncio.get_running_loop()
        previous = loop.slow_callback_duration
        loop.slow_callback_duration = 2.0
        try:
            # Simulate a stall longer than the device's entire playback cushion.
            time.sleep(0.750)
            await self.transport.wait_audio(before + 45)
        finally:
            loop.slow_callback_duration = previous
        refill = self.transport.audio[before:before + 45]
        self.assertLess(refill[6][0] - refill[0][0], 0.060)
        self.assertLess(refill[-1][0] - refill[0][0], 0.500)
        self.assertGreaterEqual(self.leads(refill)[-1], 620)
        self.assertLessEqual(self.leads(refill)[-1], 675)


if __name__ == "__main__":
    unittest.main()
