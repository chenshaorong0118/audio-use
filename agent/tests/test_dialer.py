import subprocess
import unittest
from unittest.mock import patch

from agent.client import AgentError
from agent.dialer import prepare_dial


class DialerTests(unittest.TestCase):
    def test_safe_uris_and_platform_recommendations(self):
        cases = [
            ("phone", "+1 (415) 555-0123", "tel:+14155550123", "phone"),
            ("facetime", "415 555 0123", "facetime:4155550123", "phone"),
            ("facetime_audio", "alice+calls@example.com", "facetime-audio:alice+calls@example.com", "phone"),
            ("facetime", "alice@example.com", "facetime:alice@example.com", "phone"),
            ("meeting", "https://meet.example.com/room?id=1&key=2", "https://meet.example.com/room?id=1&key=2", "meeting"),
        ]
        with patch("agent.dialer.subprocess.run") as run, patch("agent.dialer.os.startfile", create=True) as startfile:
            for channel, target, uri, preset in cases:
                for platform, playback in (("Darwin", "AudioUse Virtual Sink"), ("Windows", "CABLE Input"), ("Linux", None)):
                    with self.subTest(channel=channel, platform=platform):
                        result = prepare_dial(channel, target, platform_name=platform)
                        self.assertEqual(result["uri"], uri)
                        self.assertEqual(result["recommended_preset"], preset)
                        self.assertEqual(result["recommended_playback_device"], playback)
                        self.assertEqual(result["automation_mode"], "url_scheme_handover")
                        self.assertIs(result["anti_bot_risk"], False)
                        self.assertIs(result["launched"], False)
                        self.assertIn("launch=True", result["human_action_required"])
            run.assert_not_called()
            startfile.assert_not_called()

    def test_invalid_targets_never_launch(self):
        cases = [(channel, target) for channel in ("phone", "facetime", "facetime_audio", "meeting", "wechat")
                 for target in ("", "   ", "123\n", "123\t", "123\x00", "123\x7f", "123\u202e", None, 123)]
        cases += [(channel, target) for channel in ("phone", "facetime", "facetime_audio")
                  for target in ("123;echo hi", "123&whoami", "$(id)", "`id`", "123|id", "123>file",
                                 "123?x=y", "123#456", "tel:123", "++123", "abc", "---", "12", "1" * 16)]
        cases += [("facetime", target) for target in ("a..b@example.com", "a@-example.com", "a@b@c.com", "a;@example.com")]
        cases += [("phone", "alice@example.com")]
        cases += [("meeting", target) for target in ("http://example.com", "file:///tmp/test", "javascript:alert(1)",
                    "https:///room", "https://", "https://[bad/", "https://host:bad/", "https://host/has space", "https://host\\evil")]
        cases += [(channel, "1" * (1025 if channel == "meeting" else 129))
                  for channel in ("phone", "facetime", "facetime_audio", "meeting", "wechat")]
        with patch("agent.dialer.subprocess.run") as run, patch("agent.dialer.os.startfile", create=True) as startfile:
            for channel, target in cases:
                with self.subTest(channel=channel, target=target), self.assertRaises(AgentError) as error:
                    prepare_dial(channel, target, launch=True, platform_name="Darwin")
                self.assertEqual(error.exception.payload["type"], "dial")
            run.assert_not_called()
            startfile.assert_not_called()

    def test_wechat_always_requires_human_even_when_launch_requested(self):
        with patch("agent.dialer.subprocess.run") as run, patch("agent.dialer.os.startfile", create=True) as startfile:
            for launch in (False, True):
                result = prepare_dial("wechat", "  小陈 (Work)  ", launch=launch, platform_name="Darwin")
                self.assertEqual(result["target"], "小陈 (Work)")
                self.assertEqual(result["automation_mode"], "human_in_the_loop")
                self.assertEqual(result["recommended_preset"], "wechat")
                self.assertIs(result["anti_bot_risk"], True)
                self.assertIs(result["launched"], False)
                self.assertNotIn("uri", result)
                self.assertIn("anti-automation risk controls", result["human_action_required"])
                self.assertEqual(len(result["steps"]), 3)
                for text in ('preset="wechat"', "AudioUse Virtual Sink", "wait_for_answer=True",
                             'gate_mode="auto_smart"', "Voice Call / Accept", "小陈 (Work)", "AudioUse Virtual Mic"):
                    self.assertIn(text, " ".join(result["steps"]))
            run.assert_not_called()
            startfile.assert_not_called()

    def test_native_launch_uses_argument_vectors(self):
        for platform, command in (("Darwin", "open"), ("Linux", "xdg-open")):
            with self.subTest(platform=platform), patch("agent.dialer.subprocess.run") as run:
                result = prepare_dial("phone", "+1 (415) 555-0123", launch=True, platform_name=platform)
                run.assert_called_once_with([command, "tel:+14155550123"], check=True)
                self.assertIs(result["launched"], True)
        with patch("agent.dialer.os.startfile", create=True) as startfile, patch("agent.dialer.subprocess.run") as run:
            self.assertTrue(prepare_dial("meeting", "https://example.com/room", launch=True, platform_name="Windows")["launched"])
            startfile.assert_called_once_with("https://example.com/room")
            run.assert_not_called()

    def test_launch_failures_and_invalid_arguments_are_structured(self):
        for failure in (OSError("missing handler"), subprocess.CalledProcessError(1, ["open"])):
            with patch("agent.dialer.subprocess.run", side_effect=failure), self.assertRaises(AgentError) as error:
                prepare_dial("phone", "112", launch=True, platform_name="Darwin")
            self.assertEqual(error.exception.payload["type"], "dial")
        with patch("agent.dialer.os.startfile", create=True, side_effect=OSError("missing handler")):
            with self.assertRaises(AgentError):
                prepare_dial("phone", "112", launch=True, platform_name="Windows")
        with patch("agent.dialer.os.startfile", create=True, side_effect=AttributeError("unavailable API")):
            with self.assertRaises(AgentError):
                prepare_dial("phone", "112", launch=True, platform_name="Windows")
        for kwargs in ({"channel": "unknown"}, {"launch": "true"}, {"platform_name": "Other", "launch": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(AgentError):
                prepare_dial(**{"channel": "phone", "target": "112", **kwargs})
        with patch("agent.dialer.platform.system", return_value="Windows"):
            self.assertEqual(prepare_dial("wechat", "Alice")["recommended_playback_device"], "CABLE Input")
