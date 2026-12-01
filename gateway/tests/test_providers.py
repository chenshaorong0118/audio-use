"""Provider protocol and receive-loop lifecycle, with in-memory sockets only."""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from providers.base import LiveCallbacks, SessionConfig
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


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def test_gemini_setup_uses_websocket_camelcase_vad_fields(self):
        setup = provider(GeminiLiveProvider)._build_setup_msg()["setup"]
        self.assertEqual(setup["realtimeInputConfig"], {
            "automaticActivityDetection": {
                "startOfSpeechSensitivity": "START_SENSITIVITY_LOW",
                "endOfSpeechSensitivity": "END_SENSITIVITY_LOW",
                "prefixPaddingMs": 200,
                "silenceDurationMs": 700,
            }})
        self.assertEqual(setup["generationConfig"]["responseModalities"], ["AUDIO"])
        self.assertIn("speechConfig", setup["generationConfig"])
        self.assertNotIn("realtime_input_config", setup)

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
