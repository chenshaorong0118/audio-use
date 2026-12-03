"""Desktop provider PCM, ownership, validation, and lifecycle contracts."""

import asyncio
import importlib.util
import sys
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from providers import LiveCallbacks, SessionConfig
from providers.base import AudioStream
from providers.desktop_voice_bridge import DesktopVoiceBridgeProvider as Bridge
from providers.registry import builtin_registry

PCM = b"\x20\x00" * 320
ZERO = b"\0\0" * 320


def config(**options):
    return SessionConfig("desktop_voice", "", "", "", options={"target": "Codex", "playback_device": 0, **options})


async def wait_until(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.001)
    await asyncio.wait_for(poll(), 2)


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        restore_patch = patch("desktop_control.system_input_manager.restore_if_borrowed")
        self.restore = restore_patch.start()
        self.addCleanup(restore_patch.stop)
        self.cbs = LiveCallbacks(*(AsyncMock() for _ in range(6)))
        self.endpoint = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(),
                                        enqueue_playback=Mock(), capture_failed=False)
        self.factory = Mock(return_value=self.endpoint)

    def bridge(self, cfg=None, system="Windows"):
        with patch("providers.desktop_voice_bridge.platform.system", return_value=system):
            provider = Bridge("", cfg or config(), self.cbs, endpoint_factory=self.factory)
        provider.POLL_SECONDS = 0.001
        self.addAsyncCleanup(provider.stop)
        return provider

    def test_registration_and_public_schema(self):
        registry = builtin_registry()
        spec = registry.get_provider("desktop_voice")
        self.assertEqual(spec.kind, "desktop_bridge")
        self.assertIsNone(spec.env_key)
        self.assertEqual((spec.models, spec.voices, spec.default_model, spec.default_voice), ((), (), "", ""))
        self.assertFalse(spec.capabilities.requires_api_key)
        self.assertTrue(spec.capabilities.bypass_uplink_agc)
        self.assertFalse(spec.capabilities.supports_nudge)
        item = next(item for item in registry.list_public_providers() if item["id"] == "desktop_voice")
        self.assertEqual((item["configured"], item["available"], item["transport"]), (True, True, "desktop_audio"))
        self.assertEqual(set(item["option_schema"]["properties"]),
                         {"target", "pid", "playback_device", "mute_capture", "allow_system_loopback", "uplink_agc", "wait_for_target_s"})
        wait_schema = item["option_schema"]["properties"]["wait_for_target_s"]
        self.assertEqual({key: wait_schema[key] for key in ("type", "minimum", "maximum", "default")},
                         {"type": "number", "minimum": 0, "maximum": 15, "default": 0})
        item["option_schema"]["properties"].clear()
        self.assertEqual(len(spec.option_schema["properties"]), 7)

    def test_strict_options_and_platform_restrictions(self):
        invalid = [None, [], {}, {"target": "x"}, {"playback_device": 0},
                   {"target": "x", "pid": 1, "playback_device": 0}]
        invalid += [{"pid": pid, "playback_device": 0} for pid in (0, -1, True, 1.5, "1")]
        invalid += [config(target=target).options for target in ("", " ", None, True, {})]
        invalid += [config(playback_device=device).options for device in (None, "", " ", -1, False, 0.5, [])]
        invalid += [config(**{key: 1}).options for key in ("mute_capture", "allow_system_loopback", "uplink_agc")]
        invalid += [config(unknown=True).options, config(capture_only=True).options]
        invalid += [config(wait_for_target_s=value).options
                    for value in (-1, 15.01, True, None, "8", [], float("nan"), float("inf"))]
        for options in invalid:
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.bridge(replace(config(), options=options))
        with self.assertRaisesRegex(ValueError, "macOS"):
            self.bridge(config(mute_capture=True))
        with self.assertRaisesRegex(ValueError, "Windows"):
            self.bridge(config(allow_system_loopback=True), system="Darwin")
        self.bridge(replace(config(), options={"pid": 123, "playback_device": 0}))
        self.bridge(config(mute_capture=True), system="Darwin")
        self.bridge(config(allow_system_loopback=True))
        for wait in (0, 0.5, 8, 15):
            self.bridge(config(wait_for_target_s=wait))

    async def test_wait_for_audio_process_retries_until_available(self):
        missing = ValueError("No macOS audio process in the selected application tree")
        self.factory.side_effect = [missing, missing, self.endpoint]
        provider = self.bridge(config(wait_for_target_s=8), system="Darwin")
        with patch("providers.desktop_voice_bridge.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await provider.start()
            self.assertEqual([call.args for call in sleep.await_args_list], [(0.25,), (0.25,)])
        self.assertEqual(self.factory.call_count, 3)
        self.endpoint.start.assert_awaited_once()
        await provider.stop()

    async def test_target_wait_timeout_default_and_unrelated_errors(self):
        for wait, error in ((0, "No macOS audio process in the selected application tree"),
                            (0.02, "No macOS audio process in the selected application tree"),
                            (8, "Expected one matching application process tree"),
                            (8, "Invalid playback device")):
            with self.subTest(wait=wait, error=error):
                self.factory.reset_mock()
                self.factory.side_effect = ValueError(error)
                provider = self.bridge(config(wait_for_target_s=wait), system="Darwin")
                before = asyncio.get_running_loop().time()
                with self.assertRaisesRegex(ValueError, error):
                    await provider.start()
                if wait == 0.02:
                    self.assertGreaterEqual(asyncio.get_running_loop().time() - before, wait)
                    self.assertIn(self.factory.call_count, (1, 2))
                else:
                    self.assertEqual(self.factory.call_count, 1)
                self.assertIsNone(provider._endpoint)
                self.assertFalse(provider._running)
        self.endpoint.start.assert_not_awaited()
        self.endpoint.stop.assert_not_awaited()

    async def test_cancel_during_target_poll_and_endpoint_start_error(self):
        self.factory.side_effect = ValueError("No macOS audio process in the selected application tree")
        provider = self.bridge(config(wait_for_target_s=8), system="Darwin")
        task = asyncio.create_task(provider.start())
        await wait_until(lambda: self.factory.call_count == 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(provider._endpoint)
        self.factory.side_effect = None
        self.factory.reset_mock()
        self.endpoint.start.side_effect = ValueError("No macOS audio process in the selected application tree")
        with self.assertRaises(ValueError):
            await provider.start()
        self.factory.assert_called_once()
        self.endpoint.stop.assert_awaited_once()

    async def test_stop_restores_input_even_when_endpoint_stop_fails(self):
        provider = self.bridge()
        await provider.start()
        self.endpoint.stop.side_effect = OSError("stop failed")
        with self.assertRaises(OSError):
            await provider.stop()
        self.restore.assert_called_once_with()
        self.restore.side_effect = RuntimeError("CoreAudio unavailable")
        await provider.stop()
        self.assertEqual(self.restore.call_count, 2)

    async def test_stop_without_desktop_control_import(self):
        provider = self.bridge()
        await provider.start()
        with patch.dict(sys.modules, {"desktop_control": None}):
            await provider.stop()
        self.endpoint.stop.assert_awaited_once()
        self.restore.assert_not_called()

    async def test_bidirectional_pcm_and_stream_epoch(self):
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                self.cbs.on_audio_stream = AsyncMock() if streaming else None
                self.cbs.on_audio_16k.reset_mock()
                provider = self.bridge()
                provider.stream_epoch = 7
                await provider.send_audio_16k(PCM)
                self.endpoint.enqueue_playback.assert_not_called()
                await provider.start()
                await provider.start()
                self.assertEqual(self.factory.call_args.args, ("Codex",))
                self.assertEqual(self.factory.call_args.kwargs["playback"], 0)
                await provider.send_audio_16k(PCM)
                self.endpoint.enqueue_playback.assert_called_once_with(PCM, epoch=7)
                callback = self.factory.call_args.kwargs["on_pcm"]
                await callback(PCM)
                if streaming:
                    self.cbs.on_audio_stream.assert_awaited_once_with(PCM, AudioStream(7))
                    self.cbs.on_audio_16k.assert_not_awaited()
                else:
                    self.cbs.on_audio_16k.assert_awaited_once_with(PCM)
                await provider.stop()
                await callback(PCM)
                await provider.send_audio_16k(PCM)
                self.endpoint.enqueue_playback.assert_called_once()
                self.endpoint.enqueue_playback.reset_mock()
                with self.assertRaises(NotImplementedError):
                    await provider.send_text_nudge("hello")

    async def test_start_failure_and_cancellation_close_endpoint(self):
        for error in (OSError("start failed"), asyncio.CancelledError()):
            with self.subTest(error=type(error)):
                self.endpoint.stop.reset_mock()
                self.endpoint.start.side_effect = error
                provider = self.bridge()
                with self.assertRaises(type(error)):
                    await provider.start()
                await provider.stop()
                self.endpoint.stop.assert_awaited_once()
                self.assertIsNone(provider._endpoint)
                self.assertIsNone(provider._monitor)

    async def test_cancel_during_native_construction_closes_late_endpoint(self):
        entered, release = threading.Event(), threading.Event()
        def construct(*args, **kwargs):
            entered.set()
            release.wait(2)
            return self.endpoint
        self.factory.side_effect = construct
        provider = self.bridge()
        task = asyncio.create_task(provider.start())
        try:
            await wait_until(entered.is_set)
            task.cancel()
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.endpoint.start.assert_not_awaited()
        self.endpoint.stop.assert_awaited_once()

    async def test_stop_is_idempotent_and_restartable(self):
        provider = self.bridge()
        await provider.stop()
        self.endpoint.stop.assert_not_awaited()
        for count in (1, 2):
            await provider.start()
            monitor = provider._monitor
            await provider.stop()
            await provider.stop()
            self.assertTrue(monitor.done())
            self.assertEqual(self.endpoint.stop.await_count, count)

    async def test_capture_failure_disconnect_can_stop_provider_without_self_wait(self):
        provider = self.bridge()
        async def disconnect(reason):
            await provider.stop()
        self.cbs.on_disconnect.side_effect = disconnect
        await provider.start()
        monitor = provider._monitor
        self.endpoint.capture_failed = True
        await asyncio.wait_for(monitor, 2)
        self.cbs.on_disconnect.assert_awaited_once()
        self.endpoint.stop.assert_awaited_once()
        self.assertFalse(provider._running)

    async def test_native_factory_uses_process_tree_and_macos_audio_helpers(self):
        from agent import desktop_inspect as inspect
        from endpoints import macos_capture, windows_capture
        from endpoints.native_desktop import DesktopTarget
        processes = [inspect.Process(10, 1, "Codex.exe"), inspect.Process(11, 10, "helper.exe"),
                     inspect.Process(12, 10, "helper.exe")]
        provider = self.bridge()
        with patch.object(inspect, "windows_processes", return_value=processes), patch.object(
            windows_capture, "WindowsCaptureEndpoint", return_value=self.endpoint,
        ) as constructor:
            provider._native_endpoint("Codex", on_pcm=provider._on_pcm, playback=0)
            self.assertEqual(constructor.call_args.args, (10,))
        targets = [DesktopTarget(11, "audio"), DesktopTarget(12, "audio")]
        provider = self.bridge(system="Darwin")
        with patch.object(inspect, "macos_processes", return_value=processes), patch.object(
            macos_capture, "list_targets", return_value=targets,
        ), patch.object(macos_capture, "MacOSCaptureEndpoint", return_value=self.endpoint) as constructor:
            provider._native_endpoint("Codex", on_pcm=provider._on_pcm, playback=0, mute=True)
            self.assertEqual(constructor.call_args.kwargs["targets"], targets)
            self.assertTrue(constructor.call_args.kwargs["mute"])
        # Companion non-audio roots (e.g. crashpad_handler) are narrowed out when only one tree owns audio.
        with_crashpad = [*processes, inspect.Process(99, 1, "Codex")]
        with patch.object(inspect, "macos_processes", return_value=with_crashpad), patch.object(
            macos_capture, "list_targets", return_value=targets,
        ), patch.object(macos_capture, "MacOSCaptureEndpoint", return_value=self.endpoint) as constructor:
            provider._native_endpoint("Codex", on_pcm=provider._on_pcm, playback=0)
            self.assertEqual(constructor.call_args.kwargs["targets"], targets)


@unittest.skipUnless(importlib.util.find_spec("fastapi"), "fastapi is not installed in .venv")
class BridgeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        restore_patch = patch("desktop_control.system_input_manager.restore_if_borrowed")
        restore_patch.start()
        self.addCleanup(restore_patch.stop)
        import server
        self.server = server
        with patch.object(server, "CallTelemetry"):
            self.hub = server.CallHub()
        self.hub._ensure_pacer = Mock()
        self.endpoint = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(),
                                        enqueue_playback=Mock(), capture_failed=False)
        self.providers = []
        def factory(key, cfg, cbs):
            provider = Bridge(key, cfg, cbs, endpoint_factory=lambda *a, **kw: self.endpoint)
            provider.POLL_SECONDS = 0.001
            self.providers.append(provider)
            return provider
        self.registry = builtin_registry()
        self.registry.register_provider(replace(self.registry.get_provider("desktop_voice"), factory=factory), replace=True)
        self.registry_patch = patch.object(server, "registry", self.registry)
        self.registry_patch.start()
        self.addCleanup(self.registry_patch.stop)

    async def asyncTearDown(self):
        await self.hub.stop_session()
        tasks = [task for task in (self.hub._pacer_task, self.hub._metrics_task) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.hub.telemetry.close()

    async def test_default_live_private_endpoint_agc_bypass_and_no_opening_nudge(self):
        await self.hub.start_session(config(), ai_speak_first=True)
        self.assertFalse(self.hub.wait_for_answer)
        self.assertEqual(self.hub.call_state, "live")
        self.assertIsNone(self.hub.active_endpoint_id)
        self.assertEqual(self.hub._native_endpoints, {})
        self.assertTrue(self.hub.bypass_uplink_agc)
        with patch.object(self.hub.uplink_agc, "process", side_effect=AssertionError("AGC touched PCM")):
            for _ in range(100):
                await self.hub.forward_uplink(ZERO)
            await self.hub.forward_uplink(PCM)
        self.endpoint.enqueue_playback.assert_called_with(PCM, epoch=self.providers[-1].stream_epoch)
        await self.hub.stop_session()
        self.endpoint.stop.assert_awaited_once()
        self.assertFalse(self.hub.bypass_uplink_agc)

    async def test_call_side_endpoint_selection_is_preserved(self):
        self.hub.register_endpoint(AsyncMock(), "esp32")
        await self.hub.start_session(config())
        self.assertEqual(self.hub.active_endpoint_id, "esp32")
        self.assertEqual(self.hub._native_endpoints, {})
        self.assertEqual(set(self.hub.audio_endpoints), {"esp32"})

    async def test_failed_hub_start_closes_private_endpoint(self):
        self.endpoint.start.side_effect = OSError("capture failed to open")
        with self.assertRaises(OSError):
            await self.hub.start_session(config())
        self.endpoint.stop.assert_awaited_once()
        self.assertIsNone(self.hub.provider)
        self.assertEqual(self.hub._native_endpoints, {})

    async def test_gateway_shutdown_closes_private_endpoint(self):
        consumer = asyncio.create_task(asyncio.Event().wait())
        transport = Mock()
        protocol = SimpleNamespace(_consumer=consumer)
        with patch.object(self.server, "hub", self.hub), patch.object(
            asyncio.get_running_loop(), "create_datagram_endpoint",
            AsyncMock(return_value=(transport, protocol)),
        ):
            async with self.server.lifespan(self.server.app):
                await self.hub.start_session(config())
        self.endpoint.stop.assert_awaited_once()
        self.assertTrue(consumer.cancelled())

    async def test_preroll_bypass_and_explicit_agc_override(self):
        for enabled in (False, True):
            with self.subTest(agc=enabled):
                await self.hub.start_session(config(uplink_agc=enabled), wait_for_answer=True, ai_speak_first=True)
                self.assertEqual(self.hub.call_state, "armed")
                with patch.object(self.hub.uplink_agc, "process", return_value=b"processed") as agc:
                    await self.hub.activate_call("manual", preroll=PCM)
                    await self.hub.forward_uplink(PCM)
                    self.assertEqual(agc.call_count, 2 if enabled else 0)
                self.endpoint.enqueue_playback.assert_called_with(b"processed" if enabled else PCM, epoch=self.providers[-1].stream_epoch)

    async def test_capture_failure_stops_hub_without_deadlock(self):
        await self.hub.start_session(config())
        self.endpoint.capture_failed = True
        await wait_until(lambda: self.hub.provider is None)
        await wait_until(lambda: self.hub.registry.active is None)
        self.endpoint.stop.assert_awaited_once()

    async def test_wire_model_validation_is_provider_specific(self):
        import protocol
        for model in ({}, {"model": ""}):
            protocol.validate_command({"cmd": "start", "provider": "desktop_voice", **model})
            for provider in ("gemini", "openai"):
                with self.assertRaises(ValueError):
                    protocol.validate_command({"cmd": "start", "provider": provider, **model})
        for value in (None, False, 0, "x" * 257):
            with self.assertRaises(ValueError):
                protocol.validate_command({"cmd": "start", "provider": "desktop_voice", "model": value})

    async def test_agent_api_normalizes_model_and_respects_explicit_gate(self):
        import agent_api
        from test_agent_api import asgi_request, TOKEN
        app = agent_api.create_agent_app(self.hub, token=TOKEN)
        async with app.router.lifespan_context(app):
            for wait in (None, True, False):
                await self.hub.stop_session()
                body = {"request_id": str(wait), "provider": "desktop_voice", "options": config().options,
                        "ai_speak_first": True}
                if wait is not None:
                    body["wait_for_answer"] = wait
                code, _ = await asgi_request(app, "/v1/sessions", body=body)
                self.assertEqual(code, 202)
                await wait_until(lambda: self.hub.registry.active.state == "ready")
                self.assertEqual(self.hub.active_cfg.model, "")
                self.assertIs(self.hub.wait_for_answer, wait if wait is not None else False)

    async def test_websocket_start_without_model(self):
        from test_call_gate import websocket, command
        ws = websocket([command("start", provider="desktop_voice", options=config().options, ai_speak_first=True)])
        with patch.object(self.server, "hub", self.hub), patch.dict(self.server.os.environ, {"GATEWAY_TOKEN": ""}):
            await self.server.ws_ui(ws)
        self.assertEqual(self.hub.active_cfg.model, "")
        self.assertEqual(self.hub.call_state, "live")


if __name__ == "__main__":
    unittest.main()
