"""Real MCP tool dispatch through HTTP/ASGI and CallHub; no devices or network."""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent.client import AgentClient
from agent.mcp_server import _load_mcp_server_class, register_tools


@unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK is unavailable")
class MCPClosedLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_phone_endpoint_transcript_whisper_nudge_and_cleanup(self):
        # Match the gateway's source-checkout import layout, with telemetry disabled.
        with patch.dict(os.environ, {"AUDIO_USE_DISABLE_LOGS": "1"}), patch.object(
            sys, "path", [str(Path(__file__).resolve().parents[2] / "gateway"), *sys.path],
        ):
            await self.phone_closed_loop()

    async def phone_closed_loop(self):
        import httpx
        import numpy as np

        import agent_api
        import desktop_control
        import server
        from endpoints.macos_capture import MacOSCaptureEndpoint, list_targets
        from endpoints.native_desktop import DesktopTarget
        from gateway.tests.test_macos_capture import FakeBackend, wait_until
        from providers.base import LiveProvider

        class FakeRealtimeProvider(LiveProvider):
            async def start(self):
                self.received_audio = []
                self.nudges = []
                self.stopped = False

            async def send_audio_16k(self, pcm16):
                self.received_audio.append(pcm16)
                await self.cbs.on_transcript("caller", "When does the shop close?", True)
                await self.cbs.on_transcript("assistant", "At six o'clock.", True)
                await self.cbs.on_audio_16k(b"\x00\x10" * 320)

            async def send_text_nudge(self, text):
                raise AssertionError("Whisper Nudge must use the scoped nudge path")

            async def apply_nudge(self, nudge):
                self.nudges.append(nudge)
                await self.cbs.on_transcript("assistant", "Would you like a booking?", True)
                return True

            async def stop(self):
                self.stopped = True

        backend = FakeBackend()
        backend.targets = [
            DesktopTarget(41, "Phone", "com.apple.mobilephone", 101),
            DesktopTarget(42, "avconferenced", "com.apple.avconferenced", 102),
            DesktopTarget(43, "Codex", "com.openai.codex", 103),
        ]
        # Fake the HAL metadata boundary, retaining real active-mic enrichment.
        def coreaudio_u32(ca, obj, selector, scope=b"glob"):
            return {
                (1, b"dev#", b"glob"): [11, 12],
                (102, b"piri", b"glob"): [1],
                (103, b"piri", b"glob"): [1],
                (102, b"pdv#", b"inpt"): [11],
                (103, b"pdv#", b"inpt"): [12],
            }.get((obj, selector, scope), [])

        hub = server.CallHub()
        app = agent_api.create_agent_app(hub, token="mcp-e2e-token", port=9876)
        client = AgentClient(token="mcp-e2e-token", port=9876)
        client._options["transport"] = httpx.ASGITransport(app=app, client=("127.0.0.1", 54321))
        voice_requests = []

        async def record_request(request):
            if request.url.path == "/v1/desktop/codex-voice":
                voice_requests.append((request.method, json.loads(request.content)))

        client._options["event_hooks"] = {"request": [record_request]}
        mcp = _load_mcp_server_class()("audio-use-closed-loop")
        register_tools(mcp, client)
        self.assertEqual(len(await mcp.list_tools()), 15)

        async def call(name, **arguments):
            result = await mcp.call_tool(name, arguments)
            self.assertFalse(getattr(result, "isError", False) or getattr(result, "is_error", False))
            # FastMCP v1 returns (content, structured); MCPServer v2 returns a model.
            if isinstance(result, tuple):
                payload = result[1]
            else:
                content = getattr(result, "content", result)
                payload = json.loads(next(block.text for block in content if block.type == "text"))
            self.assertNotIn("error", payload, payload)
            return payload

        try:
            # Real MCP dispatch plus native orchestration, without opening Codex or touching the mic.
            loop_thread = threading.get_ident()

            def spawn_helper(*args, **kwargs):
                self.assertNotEqual(threading.get_ident(), loop_thread)
                return Mock(pid=456)

            def run_helper(args, **kwargs):
                self.assertNotEqual(threading.get_ident(), loop_thread)
                body = {"trusted": True} if args[1] == "status" else {"status": "already_idle", "mic_restored": True}
                return SimpleNamespace(returncode=0, stdout=json.dumps(body))

            with tempfile.TemporaryDirectory() as directory:
                helper = Path(directory).resolve() / "codex-voice-helper"
                helper.write_text("#!/bin/sh\nexit 0\n")
                helper.chmod(0o700)
                with (
                    patch.dict(os.environ, {"AGENT_API_TOKEN": "different-env-token", "AGENT_API_PORT": "9999"}),
                    patch("agent.codex_voice.sys", SimpleNamespace(platform="darwin")),
                    patch("agent.codex_voice._HELPER", helper),
                    patch("agent.codex_voice.subprocess.Popen", side_effect=spawn_helper) as spawn,
                    patch("agent.codex_voice.threading", SimpleNamespace(Thread=Mock())),
                    patch("agent.codex_voice.subprocess.run", side_effect=run_helper) as native_run,
                ):
                    self.assertEqual(await call("audio_codex_voice", action="status"), {"trusted": True})
                    scheduled = await call("audio_codex_voice", action="start",
                                           thread_id="12345678-1234-1234-1234-123456789abc")
                    self.assertEqual((scheduled["status"], scheduled["pid"]), ("scheduled", 456))
                    self.assertNotIn("mcp-e2e-token", json.dumps(scheduled))
                    self.assertEqual(spawn.call_args.kwargs["env"]["AUDIO_USE_AGENT_TOKEN"], "mcp-e2e-token")
                    self.assertNotIn("mcp-e2e-token", repr(spawn.call_args.args))
                    self.assertIn(client.base_url, spawn.call_args.args[0])
                    self.assertEqual(await call("audio_codex_voice", action="stop"),
                                     {"status": "already_idle", "mic_restored": True})
                    self.assertIn("--restore-mic", native_run.call_args.args[0])
                    self.assertEqual(native_run.call_args.kwargs["env"]["AUDIO_USE_AGENT_TOKEN"], "mcp-e2e-token")
                    self.assertNotIn("mcp-e2e-token", repr(native_run.call_args.args))
                    self.assertIn("http://127.0.0.1:9876", native_run.call_args.args[0])
            self.assertEqual(voice_requests, [("POST", body) for body in (
                {"action": "status"},
                {"action": "start", "thread_id": "12345678-1234-1234-1234-123456789abc",
                 "timeout_s": 15.0, "detach": True, "borrow_voice_mic": True},
                {"action": "stop", "restore_mic": True},
            )])
            with (
                patch.object(agent_api, "list_targets", partial(list_targets, backend=backend)),
                patch.object(agent_api, "windows_capture_platform", return_value=False),
                patch.object(server, "MacOSCaptureEndpoint", partial(MacOSCaptureEndpoint, backend=backend)),
                patch.object(server, "OpenAIRealtimeProvider", FakeRealtimeProvider),
                patch.object(desktop_control, "sys", SimpleNamespace(platform="darwin")),
                patch.object(desktop_control._MacSystemInput, "_hal", return_value=(object(), object())),
                patch.object(desktop_control._MacSystemInput, "_read_u32_list", side_effect=coreaudio_u32),
                patch.object(desktop_control._MacSystemInput, "_read_str", side_effect=lambda ca, cf, obj, sel: {
                    11: "AudioUseVirtualMic_UID", 12: "AudioUseVoiceMic_UID",
                }[obj]),
            ):
                targets = (await call("audio_desktop_targets"))["targets"]
                by_pid = {target["pid"]: target for target in targets}
                self.assertEqual(by_pid[42]["active_virtual_mic"], "call")
                self.assertEqual(by_pid[43]["active_virtual_mic"], "voice")
                self.assertNotIn("active_virtual_mic", by_pid[41])
                self.assertIs(by_pid[42]["is_inputting"], True)

                input_manager = Mock()
                input_manager.status.return_value = {"borrowed": False, "supported": True}
                input_manager.set_mode.side_effect = lambda mode: {"borrowed": mode == "voice_mic", "supported": True}
                with patch.object(agent_api, "system_input_manager", input_manager):
                    self.assertFalse((await call("audio_desktop_system_input"))["borrowed"])
                    self.assertTrue((await call("audio_desktop_system_input", mode="voice_mic"))["borrowed"])
                    self.assertFalse((await call("audio_desktop_system_input", mode="restore"))["borrowed"])
                    input_manager.status.assert_called_once_with()
                    self.assertEqual([call.args for call in input_manager.set_mode.call_args_list], [("voice_mic",), ("restore",)])

                async with app.router.lifespan_context(app):
                    endpoint = await call("audio_desktop_start", preset="phone",
                                          playback_device="AudioUse Virtual Sink", request_id="desktop-start")
                    endpoint_id = endpoint["endpoint_id"]
                    self.assertEqual(endpoint["target"]["pid"], 42)
                    self.assertEqual(endpoint["target"]["name"], "avconferenced")
                    self.assertTrue(endpoint["capabilities"]["full_duplex"])
                    self.assertFalse(endpoint["capabilities"]["hardware_hook"])

                    started = await call("audio_start", provider="openai", model="fake-realtime",
                                         endpoint_id=endpoint_id, wait_for_answer=False, request_id="session-start")
                    session_id = started["session_id"]
                    await wait_until(lambda: hub.registry.get(session_id).state == "ready")
                    provider = hub.provider
                    self.assertIsInstance(provider, FakeRealtimeProvider)
                    self.assertEqual(hub.active_endpoint_id, endpoint_id)

                    # Fake hardware PCM traverses the actual capture adapter and hub.
                    backend.captures[0].emit(0.25)
                    await wait_until(lambda: bool(provider.received_audio))
                    out = np.zeros(960, dtype=np.float32)
                    def has_playback():
                        backend.playback.render(out)
                        return bool(np.any(out))
                    await wait_until(has_playback)
                    transcript = await call("audio_read", session_id=session_id)
                    self.assertEqual(transcript["diagnostics"]["call_activity"], "active")
                    self.assertEqual(transcript["diagnostics"]["call_endpoint"]["id"], endpoint_id)
                    self.assertEqual(transcript["diagnostics"]["call_endpoint"]["capture_rms"], 8192)
                    self.assertGreater(transcript["diagnostics"]["downlink_rms"], 0)
                    self.assertEqual([(event["role"], event["text"]) for event in transcript["events"]], [
                        ("caller", "When does the shop close?"), ("assistant", "At six o'clock."),
                    ])
                    cursor = transcript["next_cursor"]

                    nudge = await call("audio_nudge", session_id=session_id, text="Offer a booking.",
                                       timing="now", scope="session", request_id="whisper-nudge")
                    self.assertEqual(nudge["status"], "flush_completed")
                    self.assertEqual(provider.nudges[0].scope, "session")
                    self.assertEqual(provider.nudges[0].instruction,
                                     "[Whisper instruction from owner, speak naturally to the caller]: Offer a booking.")
                    # Replaying a request must not inject a second owner instruction.
                    self.assertEqual(await call("audio_nudge", session_id=session_id, text="Offer a booking.",
                                                timing="now", scope="session", request_id="whisper-nudge"), nudge)
                    self.assertEqual(len(provider.nudges), 1)
                    after_nudge = await call("audio_read", session_id=session_id, after_seq=cursor)
                    self.assertEqual([event["text"] for event in after_nudge["events"]], ["Would you like a booking?"])
                    self.assertGreater(after_nudge["next_cursor"], cursor)

                    stopped = await call("audio_stop", session_id=session_id, request_id="session-stop")
                    self.assertEqual(stopped["status"], "flush_completed")
                    self.assertTrue(provider.stopped)
                    self.assertIsNone(hub.provider)
                    self.assertEqual((await call("audio_read", session_id=session_id))["state"], "stopped")
                    self.assertIn(endpoint_id, hub.audio_endpoints)
                    released = await call("audio_desktop_stop", endpoint_id=endpoint_id, request_id="desktop-stop")
                    self.assertEqual(released["status"], "stopped")
                    self.assertNotIn(endpoint_id, hub.audio_endpoints)
                    self.assertTrue(backend.captures[0].stopped)
                    backend.playback.stop.assert_called_once()
        finally:
            await hub.stop_session()
            await hub.stop_native_endpoints()
            tasks = [task for task in (hub._pacer_task, hub._metrics_task) if task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
