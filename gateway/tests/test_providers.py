"""Provider protocol and receive-loop lifecycle, with in-memory sockets only."""
import asyncio
import base64
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from audio_dsp import StreamingResampler
from providers.base import LiveCallbacks, Nudge, SessionConfig, TranscriptUpdate
from providers.gemini_live import GeminiLiveProvider
from providers.openai_realtime import OpenAIRealtimeProvider


class Socket:
    close_code = 1000
    close_reason = "closed"

    def __init__(self, messages=(), error=None):
        self.messages = iter(messages)
        self.error = error
        self.close = AsyncMock()
        self.send = AsyncMock()

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return json.dumps(next(self.messages))
        except StopIteration:
            if self.error:
                raise self.error
            raise StopAsyncIteration


def provider(cls):
    cbs = LiveCallbacks(*(AsyncMock() for _ in range(6)))
    return cls("fake-key", SessionConfig("test", "test-model", "", "test"), cbs)


def gemini_output(pcm, text, **boundary):
    return {"serverContent": {
        "modelTurn": {"parts": [{"inlineData": {
            "mimeType": "audio/pcm;rate=24000",
            "data": base64.b64encode(pcm).decode("ascii"),
        }}, {"text": text}]},
        "outputTranscription": {"text": text},
        **boundary,
    }}


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_immediate_next_turn_nudge_context_deleted_after_matching_response(self):
        p = provider(OpenAIRealtimeProvider)
        p._ws = Socket()
        p._running = p._ready = True
        p.stream_epoch = 4
        nudge = Nudge("now", "Ask for a booking", "next_turn", asyncio.get_running_loop().time() + 10)
        self.assertTrue(await p.apply_nudge(nudge))
        sent = [json.loads(call.args[0]) for call in p._ws.send.await_args_list]
        self.assertEqual([msg["type"] for msg in sent], ["conversation.item.create", "response.create"])
        item = sent[0]["item"]
        self.assertEqual(item["role"], "user")
        self.assertEqual(item["content"], [{"type": "input_text", "text": f"For the next reply only: {nudge.instruction}"}])
        self.assertEqual(p._next_context, [item["id"]])
        self.assertEqual(sent[1]["response"]["instructions"], f"test\n\n{nudge.instruction}")
        self.assertEqual(sent[1]["response"]["metadata"], {"audio_use_epoch": "4"})
        self.assertEqual(p.cfg.system_prompt, "test")
        p._ws.messages = iter([
            {"type": "response.created", "response": {"id": "reply", "metadata": {"audio_use_epoch": "4"}}},
            {"type": "response.done", "response": {"id": "older"}},
            {"type": "response.done", "response": {"id": "reply"}},
            {"type": "response.done", "response": {"id": "reply"}},
            {"type": "response.created", "response": {"id": "later"}},
            {"type": "response.done", "response": {"id": "later"}},
        ])
        await p._recv_loop()
        sent = [json.loads(call.args[0]) for call in p._ws.send.await_args_list]
        self.assertEqual(sent[2:], [{"type": "conversation.item.delete", "item_id": item["id"]}])
        self.assertEqual(p._next_context, [])
        self.assertEqual(p._response_context, [])
        await p.stop()

    async def test_openai_immediate_next_turn_nudge_send_failures_cleanup(self):
        for failed_send in (1, 2):
            for error in (OSError("send failed"), TimeoutError(), RuntimeError("unexpected"), asyncio.CancelledError()):
                with self.subTest(failed_send=failed_send, error=type(error)):
                    p = provider(OpenAIRealtimeProvider)
                    p._ws = Socket()
                    p._running = p._ready = True
                    sent = []

                    async def send(raw):
                        sent.append(json.loads(raw))
                        if len(sent) == failed_send:
                            raise error

                    p._ws.send.side_effect = send
                    nudge = Nudge("now", "next only", "next_turn", asyncio.get_running_loop().time() + 10)
                    if isinstance(error, (RuntimeError, asyncio.CancelledError)):
                        with self.assertRaises(type(error)):
                            await p.apply_nudge(nudge)
                    else:
                        self.assertFalse(await p.apply_nudge(nudge))
                    self.assertEqual(p._next_context, [])
                    self.assertEqual(p._response_context, [])
                    self.assertIsNone(p._expected_nudge_epoch)
                    self.assertFalse(p._waiting_for_response)
                    self.assertEqual(sent[-1], {"type": "conversation.item.delete", "item_id": sent[0]["item"]["id"]})
                    if failed_send == 1:
                        self.assertNotIn("response.create", [msg["type"] for msg in sent])
                    await p.stop()

    async def test_openai_nudge_failure_after_context_transferred_to_response(self):
        p = provider(OpenAIRealtimeProvider)
        p._ws = Socket()
        p._running = p._ready = True

        async def create(response):
            p._response_context, p._next_context = p._next_context, []
            return False

        with patch.object(p, "_create_response", side_effect=create):
            self.assertFalse(await p.apply_nudge(Nudge("n", "next only", "next_turn", 1)))
        self.assertEqual(p._next_context, [])
        self.assertEqual(p._response_context, [])
        self.assertEqual(json.loads(p._ws.send.await_args_list[-1].args[0])["type"], "conversation.item.delete")
        await p.stop()

    @patch.dict("os.environ", {}, clear=True)
    def test_gemini_setup_uses_websocket_camelcase_vad_fields(self):
        setup = provider(GeminiLiveProvider)._build_setup_msg()["setup"]
        self.assertEqual(setup["realtimeInputConfig"], {
            "automaticActivityDetection": {
                "startOfSpeechSensitivity": "START_SENSITIVITY_LOW",
                "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
                "prefixPaddingMs": 200,
                "silenceDurationMs": 500,
            }})
        self.assertEqual(setup["generationConfig"]["responseModalities"], ["AUDIO"])
        self.assertIn("speechConfig", setup["generationConfig"])
        self.assertNotIn("realtime_input_config", setup)

    def test_gemini_vad_env_overrides(self):
        for sensitivity in ("LOW", "HIGH", "UNSPECIFIED"):
            with self.subTest(sensitivity=sensitivity), patch.dict("os.environ", {
                "GEMINI_VAD_START_SENSITIVITY": f"START_SENSITIVITY_{sensitivity}",
                "GEMINI_VAD_END_SENSITIVITY": f"END_SENSITIVITY_{sensitivity}",
                "GEMINI_VAD_SILENCE_MS": "800",
                "GEMINI_VAD_PREFIX_PADDING_MS": "350",
            }, clear=True):
                vad = provider(GeminiLiveProvider)._build_setup_msg()["setup"]["realtimeInputConfig"]
                self.assertEqual(vad["automaticActivityDetection"], {
                    "startOfSpeechSensitivity": f"START_SENSITIVITY_{sensitivity}",
                    "endOfSpeechSensitivity": f"END_SENSITIVITY_{sensitivity}",
                    "silenceDurationMs": 800,
                    "prefixPaddingMs": 350,
                })

    def test_gemini_vad_invalid_env_values_use_defaults(self):
        for value in ("", "invalid", "low", "NaN", "Infinity", "500.5"):
            with self.subTest(value=value), patch.dict("os.environ", {
                "GEMINI_VAD_START_SENSITIVITY": value,
                "GEMINI_VAD_END_SENSITIVITY": value,
                "GEMINI_VAD_SILENCE_MS": value,
                "GEMINI_VAD_PREFIX_PADDING_MS": value,
            }, clear=True):
                vad = provider(GeminiLiveProvider)._build_setup_msg()["setup"]["realtimeInputConfig"]
                self.assertEqual(vad["automaticActivityDetection"], {
                    "startOfSpeechSensitivity": "START_SENSITIVITY_LOW",
                    "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
                    "silenceDurationMs": 500,
                    "prefixPaddingMs": 200,
                })
        with patch.dict("os.environ", {
            "GEMINI_VAD_START_SENSITIVITY": "END_SENSITIVITY_LOW",
            "GEMINI_VAD_END_SENSITIVITY": "START_SENSITIVITY_LOW",
        }, clear=True):
            vad = provider(GeminiLiveProvider)._build_setup_msg()["setup"]["realtimeInputConfig"]
            self.assertEqual(vad["automaticActivityDetection"]["startOfSpeechSensitivity"],
                             "START_SENSITIVITY_LOW")
            self.assertEqual(vad["automaticActivityDetection"]["endOfSpeechSensitivity"],
                             "END_SENSITIVITY_HIGH")

    def test_gemini_vad_duration_env_values_are_clamped(self):
        for value, silence, padding in ((-1, 200, 0), (0, 200, 0), (200, 200, 200),
                                       (1000, 1000, 1000), (3000, 3000, 1000), (9999, 3000, 1000)):
            with self.subTest(value=value), patch.dict("os.environ", {
                "GEMINI_VAD_SILENCE_MS": str(value),
                "GEMINI_VAD_PREFIX_PADDING_MS": str(value),
            }, clear=True):
                vad = provider(GeminiLiveProvider)._build_setup_msg()["setup"]["realtimeInputConfig"]
                self.assertEqual(vad["automaticActivityDetection"]["silenceDurationMs"], silence)
                self.assertEqual(vad["automaticActivityDetection"]["prefixPaddingMs"], padding)

    def test_openai_semantic_vad_medium(self):
        session = provider(OpenAIRealtimeProvider)._build_session_update()["session"]
        self.assertEqual(session["audio"]["input"]["turn_detection"], {
            "type": "semantic_vad", "eagerness": "medium",
            "create_response": True, "interrupt_response": True})

    async def test_gemini_start_waits_for_setup_complete_before_accepting_preroll(self):
        p = provider(GeminiLiveProvider)
        class WaitingSocket(Socket):
            async def __anext__(self):
                await asyncio.Event().wait()

        ws = WaitingSocket()
        ack = asyncio.Queue()
        ws.recv = ack.get
        with patch("providers.gemini_live.websockets.connect", AsyncMock(return_value=ws)):
            start = asyncio.create_task(p.start())
            for _ in range(4):
                await asyncio.sleep(0)
            self.assertFalse(start.done())
            self.assertIsNone(p._rx_task)
            await p.send_audio_16k(bytes(640))
            await p.send_text_nudge("synthetic opening")
            self.assertEqual(len(ws.send.call_args_list), 1)
            self.assertIn("setup", json.loads(ws.send.call_args.args[0]))
            await ack.put(json.dumps({"setupComplete": {}}))
            await asyncio.wait_for(start, .5)
            await p.send_audio_16k(bytes(640))
            self.assertIn("realtimeInput", json.loads(ws.send.call_args.args[0]))
            await p.stop()
            p.cbs.on_disconnect.assert_not_awaited()

    async def test_gemini_setup_rejection_propagates_before_receive_loop_or_audio(self):
        p = provider(GeminiLiveProvider)
        ws = Socket()
        ws.recv = AsyncMock(return_value=json.dumps({"error": {"message": "invalid setup"}}))
        with patch("providers.gemini_live.websockets.connect", AsyncMock(return_value=ws)):
            with self.assertRaisesRegex(RuntimeError, "invalid setup"):
                await p.start()
        self.assertIsNone(p._rx_task)
        self.assertEqual(ws.send.await_count, 1)
        await p.stop()
        ws.close.assert_awaited_once()

    async def test_gemini_caller_barge_in_allows_next_turn_without_turn_complete(self):
        old, stale, new = (sample * 5 for sample in (b"\x11\x04", b"\x33\x0c", b"\x22\x08"))
        for stale_packet in (False, True):
            for turn_complete in (False, True):
                for metadata in (False, True):
                    with self.subTest(stale_packet=stale_packet, turn_complete=turn_complete, metadata=metadata):
                        p = provider(GeminiLiveProvider)
                        p.cbs.on_audio_stream = AsyncMock()
                        if metadata:
                            p.cbs.on_transcript_metadata = AsyncMock()
                        interrupted = {"serverContent": {"interrupted": True}}
                        if stale_packet:
                            interrupted = gemini_output(stale, "STALE", interrupted=True)
                        if turn_complete:
                            interrupted["serverContent"]["turnComplete"] = True
                        p._ws = Socket([
                            gemini_output(old, "Old"), interrupted, gemini_output(new, "New"),
                        ])
                        p._running = True
                        with patch.object(p._resampler_24_to_16, "reset", wraps=p._resampler_24_to_16.reset) as reset:
                            await p._recv_loop()
                        reset.assert_called()
                        p.cbs.on_flush.assert_awaited_once_with()
                        self.assertFalse(p._blocked_turn)
                        self.assertTrue(p._turn_active)
                        self.assertEqual(p._turn_number, 1)
                        audio = p.cbs.on_audio_stream.await_args_list
                        self.assertEqual(len(audio), 2)
                        self.assertEqual([item.args[1].response_id for item in audio], ["gemini-0", "gemini-1"])
                        self.assertEqual(audio[1].args[0], StreamingResampler(24000, 16000).process(new))
                        self.assertEqual([item.args for item in p.cbs.on_transcript.await_args_list], [
                            ("ai", "Old", False), ("ai", "Old", False), ("ai", "", True),
                            ("ai", "New", False), ("ai", "New", False),
                        ])
                        if metadata:
                            updates = [item.args[0] for item in p.cbs.on_transcript_metadata.await_args_list]
                            expected = [TranscriptUpdate("assistant", "Old", mode="snapshot")]
                            if turn_complete:
                                expected.append(TranscriptUpdate("caller", "", final=True))
                            expected.extend([
                                TranscriptUpdate("assistant", "", final=True),
                                TranscriptUpdate("assistant", "New", mode="snapshot"),
                            ])
                            self.assertEqual(updates, expected)
                        p.cbs.on_disconnect.assert_awaited_once_with("remote connection closed: 1000 closed")

    async def test_gemini_caller_barge_in_without_transcription_ends_turn(self):
        p = provider(GeminiLiveProvider)
        p.cbs.on_transcript_metadata = AsyncMock()
        p._ws = Socket([{"serverContent": {"interrupted": True}}])
        p._running = p._turn_active = True
        await p._recv_loop()
        self.assertFalse(p._turn_active)
        self.assertFalse(p._blocked_turn)
        self.assertEqual(p._turn_number, 1)
        p.cbs.on_flush.assert_awaited_once_with()
        p.cbs.on_transcript.assert_not_awaited()
        p.cbs.on_transcript_metadata.assert_not_awaited()

    async def test_gemini_caller_barge_in_preserves_input_and_drains_deferred_nudge(self):
        p = provider(GeminiLiveProvider)
        p.cbs.on_transcript_metadata = AsyncMock()
        p._ws = Socket([
            {"serverContent": {"outputTranscription": {"text": "Old"}}},
            {"serverContent": {"interrupted": True, "interimInputTranscription": {"text": "Wait"}}},
        ])
        p._running = p._ready = p._turn_active = True
        nudge = Nudge("later", "be concise", "session", asyncio.get_running_loop().time() + 10)
        self.addAsyncCleanup(p.stop)
        self.assertEqual(await p.defer_nudge(nudge), "accepted")
        p._ws.send.assert_not_awaited()
        await p._recv_loop()
        p._ws.send.assert_awaited_once()
        self.assertIn("be concise", p._ws.send.call_args.args[0])
        self.assertFalse(p._pending_nudges)
        self.assertFalse(p._blocked_turn)
        self.assertTrue(p._turn_active)  # The deferred nudge started a new turn.
        self.assertEqual(p._turn_number, 1)
        self.assertEqual([item.args[0] for item in p.cbs.on_transcript_metadata.await_args_list], [
            TranscriptUpdate("assistant", "Old", mode="snapshot"),
            TranscriptUpdate("caller", "Wait", mode="snapshot"),
            TranscriptUpdate("assistant", "", final=True),
        ])

    async def test_gemini_explicit_cut_keeps_stale_output_blocked_until_turn_complete(self):
        old, new = b"\x11\x04" * 5, b"\x22\x08" * 5
        for state in ("_cutting_output", "_blocked_turn", "_replacement_pending"):
            with self.subTest(state=state):
                p = provider(GeminiLiveProvider)
                p.cbs.on_audio_stream = AsyncMock()
                p._running = p._turn_active = True
                setattr(p, state, True)
                blocked = []

                def messages():
                    yield gemini_output(old, "STALE", interrupted=True)
                    blocked.append(p._blocked_turn)
                    p.end_output_cut()
                    yield gemini_output(old, "STALE")
                    blocked.append(p._blocked_turn)
                    yield gemini_output(old, "STALE", turnComplete=True)
                    blocked.append(p._blocked_turn)
                    yield gemini_output(new, "New")

                p._ws = Socket(messages())
                await p._recv_loop()
                self.assertEqual(blocked, [True, True, False])
                p.cbs.on_flush.assert_not_awaited()
                p.cbs.on_audio_stream.assert_awaited_once()
                pcm, stream = p.cbs.on_audio_stream.call_args.args
                self.assertEqual(pcm, StreamingResampler(24000, 16000).process(new))
                self.assertEqual(stream.response_id, "gemini-1")
                self.assertEqual([item.args for item in p.cbs.on_transcript.await_args_list], [
                    ("ai", "", True), ("ai", "New", False), ("ai", "New", False),
                ])
                p.cbs.on_disconnect.assert_awaited_once_with("remote connection closed: 1000 closed")

    async def test_remote_close_and_inactivity_notify_once_and_can_stop_from_callback(self):
        for cls in (GeminiLiveProvider, OpenAIRealtimeProvider):
            for error in (None, RuntimeError("1008 Session closed due to client inactivity")):
                with self.subTest(cls=cls, error=error):
                    p = provider(cls)
                    p._ws = ws = Socket(error=error)
                    p._running = True
                    reasons = []

                    async def disconnected(reason):
                        reasons.append(reason)
                        await p.stop()

                    p.cbs.on_disconnect.side_effect = disconnected
                    p._rx_task = asyncio.create_task(p._recv_loop())
                    await asyncio.wait_for(p._rx_task, .5)
                    self.assertEqual(len(reasons), 1)
                    self.assertIn("1008" if error else "1000", reasons[0])
                    self.assertFalse(p._running)
                    self.assertIsNone(p._ws)
                    self.assertIsNone(p._rx_task)
                    ws.close.assert_awaited_once()

    async def test_intentional_stop_does_not_report_unexpected_disconnect(self):
        class WaitingSocket(Socket):
            async def __anext__(self):
                await asyncio.Event().wait()

        for cls in (GeminiLiveProvider, OpenAIRealtimeProvider):
            p = provider(cls)
            p._running = True
            p._ws = WaitingSocket()
            p._rx_task = asyncio.create_task(p._recv_loop())
            await asyncio.sleep(0)
            await asyncio.wait_for(p.stop(), .5)
            p.cbs.on_disconnect.assert_not_awaited()
            self.assertFalse(p._running)

    async def test_provider_error_payload_is_fatal(self):
        for cls, message in (
            (GeminiLiveProvider, {"error": {"message": "invalid setup"}}),
            (OpenAIRealtimeProvider, {"type": "error", "error": {"message": "invalid session"}}),
        ):
            p = provider(cls)
            p._ws = Socket([message])
            p._running = True
            await p._recv_loop()
            p.cbs.on_disconnect.assert_awaited_once()
            self.assertIn("invalid", p.cbs.on_disconnect.call_args.args[0])
            await p.stop()

    async def test_openai_cancel_race_is_not_fatal(self):
        p = provider(OpenAIRealtimeProvider)
        p._ws = Socket([{"type": "error", "error": {"code": "response_cancel_not_active"}}])
        p._running = True
        await p._recv_loop()
        self.assertIn("remote connection closed", p.cbs.on_disconnect.call_args.args[0])
        await p.stop()

class ProviderHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_and_setup_timeout_and_cancellation_cleanup(self):
        for cls, module in ((GeminiLiveProvider, 'gemini_live'), (OpenAIRealtimeProvider, 'openai_realtime')):
            for stage in ('connect', 'setup', 'cancel'):
                with self.subTest(provider=module, stage=stage):
                    p = provider(cls)
                    p.CONNECT_TIMEOUT = .03
                    entered = asyncio.Event()
                    ws = Socket()
                    async def wait(*args, **kwargs):
                        entered.set()
                        await asyncio.Event().wait()
                    ws.recv = wait
                    connect = AsyncMock(side_effect=wait) if stage == 'connect' else AsyncMock(return_value=ws)
                    with patch(f'providers.{module}.websockets.connect', connect):
                        task = asyncio.create_task(p.start())
                        await asyncio.wait_for(entered.wait(), .5)
                        if stage == 'cancel':
                            task.cancel()
                        with self.assertRaises(asyncio.CancelledError if stage == 'cancel' else asyncio.TimeoutError):
                            await task
                    self.assertFalse(p._running)
                    self.assertIsNone(p._ws)
                    self.assertIsNone(p._rx_task)
                    if stage != 'connect':
                        ws.close.assert_awaited_once()
                    p.cbs.on_disconnect.assert_not_awaited()

    async def test_closed_socket_sends_and_send_timeout_are_safe(self):
        from websockets.exceptions import ConnectionClosedOK
        for cls in (GeminiLiveProvider, OpenAIRealtimeProvider):
            for error in (ConnectionClosedOK(None, None), OSError('socket closing')):
                p = provider(cls)
                p._ws = Socket()
                p._ws.send.side_effect = error
                p._running = p._ready = p._response_active = True
                await p.send_audio_16k(bytes(640))
                await p.send_text_nudge('synthetic nudge')
                p._response_active = True
                await p.cancel_response()
                await p.stop()
                await p.send_audio_16k(bytes(640))
                await p.send_text_nudge('already stopped')
            p = provider(cls)
            p.SEND_TIMEOUT = .01
            p._ws = Socket()
            p._running = p._ready = True
            async def blocked(_):
                await asyncio.Event().wait()
            p._ws.send.side_effect = blocked
            await asyncio.wait_for(p.send_text_nudge('timeout'), .2)
            await p.stop()

    async def test_openai_waits_for_updated_and_rejects_setup_error(self):
        p = provider(OpenAIRealtimeProvider)
        ws = Socket()
        queue = asyncio.Queue()
        ws.recv = queue.get
        async def blocked():
            await asyncio.Event().wait()
        ws.__class__ = type('WaitingSocket', (Socket,), {'__anext__': lambda self: blocked()})
        with patch('providers.openai_realtime.websockets.connect', AsyncMock(return_value=ws)):
            task = asyncio.create_task(p.start())
            await queue.put(json.dumps({'type': 'session.created'}))
            await asyncio.sleep(0)
            self.assertFalse(task.done())
            await queue.put(json.dumps({'type': 'session.updated'}))
            await asyncio.wait_for(task, .5)
            self.assertIsNotNone(p._rx_task)
            await p.stop()
        p = provider(OpenAIRealtimeProvider)
        ws = Socket()
        ws.recv = AsyncMock(return_value=json.dumps({'type':'error', 'error':{'message':'bad config'}}))
        with patch('providers.openai_realtime.websockets.connect', AsyncMock(return_value=ws)):
            with self.assertRaisesRegex(RuntimeError, 'bad config'):
                await p.start()
        ws.close.assert_awaited_once()
        self.assertIsNone(p._ws)


if __name__ == "__main__":
    unittest.main()
