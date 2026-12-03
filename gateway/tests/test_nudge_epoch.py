import asyncio
import base64
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["AUDIO_USE_DISABLE_LOGS"] = "1"

import server
from command_queue import IdempotencyConflictError
from pacer import flush_downlink
from providers.base import AudioStream, NudgeScopeError


FRAME = b"\x01\x02" * 320
OLD = b"\x11\x04" * 2400
NEW = b"\x22\x08" * 2400


def encoded(pcm):
    return base64.b64encode(pcm).decode("ascii")


def response(event, response_id, **metadata):
    return {"type": f"response.{event}", "response": {"id": response_id, "metadata": metadata}}


def delta(response_id, pcm, **item):
    return {
        "type": "response.output_audio.delta", "response_id": response_id,
        "delta": encoded(pcm), **item,
    }


def gemini_audio(pcm, **boundary):
    return {"serverContent": {
        "modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm", "data": encoded(pcm)}}]},
        **boundary,
    }}


class ProviderSocket:
    def __init__(self, trace):
        self.messages = asyncio.Queue()
        self.sent = []
        self.trace = trace
        self.close = AsyncMock()
        self.cancel_started = asyncio.Event()
        self.release_cancel = asyncio.Event()
        self.release_cancel.set()

    async def send(self, raw):
        payload = json.loads(raw)
        self.sent.append(payload)
        self.trace.append(payload.get("type", "clientContent"))
        if payload.get("type") == "response.cancel":
            self.cancel_started.set()
            await self.release_cancel.wait()

    def __aiter__(self):
        return self

    async def __anext__(self):
        while True:
            item = await self.messages.get()
            if isinstance(item, asyncio.Event):
                item.set()
            else:
                return json.dumps(item)

    async def feed(self, *events):
        processed = asyncio.Event()
        for event in (*events, processed):
            self.messages.put_nowait(event)
        await asyncio.wait_for(processed.wait(), 2)


class DatagramTransport:
    def __init__(self, trace, *, fail_repeat=False):
        self.trace = trace
        self.fail_repeat = fail_repeat
        self.audio = []
        self.flush_times = []
        self.audio_sent = asyncio.Event()

    def sendto(self, packet, address):
        if server.UDP_AUDIO_HDR.unpack_from(packet)[2] == server.UDP_FLAG_FLUSH:
            self.flush_times.append(asyncio.get_running_loop().time())
            self.trace.append("udp_flush")
            if self.fail_repeat and len(self.flush_times) == 2:
                raise OSError("repeat failed")
        else:
            self.audio.append(packet[server.UDP_AUDIO_HDR.size:])
            self.audio_sent.set()


class NudgeEpochTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.object(server, "CallTelemetry"):
            self.hub = server.CallHub()
        self.trace = []
        self.socket = ProviderSocket(self.trace)

    async def asyncTearDown(self):
        self.socket.release_cancel.set()
        if self.hub.provider:
            await self.hub.stop_session()
        if self.hub._udp_flush_handle:
            await asyncio.shield(self.hub._udp_flush_result)
        tasks = [self.hub._pacer_task, self.hub._metrics_task, *self.hub._ui_audio_tasks.values()]
        for task in tasks:
            if task:
                task.cancel()
        await asyncio.gather(*(task for task in tasks if task), return_exceptions=True)

    async def start(self, name="openai"):
        socket = self.socket

        async def connect(provider):
            provider._ws = socket
            provider._running = provider._ready = True
            provider._rx_task = asyncio.create_task(provider._recv_loop())

        cls = server.OpenAIRealtimeProvider if name == "openai" else server.GeminiLiveProvider
        with patch.object(cls, "start", new=connect):
            await self.hub.start_session(server.SessionConfig(name, "synthetic", "", "base instructions"), False)
        return self.hub.registry.active.session_id

    def endpoint(self, *, udp=False, fail_repeat=False):
        async def text(raw):
            self.trace.append(f"ws_{json.loads(raw)['type']}")

        ws = Mock(send_bytes=AsyncMock(), send_text=AsyncMock(side_effect=text))
        self.hub.register_endpoint(ws, "sticks3")
        if udp:
            self.hub.udp_transport = DatagramTransport(self.trace, fail_repeat=fail_repeat)
            self.hub.udp_peers["sticks3"] = ("127.0.0.1", 9000)
        return ws

    async def wait_audio(self, count):
        transport = self.hub.udp_transport
        async def wait():
            while len(transport.audio) < count:
                transport.audio_sent.clear()
                await transport.audio_sent.wait()
        await asyncio.wait_for(wait(), 2)

    async def test_now_cuts_old_epoch_before_cancel_and_flushes_before_truncating(self):
        sid = await self.start()
        self.endpoint(udp=True)
        await self.socket.feed(
            response("created", "old"), delta("old", OLD, item_id="old-item", content_index=0),
        )
        await self.wait_audio(1)
        provider = self.hub.provider
        stream = provider.output_audio.stream
        progress = self.hub.playback_progress(stream)
        self.assertTrue(progress.estimated)
        self.assertEqual(progress.stream, stream)
        self.assertLessEqual(progress.estimated_played_ms, progress.sent_ms)
        self.assertEqual(provider.output_audio.generated_audio_ms, 100)

        self.socket.release_cancel.clear()
        command = asyncio.create_task(self.hub.submit_nudge(sid, "now", "be concise", scope="next_turn"))
        await asyncio.wait_for(self.socket.cancel_started.wait(), 2)
        self.assertEqual(self.hub.stream_epoch, stream.stream_epoch + 1)
        queued_before = bytes(self.hub._out_buf)
        sent_before = len(self.hub.udp_transport.audio)
        await self.hub.broadcast_audio_downlink(FRAME, stream_epoch=stream.stream_epoch)
        await self.socket.feed(delta("old", OLD, item_id="old-item", content_index=0))
        self.assertEqual(self.hub._out_buf, queued_before)
        self.assertEqual(len(self.hub.udp_transport.audio), sent_before)
        self.socket.release_cancel.set()
        receipt = await asyncio.wait_for(command, 2)
        self.assertEqual(receipt.status, "flush_sent")
        self.assertEqual(self.trace[0], "response.cancel")
        self.assertCountEqual(self.trace[1:4], ["udp_flush", "udp_flush", "ws_flush"])
        self.assertEqual(self.trace[4:], ["conversation.item.truncate", "conversation.item.create", "response.create"])
        first, repeat = self.hub.udp_transport.flush_times
        self.assertGreaterEqual(repeat - first, 0.0045)
        truncate = self.socket.sent[-3]
        self.assertEqual(truncate["item_id"], "old-item")
        self.assertIn(truncate["audio_end_ms"], range(101))
        create = self.socket.sent[-1]["response"]
        self.assertTrue(create["instructions"].startswith(self.hub.active_cfg.system_prompt))
        self.assertIn("be concise", create["instructions"])
        self.assertNotIn("be concise", self.hub.active_cfg.system_prompt)

        await self.socket.feed(
            delta("old", OLD, item_id="old-item", content_index=0),
            response("created", "new", **create["metadata"]),
            response("done", "old"),
            delta("old", OLD, item_id="old-item", content_index=0),
            delta("new", NEW, item_id="new-item", content_index=0),
        )
        await self.wait_audio(sent_before + 1)
        self.assertTrue(provider._response_active)
        self.assertEqual(provider.output_audio.stream.item_id, "new-item")
        self.assertEqual(set(self.hub.udp_transport.audio[sent_before:][0]), {0x22, 0x08})

    async def test_truncate_bounds_and_missing_item(self):
        await self.start()
        provider = self.hub.provider
        await self.socket.feed(
            response("created", "a"),
            delta("a", OLD, item_id="item-a", content_index=1),
            delta("a", OLD, item_id="item-a", content_index=1),
            response("done", "a"),
        )
        audio = provider.output_audio
        self.assertEqual(audio.generated_audio_ms, 200)
        for estimate, expected in ((-50, 0), (None, 0), (40, 40), (900, 200)):
            with self.subTest(estimate=estimate):
                self.assertTrue(await provider.reconcile_output(audio, estimate))
                self.assertEqual(self.socket.sent[-1], {
                    "type": "conversation.item.truncate", "item_id": "item-a",
                    "content_index": 1, "audio_end_ms": expected,
                })
        await self.socket.feed(response("created", "b"), delta("b", OLD))
        count = len(self.socket.sent)
        self.assertTrue(await provider.reconcile_output(provider.output_audio, 90))
        self.assertEqual(len(self.socket.sent), count)

    async def test_openai_next_turn_ttl_and_natural_response_without_session_update(self):
        sid = await self.start()
        await self.socket.feed(response("created", "a"))
        expired = await self.hub.submit_nudge(sid, "expire", "too late", timing="next_turn", ttl_ms=10)
        self.assertEqual(expired.status, "accepted")
        await asyncio.sleep(0.04)
        pending = await self.hub.submit_nudge(sid, "pending", "next only", timing="next_turn", ttl_ms=1000)
        self.assertEqual(pending.status, "accepted")
        self.assertEqual(self.socket.sent, [])
        await self.socket.feed(response("done", "a"))
        self.assertEqual(self.trace, ["conversation.item.create"])
        item = self.socket.sent[-1]["item"]
        self.assertIn("next only", item["content"][0]["text"])
        self.assertNotIn("too late", str(self.socket.sent))
        self.hub.telemetry.on_provider_event.assert_any_call("nudge", {
            "session_id": sid, "request_id": "expire", "status": "accepted", "detail": "expired",
        })
        await self.socket.feed(response("created", "b"), response("done", "b"))
        self.assertEqual(self.socket.sent[-1], {"type": "conversation.item.delete", "item_id": item["id"]})
        silent = await self.hub.submit_nudge(sid, "safe", "quiet insertion", timing="next_turn", scope="session")
        self.assertEqual(silent.status, "forwarded")
        self.assertEqual(self.trace, ["conversation.item.create", "conversation.item.delete", "conversation.item.create"])

    async def test_gemini_scope_and_turn_boundaries(self):
        sid = await self.start("gemini")
        self.endpoint(udp=True)
        epoch = self.hub.stream_epoch
        with self.assertRaises(NudgeScopeError) as error:
            await self.hub.submit_nudge(sid, "invalid", "scope", scope="next_turn")
        self.assertEqual(error.exception.supported_scopes, ["session"])
        self.assertEqual(self.hub.stream_epoch, epoch)
        await self.socket.feed(gemini_audio(OLD))
        await self.wait_audio(1)

        receipt = await self.hub.submit_nudge(sid, "now", "speak now")
        self.assertEqual(receipt.status, "flush_sent")
        self.assertTrue(self.socket.sent[-1]["clientContent"]["turnComplete"])
        self.assertEqual(self.hub.stream_epoch, epoch + 1)
        sent = len(self.hub.udp_transport.audio)
        await self.socket.feed(gemini_audio(OLD, interrupted=True), gemini_audio(OLD))
        self.assertEqual(self.hub._out_buf, b"")
        await self.socket.feed(gemini_audio(OLD, turnComplete=True), gemini_audio(NEW))
        await self.wait_audio(sent + 1)
        self.assertEqual(set(self.hub.udp_transport.audio[sent]), {0x22, 0x08})

        pending = await self.hub.submit_nudge(sid, "later", "after this", timing="next_turn")
        self.assertEqual(pending.status, "accepted")
        self.assertEqual(len(self.socket.sent), 1)
        await self.socket.feed({"serverContent": {"turnComplete": True}})
        self.assertEqual(len(self.socket.sent), 2)
        self.assertIn("after this", str(self.socket.sent[-1]))
        self.assertEqual(self.hub.stream_epoch, epoch + 1)

    async def test_ws_in_flight_flush_is_ordered_and_unacknowledged(self):
        ws = self.endpoint()
        started, release = asyncio.Event(), asyncio.Event()
        async def send(_):
            started.set()
            await release.wait()
            self.trace.append("old_audio")
        ws.send_bytes.side_effect = send
        await self.hub.broadcast_audio_downlink(FRAME * 8)
        await asyncio.wait_for(started.wait(), 2)
        flushing = asyncio.create_task(flush_downlink(self.hub))
        await asyncio.sleep(0)
        self.assertEqual(self.hub._out_buf, b"")
        ws.send_text.assert_not_called()
        release.set()
        self.assertEqual(await asyncio.wait_for(flushing, 2), "flush_sent")
        self.assertEqual(self.trace, ["old_audio", "ws_flush"])
        ws.send_bytes.assert_awaited_once()

    async def test_flush_reports_repeat_failure_ws_timeout_and_local_clear(self):
        self.assertEqual(await flush_downlink(self.hub), "flush_completed")
        ws = self.endpoint(udp=True, fail_repeat=True)
        self.assertEqual(await flush_downlink(self.hub), "outcome_unknown")
        self.assertEqual(len(self.hub.udp_transport.flush_times), 2)
        self.hub.udp_peers.clear()
        never = asyncio.Event()
        async def wait(_):
            await never.wait()
        ws.send_text.side_effect = wait
        with patch("pacer.WS_SEND_TIMEOUT", 0.02):
            self.assertEqual(await flush_downlink(self.hub), "outcome_unknown")

    async def test_browser_progress_waits_for_send_and_flush_has_no_ack(self):
        entered, release, emit = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send(_):
            entered.set()
            await release.wait()
            emit.set()

        ws = Mock(send_bytes=AsyncMock(side_effect=send), send_text=AsyncMock())
        self.hub.register_ui(ws)
        stream = AudioStream(self.hub.stream_epoch, item_id="browser-item")
        await self.hub.broadcast_audio_downlink(FRAME, stream=stream)
        await asyncio.wait_for(entered.wait(), 2)
        self.assertIsNone(self.hub.playback_progress(stream))
        release.set()
        await asyncio.wait_for(emit.wait(), 2)
        for _ in range(10):
            if self.hub.playback_progress(stream) is not None:
                break
            await asyncio.sleep(0)
        self.assertEqual(self.hub.playback_progress(stream).sent_ms, 20)
        self.assertEqual(await flush_downlink(self.hub), "flush_sent")
        self.assertIsNone(self.hub.playback_progress(stream))
        ws.send_text.assert_awaited_once_with('{"type": "flush"}')

    async def test_dtmf_exclusivity_idempotent_replay_and_conflict(self):
        sid = await self.start()
        self.endpoint(udp=True)
        request = asyncio.create_task(self.hub.submit_dtmf(sid, "digits", "1"))
        await self.wait_audio(1)
        await self.hub.broadcast_audio_downlink(FRAME)
        receipt = await asyncio.wait_for(request, 2)
        self.assertEqual(receipt.status, "forwarded")
        waveform = server.generate_dtmf("1")
        frame_count = len(waveform) // server.CHUNK_FRAME_BYTES
        await self.wait_audio(frame_count + 1)
        self.assertEqual(b"".join(self.hub.udp_transport.audio), waveform + FRAME)
        self.assertIs(await self.hub.submit_dtmf(sid, "digits", "1"), receipt)
        with self.assertRaises(IdempotencyConflictError):
            await self.hub.submit_dtmf(sid, "digits", "2")
        self.assertEqual(len(self.hub.udp_transport.audio), frame_count + 1)

    async def test_stop_preempts_dtmf_and_conflicting_stop_does_not(self):
        sid = await self.start()
        self.endpoint(udp=True)
        request = asyncio.create_task(self.hub.submit_dtmf(sid, "digits", "123456"))
        await self.wait_audio(1)
        with self.assertRaises(IdempotencyConflictError):
            await self.hub.submit_stop(sid, "digits")
        await self.wait_audio(2)
        queued = asyncio.create_task(self.hub.submit_dtmf(sid, "queued", "9"))
        stop = await asyncio.wait_for(self.hub.submit_stop(sid, "stop"), 2)
        self.assertEqual((await request).status, "outcome_unknown")
        self.assertEqual((await queued).detail, "cancelled_by_stop")
        self.assertEqual(stop.status, "flush_sent")
        sent = len(self.hub.udp_transport.audio)
        self.assertLess(sent, 60)
        self.assertIs(await self.hub.submit_stop(sid, "stop"), stop)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.hub.udp_transport.audio), sent)
        self.assertIsNone(self.hub.registry.active)

    async def test_new_epoch_preempts_dtmf(self):
        sid = await self.start()
        self.endpoint(udp=True)
        request = asyncio.create_task(self.hub.submit_dtmf(sid, "digits", "123456"))
        await self.wait_audio(1)
        epoch = self.hub.stream_epoch
        interrupt = await asyncio.wait_for(self.hub.submit_interrupt(sid, "interrupt"), 2)
        self.assertEqual((await request).status, "outcome_unknown")
        self.assertEqual(interrupt.status, "flush_sent")
        self.assertEqual(self.hub.stream_epoch, epoch + 1)
        sent = len(self.hub.udp_transport.audio)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.hub.udp_transport.audio), sent)


if __name__ == "__main__":
    unittest.main()
