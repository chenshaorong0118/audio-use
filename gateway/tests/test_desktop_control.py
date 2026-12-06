"""Read-only macOS activity hints without a CoreAudio runtime."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import desktop_control as control
from endpoints.native_desktop import DesktopTarget


class MacOSActivityTests(unittest.TestCase):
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
