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
from providers.base import AudioStream, Nudge, NudgeScopeError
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

    def bridge(self, cfg=None, system="Windows", synthesizer=None):
        with patch("providers.desktop_voice_bridge.platform.system", return_value=system):
            provider = Bridge("", cfg or config(), self.cbs, endpoint_factory=self.factory,
                              tts_synthesizer=synthesizer if synthesizer is not None else Mock(return_value=PCM))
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
        self.assertTrue(spec.capabilities.supports_nudge)
        self.assertEqual(spec.capabilities.supported_nudge_scopes, ("next_turn",))
        self.assertTrue(spec.capabilities.supports_speak_text)
        self.assertTrue(spec.capabilities.supports_system_prompt)
        item = next(item for item in registry.list_public_providers() if item["id"] == "desktop_voice")
        self.assertEqual((item["configured"], item["available"], item["transport"]), (True, True, "desktop_audio"))
        self.assertEqual(set(item["option_schema"]["properties"]),
                         {"target", "pid", "playback_device", "mute_capture", "allow_system_loopback", "uplink_agc", "wait_for_target_s",
                          "tts_voice", "tts_rate", "speak_prompt"})
        wait_schema = item["option_schema"]["properties"]["wait_for_target_s"]
        self.assertEqual({key: wait_schema[key] for key in ("type", "minimum", "maximum", "default")},
                         {"type": "number", "minimum": 0, "maximum": 15, "default": 0})
        item["option_schema"]["properties"].clear()
        self.assertEqual(len(spec.option_schema["properties"]), 10)

    def test_strict_options_and_platform_restrictions(self):
        invalid = [None, [], {}, {"target": "x"}, {"playback_device": 0},
                   {"target": "x", "pid": 1, "playback_device": 0}]
        invalid += [{"pid": pid, "playback_device": 0} for pid in (0, -1, True, 1.5, "1")]
        invalid += [config(target=target).options for target in ("", " ", None, True, {})]
        invalid += [config(playback_device=device).options for device in (None, "", " ", -1, False, 0.5, [])]
        invalid += [config(**{key: 1}).options for key in ("mute_capture", "allow_system_loopback", "uplink_agc", "speak_prompt")]
        invalid += [config(unknown=True).options, config(capture_only=True).options]
        invalid += [config(wait_for_target_s=value).options
                    for value in (-1, 15.01, True, None, "8", [], float("nan"), float("inf"))]
        invalid += [config(tts_voice=value).options for value in (None, "", " ", 1, "x" * 129)]
        invalid += [config(tts_rate=value).options for value in (None, True, 80.0, "200", 79, 401)]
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
        self.bridge(config(tts_voice="Alex", tts_rate=80, speak_prompt=True))
        self.bridge(config(tts_voice="x" * 128, tts_rate=400, speak_prompt=False))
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
                await provider.send_text_nudge("hello")
                self.endpoint.enqueue_playback.assert_not_called()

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

    async def test_bundle_filter_waits_for_codex_audio_instead_of_external_children(self):
        from agent import desktop_inspect
        from endpoints import macos_capture
        from endpoints.native_desktop import DesktopTarget
        processes = [
            desktop_inspect.Process(10, 1, "ChatGPT", "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"),
            desktop_inspect.Process(11, 10, "SkyComputerUseService", "/Applications/Sky.app/Contents/MacOS/service"),
            desktop_inspect.Process(12, 10, "Python", "/usr/local/bin/python"),
            desktop_inspect.Process(13, 10, "Codex (Aperitif)",
                                   "/applications/CHATGPT.app/Contents/Frameworks/Helper.app/Contents/MacOS/helper"),
        ]
        outsiders = [DesktopTarget(11, "SkyComputerUseService", "com.openai.sky.CUAService"),
                     DesktopTarget(12, "Python audio-use-mcp", "org.python.python")]
        audio = DesktopTarget(13, "Codex (Aperitif)", "com.openai.codex.helper", 103)
        provider = self.bridge(config(target="ChatGPT", wait_for_target_s=1), system="Darwin")
        provider._endpoint_factory = provider._native_endpoint
        with patch.object(desktop_inspect, "macos_processes", return_value=processes), patch.object(
            macos_capture, "list_targets", side_effect=[outsiders, outsiders + [audio]],
        ) as discover, patch.object(macos_capture, "MacOSCaptureEndpoint", return_value=self.endpoint) as constructor:
            await provider.start()
            self.assertEqual(discover.call_count, 2)
            self.assertEqual(constructor.call_args.kwargs["targets"], [audio])
            self.endpoint.start.assert_awaited_once()

    async def test_bundle_filter_is_also_used_to_narrow_candidate_trees(self):
        from agent import desktop_inspect
        from endpoints import macos_capture
        from endpoints.native_desktop import DesktopTarget
        processes = [
            desktop_inspect.Process(10, 1, "ChatGPT", "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"),
            desktop_inspect.Process(11, 10, "AudioService", "/Applications/ChatGPT.app/Contents/MacOS/helper"),
            desktop_inspect.Process(20, 1, "ChatGPT", "/Applications/Other.app/Contents/MacOS/ChatGPT"),
            desktop_inspect.Process(21, 20, "Python", "/usr/bin/python"),
        ]
        audio = DesktopTarget(11, "AudioService")
        provider = self.bridge(config(target="ChatGPT"), system="Darwin")
        with patch.object(desktop_inspect, "macos_processes", return_value=processes), patch.object(
            macos_capture, "list_targets", return_value=[audio, DesktopTarget(21, "Python")],
        ), patch.object(macos_capture, "MacOSCaptureEndpoint", return_value=self.endpoint) as constructor:
            provider._native_endpoint("ChatGPT")
            self.assertEqual(constructor.call_args.kwargs["targets"], [audio])
            # Explicit PID selection uses the same bundle boundary.
            provider._native_endpoint(10)
            self.assertEqual(constructor.call_args.kwargs["targets"], [audio])

    async def test_hot_rebind_tracks_helpers_and_instances_without_stopping_session(self):
        from agent import desktop_inspect
        from endpoints import macos_capture
        from endpoints.native_desktop import DesktopTarget
        root = desktop_inspect.Process(10, 1, "ChatGPT", "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT")
        video = desktop_inspect.Process(11, 10, "VideoCaptureService", "/Applications/ChatGPT.app/Contents/MacOS/video")
        audio = desktop_inspect.Process(12, 10, "AudioService", "/Applications/ChatGPT.app/Contents/MacOS/audio")
        video_target = DesktopTarget(11, "VideoCaptureService", instance=101)
        audio_target = DesktopTarget(12, "AudioService", instance=102)
        self.endpoint.capture_targets = (video_target,)
        async def update(targets):
            self.endpoint.capture_targets = tuple(targets)
            return True
        self.endpoint.update_targets = AsyncMock(side_effect=update)
        provider = self.bridge(config(target="ChatGPT"), system="Darwin")
        provider.REBIND_SECONDS = 0.01
        with patch.object(desktop_inspect, "macos_processes", return_value=[root, video]) as processes, patch.object(
            macos_capture, "list_targets", return_value=[video_target],
        ) as targets:
            await provider.start()
            await asyncio.sleep(0.03)
            self.endpoint.update_targets.assert_not_awaited()
            processes.return_value = [root, video, audio]
            targets.return_value = [video_target, audio_target]
            await wait_until(lambda: self.endpoint.update_targets.await_count == 1)
            self.endpoint.update_targets.assert_awaited_with([video_target, audio_target])
            replacement = DesktopTarget(12, "AudioService", instance=103)
            targets.return_value = [video_target, replacement]
            await wait_until(lambda: self.endpoint.update_targets.await_count == 2)
            self.endpoint.update_targets.assert_awaited_with([video_target, replacement])
            # A transient failure and an empty discovery leave the current tap alone.
            targets.side_effect = OSError("temporary discovery failure")
            await asyncio.sleep(0.03)
            targets.side_effect = None
            targets.return_value = []
            await asyncio.sleep(0.03)
            self.assertEqual(self.endpoint.update_targets.await_count, 2)
            await provider.send_audio_16k(PCM)
            self.endpoint.enqueue_playback.assert_called_once_with(PCM, epoch=0)
            self.assertTrue(provider._running)
            self.endpoint.stop.assert_not_awaited()
            self.cbs.on_disconnect.assert_not_awaited()

    async def test_bridge_diagnostics_and_disconnect_restore_input(self):
        from endpoints.native_desktop import DesktopTarget
        provider = self.bridge(system="Darwin")
        self.assertEqual(provider.bridge_diagnostics(), {
            "targets": [], "capture_rms": 0, "silence_warning": False, "waiting_for_audio": False,
        })
        await provider.start()
        self.assertEqual(provider.bridge_diagnostics()["targets"], [])
        target = DesktopTarget(12, "AudioService")
        self.endpoint.capture_targets = (target,)
        self.endpoint.capture_rms = 123
        self.endpoint.silence_warning = True
        self.assertEqual(provider.bridge_diagnostics(), {
            "targets": [target.snapshot()], "capture_rms": 123,
            "silence_warning": True, "waiting_for_audio": False,
        })
        self.endpoint.capture_failed = True
        await asyncio.wait_for(provider._monitor, 1)
        self.restore.assert_called_once_with()
        self.endpoint.stop.assert_awaited_once()
        self.cbs.on_disconnect.assert_awaited_once()

    async def test_hot_rebind_rescues_restarted_pid_before_capture_failure_disconnect(self):
        from endpoints.native_desktop import DesktopTarget
        old = DesktopTarget(11, "AudioService", instance=101)
        new = DesktopTarget(12, "AudioService", instance=102)
        self.endpoint.capture_targets = (old,)
        async def update(targets):
            self.endpoint.capture_targets = tuple(targets)
            self.endpoint.capture_failed = False
            return True
        self.endpoint.update_targets = AsyncMock(side_effect=update)
        provider = self.bridge(replace(config(), options={"pid": 10, "playback_device": 0}), system="Darwin")
        provider.REBIND_SECONDS = 100
        with patch("providers.desktop_voice_bridge._resolve_macos_capture_targets", return_value=[new]) as resolve:
            await provider.start()
            self.endpoint.capture_failed = True
            await wait_until(lambda: self.endpoint.update_targets.await_count == 1)
            resolve.assert_called_once_with(10)
            self.endpoint.update_targets.assert_awaited_once_with([new])
            self.assertTrue(provider._running)
            self.endpoint.stop.assert_not_awaited()
            self.cbs.on_disconnect.assert_not_awaited()

    async def test_diagnostics_report_target_wait_without_changing_start_state(self):
        self.factory.side_effect = ValueError("No macOS audio process in the selected application tree")
        provider = self.bridge(config(wait_for_target_s=1), system="Darwin")
        task = asyncio.create_task(provider.start())
        try:
            await wait_until(lambda: self.factory.called)
            self.assertTrue(provider.bridge_diagnostics()["waiting_for_audio"])
            self.assertEqual(provider.bridge_diagnostics()["targets"], [])
            self.factory.side_effect = None
            await task
            self.assertFalse(provider.bridge_diagnostics()["waiting_for_audio"])
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def nudge(self, text="Ask for the order number", scope="next_turn", request_id="nudge"):
        return Nudge(request_id, text, scope, asyncio.get_running_loop().time() + 10)

    async def test_nudge_paces_frames_pads_tail_and_ducks_caller_until_silence_finishes(self):
        speech = PCM * 2 + b"\x31\x00"
        synth = Mock(return_value=speech)
        provider = self.bridge(config(tts_voice="Alex", tts_rate=180), synthesizer=synth)
        self.endpoint.flush = AsyncMock()
        await provider.start()
        provider.stream_epoch = 7
        times = []
        self.endpoint.enqueue_playback.side_effect = lambda *a, **kw: times.append(asyncio.get_running_loop().time())
        self.assertTrue(await provider.apply_nudge(self.nudge()))
        synth.assert_called_once_with("Ask for the order number", voice="Alex", rate_wpm=180)
        self.endpoint.flush.assert_awaited_once_with(7)
        self.assertTrue(provider._injecting_speech)
        task = provider._inject_task
        await provider.send_audio_16k(b"caller")
        await asyncio.wait_for(task, 2)
        frames = [call.args[0] for call in self.endpoint.enqueue_playback.call_args_list]
        self.assertEqual(frames[:3], [PCM, PCM, b"\x31\x00" + b"\0" * 638])
        self.assertEqual(frames[3:], [ZERO] * 10)
        self.assertTrue(all(len(frame) == 640 for frame in frames))
        self.assertTrue(all(call.kwargs == {"epoch": 7} for call in self.endpoint.enqueue_playback.call_args_list))
        self.assertTrue(all(b - a >= 0.015 for a, b in zip(times, times[1:])))
        self.assertGreaterEqual(times[-1] - times[0], 0.23)
        self.assertFalse(provider._injecting_speech)
        await provider.send_audio_16k(b"caller")
        self.endpoint.enqueue_playback.assert_called_with(b"caller", epoch=7)

    async def test_send_text_and_speak_text_return_before_long_utterance_finishes(self):
        provider = self.bridge(synthesizer=Mock(return_value=PCM * 250))
        self.endpoint.flush_playback = Mock()
        await provider.start()
        await asyncio.wait_for(provider.send_text_nudge("brief"), 0.5)
        first = provider._inject_task
        self.assertTrue(provider._injecting_speech)
        self.assertFalse(first.done())
        self.assertTrue(await asyncio.wait_for(provider.speak_text("second"), 0.5))
        self.assertTrue(first.cancelled())
        self.assertEqual(self.endpoint.flush_playback.call_count, 2)
        self.assertTrue(all(len(call.args[0]) == 640 for call in self.endpoint.enqueue_playback.call_args_list))

    async def test_deferred_nudge_before_start_drains_and_reports_status(self):
        synth = Mock(return_value=PCM)
        provider = self.bridge(synthesizer=synth)
        provider.SPEECH_FRAME_INTERVAL = 0
        self.cbs.on_nudge_status = Mock()
        self.assertEqual(await provider.defer_nudge(self.nudge()), "accepted")
        synth.assert_not_called()
        await provider.start()
        await wait_until(lambda: self.cbs.on_nudge_status.called)
        await wait_until(lambda: not provider._injecting_speech)
        self.cbs.on_nudge_status.assert_called_once_with("nudge", "forwarded", "context_sent")
        self.assertEqual([call.args[0] for call in self.endpoint.enqueue_playback.call_args_list], [PCM] + [ZERO] * 10)
        self.assertFalse(provider._pending_nudges)

    async def test_deferred_nudge_while_live_and_scope_validation(self):
        provider = self.bridge()
        provider.SPEECH_FRAME_INTERVAL = 0
        await provider.start()
        self.assertEqual(await provider.defer_nudge(self.nudge()), "forwarded")
        await wait_until(lambda: not provider._injecting_speech)
        self.assertEqual(self.endpoint.enqueue_playback.call_count, 11)
        for send in (provider.apply_nudge, provider.defer_nudge):
            with self.assertRaises(NudgeScopeError):
                await send(self.nudge(scope="session"))

    async def test_second_nudge_preempts_old_frames_and_flushes_before_new_speech(self):
        other = b"\x40\x00" * 320
        provider = self.bridge(synthesizer=Mock(side_effect=[PCM * 250, other]))
        provider.SPEECH_FRAME_INTERVAL = 0.001
        events = []
        self.endpoint.flush_playback = Mock(side_effect=lambda: events.append("flush"))
        self.endpoint.enqueue_playback.side_effect = lambda frame, **kw: events.append(frame)
        await provider.start()
        self.assertTrue(await provider.apply_nudge(self.nudge("first")))
        first = provider._inject_task
        await wait_until(lambda: self.endpoint.enqueue_playback.call_count >= 3)
        self.assertTrue(await provider.apply_nudge(self.nudge("second")))
        self.assertTrue(first.cancelled())
        await provider._inject_task
        split = events.index("flush", 1)
        self.assertTrue(all(frame == PCM for frame in events[1:split]))
        self.assertEqual(events[split + 1:], [other] + [ZERO] * 10)

    async def test_stop_cancels_speech_before_endpoint_stop(self):
        provider = self.bridge(synthesizer=Mock(return_value=PCM * 250))
        await provider.start()
        await provider.apply_nudge(self.nudge())
        task = provider._inject_task
        async def stopped():
            self.assertTrue(task.cancelled())
            self.assertFalse(provider._injecting_speech)
        self.endpoint.stop.side_effect = stopped
        await asyncio.wait_for(provider.stop(), 0.5)
        count = self.endpoint.enqueue_playback.call_count
        await asyncio.sleep(0.03)
        self.assertEqual(self.endpoint.enqueue_playback.call_count, count)
        self.assertIsNone(provider._inject_task)

    async def test_stop_and_preemption_during_synthesis_ignore_late_thread_result(self):
        for action in ("stop", "preempt"):
            with self.subTest(action=action):
                entered, release, finished = threading.Event(), threading.Event(), threading.Event()
                def synth(text, **kwargs):
                    if text == "first":
                        entered.set()
                        try:
                            release.wait(2)
                        finally:
                            finished.set()
                    return PCM
                provider = self.bridge(synthesizer=synth)
                provider.SPEECH_FRAME_INTERVAL = 0
                self.endpoint.enqueue_playback.reset_mock()
                await provider.start()
                first = asyncio.create_task(provider.speak_text("first"))
                try:
                    await wait_until(entered.is_set)
                    if action == "stop":
                        await asyncio.wait_for(provider.stop(), 0.5)
                    else:
                        self.assertTrue(await asyncio.wait_for(provider.speak_text("second"), 0.5))
                        await wait_until(lambda: not provider._injecting_speech)
                    self.assertFalse(await asyncio.wait_for(first, 0.5))
                    count = self.endpoint.enqueue_playback.call_count
                finally:
                    release.set()
                    await wait_until(finished.is_set)
                    await provider.stop()
                self.assertEqual(self.endpoint.enqueue_playback.call_count, count)

    async def test_back_to_back_nudges_do_not_strand_cancelled_kickoff_waiter(self):
        provider = self.bridge()
        await provider.start()
        first = asyncio.create_task(provider.speak_text("first"))
        second = asyncio.create_task(provider.speak_text("second"))
        self.assertEqual(await asyncio.wait_for(asyncio.gather(first, second), 1), [False, True])

    async def test_speak_prompt_is_opt_in_nonblocking_and_owned_on_stop(self):
        for enabled, prompt in ((False, "brief"), (True, " \n"), (True, "brief")):
            with self.subTest(enabled=enabled, prompt=prompt):
                entered, release = threading.Event(), threading.Event()
                def synth(*args, **kwargs):
                    entered.set()
                    release.wait(2)
                    return PCM
                synthesizer = Mock(side_effect=synth)
                provider = self.bridge(replace(config(speak_prompt=enabled), system_prompt=prompt), synthesizer=synthesizer)
                try:
                    await asyncio.wait_for(provider.start(), 0.5)
                    if enabled and prompt.strip():
                        await wait_until(entered.is_set)
                        synthesizer.assert_called_once_with(prompt, voice=None, rate_wpm=None)
                        self.assertTrue(provider._injecting_speech)
                    else:
                        await provider._briefing_task
                        synthesizer.assert_not_called()
                    await asyncio.wait_for(provider.stop(), 0.5)
                    self.assertIsNone(provider._briefing_task)
                    self.assertIsNone(provider._inject_task)
                    self.assertFalse(provider._injecting_speech)
                finally:
                    release.set()

    async def test_synthesis_failure_empty_or_unaligned_pcm_return_false_and_resume_caller(self):
        synth = Mock()
        provider = self.bridge(synthesizer=synth)
        await provider.start()
        for result in (RuntimeError("no OS speech engine"), b"", b"\0"):
            synth.side_effect = result if isinstance(result, Exception) else None
            synth.return_value = result
            with self.subTest(result=result), self.assertLogs("providers.desktop_voice_bridge", level="WARNING"):
                self.assertFalse(await provider.apply_nudge(self.nudge()))
            self.assertFalse(provider._injecting_speech)
            self.endpoint.enqueue_playback.reset_mock()
            await provider.send_audio_16k(PCM)
            self.endpoint.enqueue_playback.assert_called_once_with(PCM, epoch=0)
        await provider.stop()
        synth.reset_mock()
        self.assertFalse(await provider.speak_text("stopped"))
        synth.assert_not_called()

    async def test_failed_flush_and_rejected_playback_do_not_crash_session(self):
        provider = self.bridge()
        await provider.start()
        self.endpoint.flush = AsyncMock(side_effect=OSError("device gone"))
        with self.assertLogs("providers.desktop_voice_bridge", level="WARNING"):
            self.assertFalse(await provider.speak_text("brief"))
        self.endpoint.flush.side_effect = None
        self.endpoint.enqueue_playback.return_value = False
        with self.assertLogs("providers.desktop_voice_bridge", level="WARNING"):
            self.assertFalse(await provider.speak_text("brief"))
        self.assertTrue(provider._running)
        self.assertFalse(provider._injecting_speech)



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
        self.synthesizer = Mock(return_value=PCM)
        def factory(key, cfg, cbs):
            provider = Bridge(key, cfg, cbs, endpoint_factory=lambda *a, **kw: self.endpoint,
                              tts_synthesizer=self.synthesizer)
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
        await self.hub.start_session(config())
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
                await self.hub.start_session(config(uplink_agc=enabled), wait_for_answer=True)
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

    async def test_agent_api_spoken_prompt_while_armed_withholds_voice_reply_from_phone(self):
        import agent_api
        from test_agent_api import asgi_request, TOKEN
        app = agent_api.create_agent_app(self.hub, token=TOKEN)
        async with app.router.lifespan_context(app):
            code, _ = await asgi_request(app, "/v1/sessions", body={
                "request_id": "brief-before-dial", "provider": "desktop_voice",
                "system_prompt": "Ask for the order number, then wait.", "language": "auto",
                "wait_for_answer": True, "options": config(speak_prompt=True).options,
            })
            self.assertEqual(code, 202)
            await wait_until(lambda: self.hub.registry.active.state == "ready")
            provider = self.providers[-1]
            await wait_until(lambda: self.endpoint.enqueue_playback.called)
            self.synthesizer.assert_called_once_with("Ask for the order number, then wait.", voice=None, rate_wpm=None)
            self.assertEqual(self.hub.call_state, "armed")
            self.assertTrue(self.hub.wait_for_answer)
            await wait_until(lambda: not provider._injecting_speech)
            self.hub.broadcast_audio_downlink = AsyncMock()
            await provider._on_pcm(PCM)
            self.hub.broadcast_audio_downlink.assert_not_awaited()
            await self.hub.activate_call("manual")
            await provider._on_pcm(PCM)
            self.hub.broadcast_audio_downlink.assert_awaited_once()

    async def test_agent_api_long_nudge_receipt_does_not_wait_for_playback(self):
        import agent_api
        from test_agent_api import asgi_request, TOKEN
        self.synthesizer.return_value = PCM * 250
        app = agent_api.create_agent_app(self.hub, token=TOKEN)
        async with app.router.lifespan_context(app):
            await self.hub.start_session(config())
            session_id = self.hub.registry.active.session_id
            code, receipt = await asyncio.wait_for(asgi_request(
                app, f"/v1/sessions/{session_id}/nudges", body={
                    "request_id": "long-brief", "text": "Ask for the order number",
                    "timing": "now", "scope": "next_turn",
                },
            ), 0.5)
            self.assertEqual(code, 200)
            self.assertNotEqual(receipt["status"], "accepted")
            self.assertTrue(self.providers[-1]._injecting_speech)
            self.assertFalse(self.providers[-1]._inject_task.done())
            code, receipt = await asgi_request(app, f"/v1/sessions/{session_id}/nudges", body={
                "request_id": "wrong-scope", "text": "Ask for the order number", "scope": "session",
            })
            self.assertEqual(code, 422)
            self.assertEqual(receipt["supported_scopes"], ["next_turn"])

    async def test_speak_first_uses_local_spoken_nudge(self):
        await self.hub.start_session(config(), ai_speak_first=True)
        self.assertTrue(self.providers[-1]._injecting_speech)
        self.synthesizer.assert_called_once()
        self.assertEqual(self.synthesizer.call_args.args[0], "电话已接通，请开口。")

    async def test_default_tts_cache_prewarms_and_reuses_opening_cue(self):
        from providers import desktop_voice_bridge as mod
        mod.DesktopVoiceBridgeProvider._TTS_CACHE.clear()
        calls = []

        def fake_default_synth(text, *, voice=None, rate_wpm=None):
            calls.append((text, voice, rate_wpm))
            return PCM * 2

        ep = SimpleNamespace(start=AsyncMock(), stop=AsyncMock(),
                             enqueue_playback=Mock(), capture_failed=False)
        cbs = LiveCallbacks(*(AsyncMock() for _ in range(6)))
        with patch.object(mod, "synthesize_local_speech_16k", fake_default_synth):
            provider = mod.DesktopVoiceBridgeProvider(
                "", config(), cbs, endpoint_factory=lambda *a, **kw: ep,
            )
            provider.SPEECH_FRAME_INTERVAL = 0.001
            await provider.start()
            await provider._briefing_task
            self.assertEqual(calls, [("电话已接通，请开口。", None, mod.DesktopVoiceBridgeProvider.DEFAULT_TTS_RATE_WPM)])
            ok = await provider.speak_text("电话已接通，请开口。")
            self.assertTrue(ok)
            self.assertEqual(len(calls), 1)
            await provider.stop()
        mod.DesktopVoiceBridgeProvider._TTS_CACHE.clear()

    async def test_websocket_start_without_model(self):
        from test_call_gate import websocket, command
        ws = websocket([command("start", provider="desktop_voice", options=config().options, ai_speak_first=True)])
        with patch.object(self.server, "hub", self.hub), patch.dict(self.server.os.environ, {"GATEWAY_TOKEN": ""}):
            await self.server.ws_ui(ws)
        self.assertEqual(self.hub.active_cfg.model, "")
        self.assertEqual(self.hub.call_state, "live")


if __name__ == "__main__":
    unittest.main()
