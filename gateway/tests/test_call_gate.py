import asyncio
import os
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ["AUDIO_USE_DISABLE_LOGS"] = "1"

import server
from providers import LiveProvider, SessionConfig
from test_answer_detector import melody, room, speech


OPENING_NUDGE = "电话刚刚接通，现在请立刻自然地开口说你的第一句开场白。"
PCM = b"\x00\x04" * 320


def websocket(messages=()):
    return Mock(
        accept=AsyncMock(),
        receive=AsyncMock(side_effect=[*messages, {"type": "websocket.disconnect"}]),
        send_text=AsyncMock(),
        send_bytes=AsyncMock(),
        client=SimpleNamespace(host="127.0.0.1"),
    )


def command(cmd, **kwargs):
    return {"text": json.dumps({"cmd": cmd, **kwargs})}


class CallGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch.object(server, "CallTelemetry"):
            self.hub = server.CallHub()
        self.global_hub = patch.object(server, "hub", self.hub)
        self.global_hub.start()
        self.addCleanup(self.global_hub.stop)
        self.factory = patch.object(server, "GeminiLiveProvider", side_effect=self.make_provider)
        self.factory.start()
        self.addCleanup(self.factory.stop)
        token_env = patch.dict(server.os.environ, {"GATEWAY_TOKEN": ""})
        token_env.start()
        self.addCleanup(token_env.stop)
        agc = patch.object(self.hub.uplink_agc, "process", side_effect=lambda data, **kw: data)
        agc.start()
        self.addCleanup(agc.stop)
        self.hub._out_event = asyncio.Event()
        self.hub._ensure_pacer = Mock()  # Inspect the queue without starting background playback.
        self.ui = websocket()
        self.monitor = websocket()
        self.hub.ui_clients.add(self.ui)
        self.hub.monitor_clients.add(self.monitor)
        self.cfg = SessionConfig("gemini", "test-model", "test-voice", "test-prompt")
        self.providers = []

    def make_provider(self, api_key, cfg, cbs):
        provider = Mock(spec=LiveProvider)
        provider.cbs = cbs
        self.providers.append(provider)
        return provider

    def events(self):
        return [json.loads(args.args[0]) for args in self.ui.send_text.call_args_list]

    async def start(self, **kwargs):
        await self.hub.start_session(self.cfg, **kwargs)
        return self.providers[-1]

    async def test_armed_session_prewarms_provider_but_blocks_audio_and_keeps_monitor(self):
        provider = await self.start()
        provider.start.assert_awaited_once()
        self.assertEqual(self.hub.call_state, "armed")
        self.assertEqual(self.hub.gate_mode, "auto_smart")
        self.assertTrue(self.hub.wait_for_answer)
        self.assertFalse(self.hub.ai_speak_first)

        await self.hub.forward_uplink(PCM)
        await provider.cbs.on_audio_16k(PCM)
        await self.hub.broadcast_audio_downlink(PCM)

        provider.send_audio_16k.assert_not_awaited()
        provider.send_text_nudge.assert_not_awaited()
        self.monitor.send_bytes.assert_awaited_once_with(b"\x01" + PCM)
        self.assertEqual(self.hub._out_buf, b"")
        self.hub._ensure_pacer.assert_not_called()
        self.hub.telemetry.on_ai_audio_enqueued.assert_not_called()

    async def test_manual_activation_resets_agc_opens_audio_and_nudges_once(self):
        provider = await self.start(ai_speak_first=True)
        with patch.object(self.hub.uplink_agc, "reset", wraps=self.hub.uplink_agc.reset) as reset:
            await self.hub.activate_call("manual")
            await self.hub.activate_call("manual")
            reset.assert_called_once()

        self.assertEqual(self.hub.call_state, "live")
        self.assertIn({"type": "call_state", "state": "live", "trigger": "manual"}, self.events())
        self.assertTrue(any(e["type"] == "status" and "manual" in e["message"] for e in self.events()))
        provider.send_text_nudge.assert_awaited_once_with(OPENING_NUDGE)
        await self.hub.forward_uplink(PCM)
        provider.send_audio_16k.assert_awaited_once_with(PCM)
        await provider.cbs.on_audio_16k(PCM)
        self.assertEqual(self.hub._out_buf, PCM)

    async def test_smart_gate_ignores_mic_rising_edges_until_answer_command(self):
        provider = await self.start(ai_speak_first=True)
        self.hub.register_endpoint(websocket(), "sticks3")
        for mic_active in (False, True, False, True):
            await self.hub.handle_heartbeat("sticks3", {"mic_active": mic_active})
            self.assertEqual(self.hub.call_state, "armed")
            await self.hub.forward_uplink(PCM)
            await provider.cbs.on_audio_16k(PCM)

        self.assertEqual(self.hub.gate_mode, "auto_smart")
        provider.send_audio_16k.assert_not_awaited()
        provider.send_text_nudge.assert_not_awaited()
        self.assertEqual(self.hub._out_buf, b"")
        self.assertEqual(self.monitor.send_bytes.await_count, 4)

        await server.ws_ui(websocket([command("call_answered")]))
        self.assertEqual(self.hub.call_state, "live")
        provider.send_text_nudge.assert_awaited_once_with(OPENING_NUDGE)
        await self.hub.forward_uplink(PCM)
        provider.send_audio_16k.assert_awaited_once_with(PCM)

    async def test_auto_mic_active_endpoint_rising_edge_activates_and_nudges(self):
        provider = await self.start(ai_speak_first=True, gate_mode="auto_mic")
        self.hub.register_endpoint(websocket(), "sticks3")
        await self.hub.handle_heartbeat("sticks3", {"type": "status", "mic_active": False})
        self.assertEqual(self.hub.call_state, "armed")
        await self.hub.handle_heartbeat("sticks3", {"type": "status", "mic_active": True})
        await self.hub.handle_heartbeat("sticks3", {"type": "status", "mic_active": True})

        self.assertEqual(self.hub.call_state, "live")
        self.assertIn({"type": "call_state", "state": "live", "trigger": "mic_active"}, self.events())
        provider.send_text_nudge.assert_awaited_once_with(OPENING_NUDGE)
        await self.hub.forward_uplink(PCM)
        provider.send_audio_16k.assert_awaited_once_with(PCM)

    async def test_first_true_inactive_endpoint_and_partial_status_do_not_activate(self):
        await self.start(gate_mode="auto_mic")
        self.hub.register_endpoint(websocket(), "sticks3")
        self.hub.register_endpoint(websocket(), "desktop")
        await self.hub.handle_heartbeat("sticks3", {"mic_active": True})
        await self.hub.handle_heartbeat("desktop", {"mic_active": False})
        await self.hub.handle_heartbeat("desktop", {"mic_active": True})
        await self.hub.handle_heartbeat("sticks3", {"rssi": -50})
        await self.hub.handle_heartbeat("sticks3", {"mic_active": True})
        self.assertEqual(self.hub.call_state, "armed")
        await self.hub.handle_heartbeat("sticks3", {"mic_active": False})
        await self.hub.handle_heartbeat("sticks3", {"rssi": -50})
        await self.hub.handle_heartbeat("sticks3", {"mic_active": True})
        self.assertEqual(self.hub.call_state, "live")

    async def test_device_websocket_gates_audio_and_handles_answer_heartbeat(self):
        provider = await self.start(ai_speak_first=True, gate_mode="auto_mic")
        ws = websocket([
            {"text": json.dumps({"type": "status", "mic_active": False})},
            {"bytes": b"\x01" + PCM},
            {"text": json.dumps({"type": "status", "mic_active": True})},
            {"bytes": b"\x01" + PCM},
        ])
        await server.ws_device(ws, token="", id="sticks3")
        self.assertEqual(self.hub.call_state, "live")
        provider.send_audio_16k.assert_awaited_once()
        self.assertEqual(self.monitor.send_bytes.await_count, 2)
        provider.send_text_nudge.assert_awaited_once_with(OPENING_NUDGE)

    async def test_ui_start_defaults_and_manual_answer_command_gate_browser_audio(self):
        ws = websocket([
            command("start", provider="gemini", model="test-model"),
            {"bytes": b"\x01" + PCM},
            command("call_answered"),
            {"bytes": b"\x01" + PCM},
        ])
        await server.ws_ui(ws)
        provider = self.providers[-1]
        self.assertTrue(self.hub.wait_for_answer)
        self.assertEqual(self.hub.gate_mode, "auto_smart")
        self.assertFalse(self.hub.ai_speak_first)
        self.assertEqual(self.hub.call_state, "live")
        provider.send_audio_16k.assert_awaited_once_with(PCM)
        provider.send_text_nudge.assert_not_awaited()
        self.assertEqual(self.monitor.send_bytes.await_count, 2)
        init = json.loads(ws.send_text.call_args_list[0].args[0])
        self.assertEqual(init["call_state"], "idle")
        self.assertEqual(init["gate_mode"], "auto_smart")

    async def test_ui_start_accepts_auto_mic_mode(self):
        await server.ws_ui(websocket([
            command("start", provider="gemini", model="test-model", gate_mode="auto_mic"),
        ]))
        self.assertEqual(self.hub.gate_mode, "auto_mic")
        self.hub.register_endpoint(websocket(), "sticks3")
        await self.hub.handle_heartbeat("sticks3", {"mic_active": False})
        await self.hub.handle_heartbeat("sticks3", {"mic_active": True})
        self.assertEqual(self.hub.call_state, "live")

    async def test_ui_start_options_allow_immediate_live_audio_and_opening(self):
        ws = websocket([
            command("start", provider="gemini", model="test-model",
                    wait_for_answer=False, ai_speak_first=True),
            {"bytes": b"\x01" + PCM},
        ])
        await server.ws_ui(ws)
        self.assertFalse(self.hub.wait_for_answer)
        self.assertTrue(self.hub.ai_speak_first)
        self.assertEqual(self.hub.call_state, "live")
        self.providers[-1].send_audio_16k.assert_awaited_once_with(PCM)
        self.providers[-1].send_text_nudge.assert_awaited_once_with(OPENING_NUDGE)

    async def test_udp_blocks_ringing_even_if_answered_before_queue_is_consumed(self):
        provider = await self.start()
        self.hub.register_endpoint(websocket(), "sticks3")
        protocol = server.UdpAudioProtocol(asyncio.get_running_loop())
        try:
            def uplink(seq):
                protocol.datagram_received(
                    server.UDP_AUDIO_HDR.pack(server.UDP_MAGIC, server.UDP_TYPE_UPLINK, 0, seq) + PCM,
                    ("127.0.0.1", 9000),
                )

            uplink(1)
            await asyncio.sleep(0)
            provider.send_audio_16k.assert_not_awaited()
            self.assertEqual(self.monitor.send_bytes.await_count, 1)
            uplink(2)  # Still queued ringing at the instant the call is answered.
            await self.hub.activate_call("manual")
            await asyncio.sleep(0)
            provider.send_audio_16k.assert_not_awaited()
            uplink(3)
            await asyncio.sleep(0)
            provider.send_audio_16k.assert_awaited_once()
            self.assertEqual(self.monitor.send_bytes.await_count, 3)
        finally:
            protocol._consumer.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await protocol._consumer

    async def test_rearm_flushes_queued_speech_mutes_and_allows_another_manual_answer(self):
        provider = await self.start(ai_speak_first=True)
        await self.hub.activate_call("manual")
        await provider.cbs.on_audio_16k(PCM)
        ws = websocket([command("arm_call")])
        await server.ws_ui(ws)
        self.assertEqual(self.hub.call_state, "armed")
        self.assertEqual(self.hub._out_buf, b"")
        provider.cancel_response.assert_awaited_once()
        await provider.cbs.on_audio_16k(PCM)
        await self.hub.forward_uplink(PCM)
        self.assertEqual(self.hub._out_buf, b"")
        provider.send_audio_16k.assert_not_awaited()
        await self.hub.activate_call("manual")
        self.assertEqual(provider.send_text_nudge.await_count, 2)
        provider.start.assert_awaited_once()

    async def test_stop_publishes_idle_and_ignores_late_provider_audio(self):
        provider = await self.start(wait_for_answer=False)
        await provider.cbs.on_audio_16k(PCM)
        await self.hub.stop_session()
        self.assertEqual(self.hub.call_state, "idle")
        self.assertIsNone(self.hub.provider)
        self.assertEqual(self.hub._out_buf, b"")
        provider.stop.assert_awaited_once()
        self.assertIn({"type": "call_state", "state": "idle"}, self.events())
        await provider.cbs.on_audio_16k(PCM)
        await self.hub.activate_call("manual")
        self.assertEqual(self.hub.call_state, "idle")
        self.assertEqual(self.hub._out_buf, b"")

    async def test_smart_speech_preroll_is_forwarded_once_without_opening_nudge(self):
        provider = await self.start(ai_speak_first=True)
        greeting = speech(.6)
        await self.hub.forward_uplink(greeting, timestamp=0)
        self.assertEqual(self.hub.call_state, "live")
        audio = b"".join(call.args[0] for call in provider.send_audio_16k.call_args_list)
        self.assertEqual(audio, greeting)
        provider.send_text_nudge.assert_not_awaited()
        self.assertEqual(self.monitor.send_bytes.await_count, 1)

    async def test_smart_ring_filter_and_split_ws_frames_preserve_first_greeting(self):
        provider = await self.start()
        ring = melody(3)
        for i in range(0, len(ring), 640):
            await self.hub.forward_uplink(ring[i:i + 640], timestamp=i / 32000)
        self.assertEqual(self.hub.call_state, "armed")
        provider.send_audio_16k.assert_not_awaited()
        greeting = speech(.6)
        # Binary WS payloads need not end on a 20 ms frame boundary.
        start = len(ring) / 32000
        await self.hub.forward_uplink(greeting[:319], timestamp=start)
        self.assertEqual(self.hub.call_state, "armed")
        await self.hub.forward_uplink(greeting[319:], timestamp=start + .01)
        self.assertEqual(self.hub.call_state, "live")
        audio = b"".join(call.args[0] for call in provider.send_audio_16k.call_args_list)
        self.assertTrue(audio.endswith(greeting))
        self.assertLessEqual(len(audio), len(greeting) + 16000)
        self.assertIn({"type": "call_state", "state": "live", "trigger": "auto_speech"}, self.events())

    async def test_manual_mode_ignores_actual_speech_until_override(self):
        provider = await self.start(gate_mode="manual")
        await self.hub.forward_uplink(speech())
        self.assertEqual(self.hub.call_state, "armed")
        provider.send_audio_16k.assert_not_awaited()
        await self.hub.activate_call("manual")
        await self.hub.forward_uplink(PCM)
        provider.send_audio_16k.assert_awaited_once_with(PCM)

    async def test_smart_silent_answer_opens_from_room_tone_after_ring_gap(self):
        provider = await self.start()
        ring = melody(2)
        await self.hub.forward_uplink(ring, timestamp=0)
        self.assertEqual(self.hub.call_state, "armed")
        provider.send_audio_16k.assert_not_awaited()
        await self.hub.forward_uplink(room(3.2), timestamp=len(ring) / 32000)
        self.assertEqual(self.hub.call_state, "live")
        self.assertIn({"type": "call_state", "state": "live", "trigger": "auto_ring_stop"}, self.events())
        self.assertTrue(provider.send_audio_16k.await_count)

    async def test_smart_udp_auto_answer_preserves_already_queued_speech(self):
        provider = await self.start()
        self.hub.register_endpoint(websocket(), "sticks3")
        protocol = server.UdpAudioProtocol(asyncio.get_running_loop())
        greeting = speech(.6)
        try:
            with patch.object(self.hub.uplink_agc, "process", side_effect=lambda data: data):
                for seq, i in enumerate(range(0, len(greeting), 640)):
                    protocol.datagram_received(
                        server.UDP_AUDIO_HDR.pack(server.UDP_MAGIC, server.UDP_TYPE_UPLINK, 0, seq)
                        + greeting[i:i + 640], ("127.0.0.1", 9000))
            await asyncio.sleep(0)
            self.assertEqual(self.hub.call_state, "live")
            audio = b"".join(call.args[0] for call in provider.send_audio_16k.call_args_list)
            self.assertEqual(audio, greeting)
            self.assertEqual(self.monitor.send_bytes.await_count, len(greeting) // 640)
        finally:
            protocol._consumer.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await protocol._consumer

    async def test_device_websocket_smart_speech_and_browser_smart_speech(self):
        for device in (True, False):
            with self.subTest(device=device):
                provider = await self.start()
                ws = websocket([{"bytes": b"\x01" + speech()}])
                if device:
                    await server.ws_device(ws, token="", id="sticks3")
                else:
                    await server.ws_ui(ws)
                self.assertEqual(self.hub.call_state, "live")
                self.assertTrue(provider.send_audio_16k.await_count)

    async def test_smart_lifecycle_discards_preroll_and_previous_session_audio(self):
        provider = await self.start()
        old_generation = self.hub._call_generation
        await self.hub.forward_uplink(speech(.12), timestamp=0)
        await self.hub.arm_call()
        self.assertEqual(self.hub.answer_detector.take_preroll(), b"")
        self.assertFalse(self.hub.answer_detector.ringtone_heard)
        await self.hub.forward_uplink(speech(), old_generation, 1)
        self.assertEqual(self.hub.call_state, "armed")
        provider.send_audio_16k.assert_not_awaited()
        await self.hub.forward_uplink(speech(), timestamp=2)
        self.assertEqual(self.hub.call_state, "live")
        await self.hub.stop_session()
        self.assertFalse(self.hub.answer_detector.activated)
        self.assertEqual(self.hub.answer_detector.take_preroll(), b"")
        await self.start()
        self.assertEqual(self.hub.call_state, "armed")
        self.assertEqual(self.hub._answer_pending, b"")

    async def test_defaults_and_reconnecting_ui_include_current_gate_state(self):
        self.assertEqual((await server.defaults())["gate_mode"], "auto_smart")
        for gate_mode in ("auto_smart", "auto_mic", "manual"):
            with self.subTest(gate_mode=gate_mode):
                await self.start(gate_mode=gate_mode)
                defaults = await server.defaults()
                self.assertEqual(defaults["call_state"], "armed")
                self.assertEqual(defaults["gate_mode"], gate_mode)
                ws = websocket()
                await server.ws_ui(ws)
                init = json.loads(ws.send_text.call_args_list[0].args[0])
                self.assertEqual(init["call_state"], "armed")
                self.assertEqual(init["gate_mode"], gate_mode)
        self.assertEqual((await server.index()).headers["cache-control"], "no-store")

    async def test_smart_gate_blocks_reported_inactive_mic_and_resets_on_pickup(self):
        provider = await self.start(ai_speak_first=True)
        self.hub.register_endpoint(websocket(), "sticks3")
        await self.hub.handle_heartbeat("sticks3", {"mic_active": False})
        await self.hub.forward_uplink(melody() + speech(), timestamp=0)
        self.assertEqual(self.hub.call_state, "armed")
        self.assertFalse(self.hub.answer_detector.ringtone_heard)
        self.assertEqual(self.hub.answer_detector.take_preroll(), b"")
        provider.send_audio_16k.assert_not_awaited()
        # Even a queued auto activation must recheck the hardware gate.
        self.assertFalse(await self.hub.activate_call("auto_speech", preroll=PCM))
        old_generation = self.hub._call_generation
        self.hub.answer_detector.process(PCM, 10)
        await self.hub.handle_heartbeat("sticks3", {"mic_active": True})
        self.assertEqual(self.hub.answer_detector.take_preroll(), b"")
        await self.hub.forward_uplink(speech(), old_generation, 11)
        self.assertEqual(self.hub.call_state, "armed")
        await self.hub.forward_uplink(speech(), timestamp=12)
        self.assertEqual(self.hub.call_state, "live")
        provider.send_text_nudge.assert_not_awaited()

    async def test_partial_heartbeat_keeps_false_mic_guard_and_inactive_endpoint_cannot_reset_it(self):
        provider = await self.start()
        self.hub.register_endpoint(websocket(), "sticks3")
        self.hub.register_endpoint(websocket(), "other")
        await self.hub.handle_heartbeat("sticks3", {"mic_active": False})
        await self.hub.handle_heartbeat("sticks3", {"rssi": -50})
        await self.hub.handle_heartbeat("other", {"mic_active": False})
        await self.hub.handle_heartbeat("other", {"mic_active": True})
        await self.hub.forward_uplink(speech(), timestamp=0)
        self.assertEqual(self.hub.call_state, "armed")
        provider.send_audio_16k.assert_not_awaited()

    async def test_sleeping_provider_reconnects_before_preroll_and_never_nudges_speech(self):
        provider = await self.start(ai_speak_first=True)
        await provider.cbs.on_disconnect("1008 Session closed due to client inactivity")
        self.assertEqual(self.hub.call_state, "armed")
        self.assertTrue(self.hub._provider_needs_reconnect)
        provider.stop.assert_awaited_once()
        self.assertTrue(any(e.get("message") == "待机休眠中，接通后自动重连" for e in self.events()))
        provider.reset_mock()
        await self.hub.forward_uplink(speech(), timestamp=0)
        self.assertEqual(self.hub.call_state, "live")
        self.assertFalse(self.hub._provider_needs_reconnect)
        methods = [call[0] for call in provider.method_calls]
        self.assertLess(methods.index("start"), methods.index("send_audio_16k"))
        provider.send_text_nudge.assert_not_awaited()
        self.assertEqual(b"".join(c.args[0] for c in provider.send_audio_16k.call_args_list), speech())

    async def test_sleeping_provider_manual_pickup_reconnects_then_nudges(self):
        provider = await self.start(ai_speak_first=True)
        await provider.cbs.on_disconnect("inactivity")
        await self.hub.activate_call("manual")
        self.assertEqual(provider.start.await_count, 2)
        provider.send_text_nudge.assert_awaited_once_with(OPENING_NUDGE)

    async def test_reconnect_failure_stops_session_without_sending_preroll(self):
        provider = await self.start(ai_speak_first=True)
        await provider.cbs.on_disconnect("1008 inactivity")
        provider.start.side_effect = RuntimeError("cannot reconnect")
        with self.assertRaisesRegex(RuntimeError, "cannot reconnect"):
            await self.hub.activate_call("auto_speech", preroll=PCM)
        self.assertEqual(self.hub.call_state, "idle")
        self.assertIsNone(self.hub.provider)
        self.assertIn({"type": "session", "active": False}, self.events())
        provider.send_audio_16k.assert_not_awaited()
        provider.send_text_nudge.assert_not_awaited()

    async def test_live_disconnect_and_fatal_armed_disconnect_clear_zombie_session(self):
        for live, reason in ((True, "1008 inactivity"), (False, "invalid setup"), (True, "normal remote close")):
            provider = await self.start(wait_for_answer=not live)
            if live:
                await provider.cbs.on_audio_16k(PCM)
            await provider.cbs.on_disconnect(reason)
            self.assertEqual(self.hub.call_state, "idle")
            self.assertIsNone(self.hub.provider)
            self.assertFalse(self.hub.is_ai_playing())
            self.assertIn({"type": "session", "active": False}, self.events())
            await provider.cbs.on_audio_16k(PCM)
            self.assertEqual(self.hub._out_buf, b"")

    async def test_old_provider_callbacks_cannot_stop_or_flush_replacement(self):
        old = await self.start(wait_for_answer=False)
        new = await self.start(wait_for_answer=False)
        await new.cbs.on_audio_16k(PCM)
        await old.cbs.on_disconnect("1008 inactivity")
        await old.cbs.on_flush()
        await old.cbs.on_audio_16k(PCM)
        self.assertIs(self.hub.provider, new)
        self.assertEqual(self.hub.call_state, "live")
        self.assertEqual(self.hub._out_buf, PCM)

    async def test_playback_guard_freezes_gain_and_passes_loud_voice_and_flush_releases(self):
        provider = await self.start(wait_for_answer=False)
        self.hub.uplink_agc = server.UplinkAGC()
        self.hub.uplink_agc._gain = 3
        quiet = b"\x2c\x01\xd4\xfe" * 160  # +/-300
        loud = b"\x28\x0a\xd8\xf5" * 160  # +/-2600 (caller barge-in speech)
        await provider.cbs.on_audio_16k(PCM)
        self.assertTrue(self.hub.is_ai_playing())
        await self.hub.forward_uplink(quiet)
        self.assertLess(server.pcm16_rms(provider.send_audio_16k.call_args.args[0]), 20)
        self.assertEqual(self.hub.uplink_agc._gain, 3)
        await self.hub.forward_uplink(loud)
        provider.send_audio_16k.assert_awaited_with(loud)
        self.hub._out_buf.clear()
        loop = asyncio.get_running_loop()
        self.hub._last_downlink_sent_at = loop.time()
        self.assertTrue(self.hub.is_ai_playing())
        self.hub._last_downlink_sent_at -= .71
        self.assertFalse(self.hub.is_ai_playing())
        self.hub._last_downlink_sent_at = loop.time()
        await self.hub.send_flush()
        self.assertFalse(self.hub.is_ai_playing())
        await self.hub.forward_uplink(quiet)
        self.assertGreater(server.pcm16_rms(provider.send_audio_16k.call_args.args[0]), 600)

    async def test_hangup_rearms_only_after_four_seconds_of_both_idle(self):
        provider = await self.start()
        self.hub.register_endpoint(websocket(), "sticks3")
        await self.hub.handle_heartbeat("sticks3", {"mic_active": True, "spk_active": True})
        await self.hub.activate_call("manual")
        await provider.cbs.on_audio_16k(PCM)
        loop = asyncio.get_running_loop()
        with patch.object(loop, "time", return_value=100):
            await self.hub.handle_heartbeat("sticks3", {"mic_active": False, "spk_active": False})
        with patch.object(loop, "time", return_value=103.99):
            await self.hub.handle_heartbeat("sticks3", {"mic_active": False, "spk_active": False})
        self.assertEqual(self.hub.call_state, "live")
        with patch.object(loop, "time", return_value=104):
            await self.hub.handle_heartbeat("sticks3", {"mic_active": False, "spk_active": False})
        self.assertEqual(self.hub.call_state, "armed")
        self.assertFalse(self.hub.is_ai_playing())
        provider.cancel_response.assert_awaited_once()
        self.assertTrue(any(e.get("message") == "检测到通话已结束，已自动重新静音等待下一通" for e in self.events()))
        provider.send_audio_16k.reset_mock()
        await self.hub.forward_uplink(speech(), timestamp=200)
        provider.send_audio_16k.assert_not_awaited()

    async def test_idle_requires_prior_hardware_activity_and_explicit_wait_mode(self):
        for wait in (True, False):
            await self.start(wait_for_answer=wait)
            self.hub.register_endpoint(websocket(), "sticks3")
            if wait:
                await self.hub.activate_call("manual")
            for now in (100, 110):
                with patch.object(asyncio.get_running_loop(), "time", return_value=now):
                    await self.hub.handle_heartbeat("sticks3", {"mic_active": False, "spk_active": False})
            self.assertEqual(self.hub.call_state, "live")

    async def test_active_or_partial_or_other_endpoint_heartbeat_breaks_idle_evidence(self):
        await self.start()
        self.hub.register_endpoint(websocket(), "sticks3")
        self.hub.register_endpoint(websocket(), "other")
        await self.hub.handle_heartbeat("sticks3", {"mic_active": True, "spk_active": True})
        await self.hub.activate_call("manual")
        for status in ({"mic_active": True, "spk_active": False}, {"mic_active": False}, {"rssi": -50}):
            await self.hub.handle_heartbeat("sticks3", {"mic_active": False, "spk_active": False})
            self.hub._hardware_idle_since -= 5
            await self.hub.handle_heartbeat("sticks3", status)
            self.assertIsNone(self.hub._hardware_idle_since)
            self.assertEqual(self.hub.call_state, "live")
        for now in (100, 110):
            with patch.object(asyncio.get_running_loop(), "time", return_value=now):
                await self.hub.handle_heartbeat("other", {"mic_active": False, "spk_active": False})
        self.assertEqual(self.hub.call_state, "live")

    async def test_stale_ws_unregister_does_not_remove_or_switch_replacement(self):
        self.hub.register_endpoint(websocket(), "other")
        old, new = websocket(), websocket()
        self.hub.register_endpoint(old, "sticks3")
        self.hub.register_endpoint(new, "sticks3")
        self.hub.unregister_endpoint("sticks3", old)
        self.assertIs(self.hub.active_endpoint.ws, new)
        self.assertEqual(self.hub.active_endpoint_id, "sticks3")
        self.hub.unregister_endpoint("sticks3", new)
        self.assertEqual(self.hub.active_endpoint_id, "other")

    async def test_favicon_returns_no_content(self):
        self.assertEqual((await server.favicon()).status_code, 204)

    async def test_lifespan_closes_udp_and_background_tasks(self):
        consumer = asyncio.create_task(asyncio.Event().wait())
        transport = Mock()
        protocol = SimpleNamespace(_consumer=consumer)
        loop = asyncio.get_running_loop()
        with patch.object(loop, "create_datagram_endpoint", AsyncMock(return_value=(transport, protocol))):
            async with server.lifespan(server.app):
                self.assertFalse(consumer.done())
        self.assertTrue(consumer.cancelled())
        transport.close.assert_called_once()
        self.assertIsNone(self.hub.udp_transport)
        self.hub.telemetry.close.assert_called_once()

    async def test_hardware_gate_is_rechecked_after_slow_reconnection(self):
        provider = await self.start(ai_speak_first=True)
        self.hub.register_endpoint(websocket(), "sticks3")
        await self.hub.handle_heartbeat("sticks3", {"mic_active": True})
        await provider.cbs.on_disconnect("1008 inactivity")
        reconnecting, resume = asyncio.Event(), asyncio.Event()

        async def slow_start():
            reconnecting.set()
            await resume.wait()

        provider.start.side_effect = slow_start
        task = asyncio.create_task(self.hub.activate_call("auto_speech", preroll=PCM))
        await reconnecting.wait()
        await self.hub.handle_heartbeat("sticks3", {"mic_active": False})
        resume.set()
        self.assertFalse(await task)
        self.assertEqual(self.hub.call_state, "armed")
        provider.send_audio_16k.assert_not_awaited()
        provider.send_text_nudge.assert_not_awaited()

    async def test_failed_start_publishes_inactive_session(self):
        await self.start(wait_for_answer=False)
        original_factory = self.make_provider

        def failing_factory(*args):
            p = original_factory(*args)
            p.start.side_effect = RuntimeError("invalid setup")
            return p

        server.GeminiLiveProvider.side_effect = failing_factory
        with self.assertRaisesRegex(RuntimeError, "invalid setup"):
            await self.start()
        self.assertEqual(self.hub.call_state, "idle")
        self.assertIsNone(self.hub.provider)
        self.assertIn({"type": "session", "active": False}, self.events())

    async def test_stale_device_socket_cannot_update_status_or_log_replacement_disconnected(self):
        replacement = websocket()
        old = websocket()

        async def receive_after_replacement():
            self.hub.register_endpoint(replacement, "sticks3")
            return {"text": json.dumps({"type": "status", "mic_active": False})}

        old.receive.side_effect = receive_after_replacement
        await server.ws_device(old, token="", id="sticks3")
        self.assertIs(self.hub.active_endpoint.ws, replacement)
        self.assertNotIn("mic_active", self.hub.active_endpoint.status)
        self.hub.telemetry.on_endpoint_disconnect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
