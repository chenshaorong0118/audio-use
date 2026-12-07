"""Read-only macOS activity hints without a CoreAudio runtime."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import desktop_control as control
from endpoints import native_desktop
from endpoints.native_desktop import DesktopTarget


class PlatformHelperTests(unittest.TestCase):
    def test_platform_defaults_use_the_existing_capture_module_hooks(self):
        from endpoints import macos_capture, windows_capture
        target = DesktopTarget(23, "WeChat")
        for is_windows, module, name in (
            (True, windows_capture, "WindowsCaptureEndpoint"),
            (False, macos_capture, "MacOSCaptureEndpoint"),
        ):
            with patch.object(native_desktop, "windows_capture_platform", return_value=is_windows), patch.object(
                module, "list_targets", return_value=[target],
            ) as targets, patch.object(module, name) as factory:
                self.assertEqual(native_desktop.list_platform_targets("wechat"), [target])
                targets.assert_called_once_with("wechat")
                self.assertIs(native_desktop.create_platform_endpoint(23, on_pcm=None), factory.return_value)
                self.assertEqual(factory.call_args.kwargs.get("allow_system_loopback"), False if is_windows else None)

    def test_platform_construction_and_legacy_target_alias(self):
        self.assertIs(native_desktop.platform_targets, native_desktop.list_platform_targets)
        on_pcm, windows, macos = Mock(), Mock(), Mock()
        for is_windows, factory in ((True, windows), (False, macos)):
            endpoint = native_desktop.create_platform_endpoint(
                23, on_pcm=on_pcm, playback=0, is_windows=lambda: is_windows,
                windows_factory=windows, macos_factory=macos,
            )
            self.assertIs(endpoint, factory.return_value)
        windows.assert_called_once_with(23, on_pcm=on_pcm, playback=0, allow_system_loopback=False)
        macos.assert_called_once_with(23, on_pcm=on_pcm, playback=0)
        with self.assertRaisesRegex(native_desktop.UnsupportedPlatformOption, "only available on Windows"):
            native_desktop.create_platform_endpoint(
                23, on_pcm=on_pcm, allow_system_loopback=True, is_windows=lambda: False,
                macos_factory=macos,
            )
        self.assertEqual(macos.call_count, 1)

    def test_settings_bundle_filter_is_shared_and_case_insensitive(self):
        from providers import desktop_voice_bridge
        self.assertIs(control.is_ignored_settings_bundle, desktop_voice_bridge.is_ignored_settings_bundle)
        for bundle in (*native_desktop.IGNORED_SETTINGS_BUNDLES, "COM.APPLE.OTHER-SETTINGS.EXTENSION"):
            self.assertTrue(native_desktop.is_ignored_settings_bundle(bundle.upper()))
        for bundle in (None, "", "com.openai.chat", "com.apple.avconferenced"):
            self.assertFalse(native_desktop.is_ignored_settings_bundle(bundle))


class MacOSActivityTests(unittest.TestCase):
    def test_system_input_borrows_and_restores_through_shared_hal(self):
        current = [10]
        devices = {10: ("physical", "Built-in Mic"), 11: ("AudioUseVoiceMic_UID", "Voice Mic")}
        def read(obj, selector, scope=b"glob"):
            return current if selector == b"dIn " else list(devices) if selector == b"dev#" else [1]
        def write(obj, selector, value):
            current[0] = value
            return 0
        hal = SimpleNamespace(
            read_u32_list=read,
            read_string=lambda obj, selector: devices[obj][0 if selector == b"uid " else 1],
            set_u32=Mock(side_effect=write),
        )
        manager = control._MacSystemInput()
        with patch.object(control, "sys", SimpleNamespace(platform="darwin")), patch.object(
            manager, "_hal", return_value=(hal, None),
        ):
            borrowed = manager.set_mode("voice_mic")
            self.assertTrue(borrowed["borrowed"])
            self.assertTrue(borrowed["on_voice_mic"])
            self.assertEqual(borrowed["saved_name"], "Built-in Mic")
            manager.restore_if_borrowed()
            self.assertEqual(manager.status()["uid"], "physical")
            self.assertFalse(manager.status()["borrowed"])
        self.assertEqual([call.args for call in hal.set_u32.call_args_list],
                         [(1, b"dIn ", 11), (1, b"dIn ", 10)])

    def test_handle_activity_survives_unavailable_coreaudio(self):
        target = DesktopTarget(1, "avconferenced", handle=SimpleNamespace(
            is_running=True, is_inputting=False, is_outputting=True,
        ))
        with patch.object(control, "sys", SimpleNamespace(platform="darwin")), patch.object(
            control._MacSystemInput, "_hal", side_effect=OSError("unavailable"),
        ):
            result, = control.enrich_desktop_targets([target])
        self.assertEqual(result, target.snapshot() | {
            "is_running": True, "is_inputting": False, "is_outputting": True,
        })

    def test_activity_fallback_and_virtual_mic_tag_are_preserved(self):
        target = DesktopTarget(1, "avconferenced", instance=101)
        def read(ca, obj, selector, scope=b"glob"):
            return {(1, b"dev#"): [11], (101, b"prun"): [1],
                    (101, b"piri"): [1], (101, b"piro"): [0],
                    (101, b"pdv#"): [11]}.get((obj, selector), [])
        with patch.object(control, "sys", SimpleNamespace(platform="darwin")), patch.object(
            control._MacSystemInput, "_hal", return_value=(object(), object()),
        ), patch.object(control._MacSystemInput, "_read_u32_list", side_effect=read), patch.object(
            control._MacSystemInput, "_read_str", return_value="AudioUseVirtualMic_UID",
        ):
            result, = control.enrich_desktop_targets(iter([target]))
        self.assertEqual(result, target.snapshot() | {
            "is_running": True, "is_inputting": True, "is_outputting": False,
            "active_virtual_mic": "call",
        })

    def test_unreadable_property_does_not_hide_other_flags(self):
        target = DesktopTarget(1, "audio", instance=101, handle=SimpleNamespace(is_inputting=False))
        def read(ca, obj, selector, scope=b"glob"):
            if selector == b"prun":
                raise OSError("process disappeared")
            return [1] if selector == b"piro" else []
        with patch.object(control, "sys", SimpleNamespace(platform="darwin")), patch.object(
            control._MacSystemInput, "_hal", return_value=(object(), object()),
        ), patch.object(control._MacSystemInput, "_read_u32_list", side_effect=read):
            result, = control.enrich_desktop_targets([target])
        self.assertNotIn("is_running", result)
        self.assertIs(result["is_inputting"], False)
        self.assertIs(result["is_outputting"], True)

    def test_probe_filters_telephony_and_uses_activity_flags(self):
        from endpoints import macos_capture
        targets = [DesktopTarget(i, name, handle=SimpleNamespace(is_running=i == 2))
                   for i, name in enumerate(("Phone", "avconferenced", "callservicesd", "MacInCallService", "InCallService"))]
        with patch.object(control, "sys", SimpleNamespace(platform="darwin")), patch.object(
            macos_capture, "list_targets", return_value=targets,
        ), patch.object(control._MacSystemInput, "_hal", return_value=(None, None)):
            result = control.probe_macos_call_processes()
        self.assertEqual([p["name"] for p in result["telephony_processes"]],
                         [t.name for t in targets[1:]])
        self.assertTrue(result["telephony_processes"][1]["is_running"])
        with patch.object(control, "sys", SimpleNamespace(platform="darwin")), patch.object(
            macos_capture, "list_targets", side_effect=OSError("CoreAudio unavailable"),
        ):
            self.assertEqual(control.probe_macos_call_processes(), {})

    def test_non_macos_keeps_snapshots_unchanged_and_does_not_probe(self):
        target = DesktopTarget(1, "audio", handle=SimpleNamespace(is_running=True))
        with patch.object(control, "sys", SimpleNamespace(platform="win32")), patch.object(
            control._MacSystemInput, "_hal",
        ) as hal:
            self.assertEqual(control.enrich_desktop_targets([target]), [target.snapshot()])
            self.assertEqual(control.probe_macos_call_processes(), {})
            hal.assert_not_called()
