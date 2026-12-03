import io
import json
import os
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from unittest.mock import patch

import httpx

from agent import doctor
from agent.cli import main


TOKEN = "sentinel-auth-P48m"
OPENAI_KEY = "sentinel-openai-H2sb"
GEMINI_KEY = "sentinel-gemini-V4ct"
UNKNOWN_MODELS = {"openai": {"key_configured": "unknown"}, "gemini": {"key_configured": "unknown"}}
ENDPOINTS = {"endpoints": [{"id": "desktop"}], "active_endpoint_id": "desktop"}
MODELS = {"openai": {"key_configured": True}, "gemini": {"key_configured": False}}


class DoctorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = ExitStack()
        self.addCleanup(self.context.close)
        self.context.enter_context(patch.dict(os.environ, {
            "AGENT_API_HOST": "localhost", "AGENT_API_PORT": "9876", "AGENT_API_TOKEN": TOKEN,
            "OPENAI_API_KEY": OPENAI_KEY, "GEMINI_API_KEY": GEMINI_KEY,
            "HTTP_PROXY": "http://proxy.invalid:8123", "ALL_PROXY": "http://proxy.invalid:8123",
        }))
        self.use_platform("Linux", "6.8", "6.8.0")
        self.context.enter_context(patch.object(doctor, "_has_module", return_value=True))

    def use_platform(self, system, release, version):
        self.context.enter_context(patch.object(doctor.platform, "system", return_value=system))
        self.context.enter_context(patch.object(doctor.platform, "release", return_value=release))
        self.context.enter_context(patch.object(doctor.platform, "version", return_value=version))
        if system == "Darwin":
            self.context.enter_context(patch.object(doctor.platform, "mac_ver", return_value=(version, (), "arm64")))

    def fake_http(self, replies=None, *, anonymous=False):
        replies = {} if replies is None else replies
        paths = []
        real_client = httpx.AsyncClient

        def handle(request):
            self.assertEqual(request.url.host, "127.0.0.1")
            self.assertEqual(request.url.port, 9876)
            self.assertEqual(request.headers["Host"], "127.0.0.1:9876")
            self.assertEqual(request.headers.get("Authorization"), None if anonymous else f"Bearer {TOKEN}")
            paths.append(request.url.path)
            if request.url.path not in replies:
                raise httpx.ConnectError(f"offline: {TOKEN} {OPENAI_KEY}", request=request)
            return replies[request.url.path]

        def client(**kwargs):
            self.assertIs(kwargs["trust_env"], False)
            self.assertIs(kwargs["follow_redirects"], False)
            return real_client(transport=httpx.MockTransport(handle), **kwargs)

        self.context.enter_context(patch("agent.client.httpx.AsyncClient", side_effect=client))
        return paths

    def assert_no_secret(self, output):
        for secret in (TOKEN, OPENAI_KEY, GEMINI_KEY, "auth-P48m", "openai-H2sb", "gemini-V4ct"):
            self.assertNotIn(secret, output)

    def test_native_capture_os_boundaries(self):
        for system, release, version, supported in (
            ("Darwin", "23.1.0", "14.1", False), ("Darwin", "23.2.0", "14.2.0", True),
            ("Darwin", "23.2.0", "", "unknown"), ("Windows", "11", "10.0.20347", False),
            ("Windows", "11", "10.0.20348", True), ("Windows", "11", "invalid", "unknown"),
        ):
            with self.subTest(system=system, version=version):
                self.use_platform(system, release, version)
                result = doctor._os_status()
                self.assertEqual((result["platform"], result["release"]), (system, release))
                self.assertEqual(result["native_process_capture_supported"], supported)

    async def test_blackhole_identity_direction_and_permission(self):
        self.use_platform("Darwin", "23.2.0", "14.2")
        self.fake_http()
        with patch.object(doctor, "_mac_devices", return_value=[
            doctor._AudioDevice("MacBook Microphone", "builtin", "recording"),
            doctor._AudioDevice("BlackHole 2ch", "BlackHole2ch_UID", "duplex"),
        ]):
            report = await doctor.diagnose()
        desktop = report["desktop"]
        self.assertEqual(desktop["virtual_devices"], [{
            "name": "BlackHole 2ch", "id": "BlackHole2ch_UID", "direction": "duplex", "driver": "blackhole",
        }])
        self.assertIs(desktop["virtual_microphone"], True)
        self.assertEqual(desktop["permission_status"], "unknown")
        self.assertEqual(desktop["native_capture_dependency"], {"name": "catap", "status": "installed"})
        self.assertIn("BlackHole", desktop["routing_hint"])
        self.assertTrue(any(action["kind"] == "human_required" and "System Settings" in action["message"]
                            for action in report["next_actions"]))

    async def test_audiouse_pair_identity_direction_and_routing(self):
        self.use_platform("Darwin", "26.3.0", "27.3")
        self.fake_http()
        for mic_name, mic_uid, sink_name, sink_uid in (
            ("AudioUse Virtual Mic", "AudioUseVirtualMic_UID", "AudioUse Virtual Sink", "AudioUseVirtualSink_UID"),
            ("Renamed Mic", "AudioUseVirtualMic_UID", "Renamed Sink", "AudioUseVirtualSink_UID"),
            ("AudioUse Virtual Mic", "other-input", "AudioUse Virtual Sink", "other-output"),
        ):
            with self.subTest(mic_name=mic_name, mic_uid=mic_uid), patch.object(doctor, "_mac_devices", return_value=[
                doctor._AudioDevice(mic_name, mic_uid, "recording"),
                doctor._AudioDevice(sink_name, sink_uid, "playback"),
                doctor._AudioDevice("BlackHole 2ch", "BlackHole2ch_UID", "duplex"),
            ]):
                report = await doctor.diagnose()
            desktop = report["desktop"]
            self.assertIs(desktop["virtual_microphone"], True)
            self.assertEqual(desktop["virtual_devices"][:2], [
                {"name": mic_name, "id": mic_uid, "direction": "input", "driver": "audiouse"},
                {"name": sink_name, "id": sink_uid, "direction": "output", "driver": "audiouse"},
            ])
            self.assertIn("gateway playback to 'AudioUse Virtual Sink'", desktop["routing_hint"])
            self.assertIn("'AudioUse Virtual Mic' as the call app microphone", desktop["routing_hint"])
            actions = report["next_actions"]
            self.assertFalse(any("Install BlackHole" in action["message"] for action in actions))
            self.assertTrue(any(desktop["routing_hint"] in action["message"] for action in actions))

    async def test_audiouse_partial_pair_and_wrong_direction(self):
        self.use_platform("Darwin", "26.3.0", "27.3")
        self.fake_http()
        for devices, microphone, count in (
            ([doctor._AudioDevice("AudioUse Virtual Mic", "AudioUseVirtualMic_UID", "recording")], True, 1),
            ([doctor._AudioDevice("AudioUse Virtual Sink", "AudioUseVirtualSink_UID", "playback")], False, 1),
            ([doctor._AudioDevice("AudioUse Virtual Mic", "AudioUseVirtualMic_UID", "duplex")], False, 0),
            ([doctor._AudioDevice("AudioUse Virtual Mic Preview", "other", "recording")], False, 0),
        ):
            with self.subTest(devices=devices), patch.object(doctor, "_mac_devices", return_value=devices):
                report = await doctor.diagnose()
            desktop = report["desktop"]
            self.assertIs(desktop["virtual_microphone"], microphone)
            self.assertEqual(len(desktop["virtual_devices"]), count)
            self.assertNotIn("AudioUse", desktop["routing_hint"])

    async def test_audiouse_pair_without_blackhole_is_complete(self):
        self.use_platform("Darwin", "26.3.0", "27.3")
        self.fake_http()
        with patch.object(doctor, "_mac_devices", return_value=[
            doctor._AudioDevice("AudioUse Virtual Mic", "AudioUseVirtualMic_UID", "recording"),
            doctor._AudioDevice("AudioUse Virtual Sink", "AudioUseVirtualSink_UID", "playback"),
        ]):
            report = await doctor.diagnose()
        self.assertIs(report["desktop"]["virtual_microphone"], True)
        self.assertFalse(any("Install BlackHole" in action["message"] for action in report["next_actions"]))
        self.assertTrue(any("Select the virtual microphone" in action["message"] for action in report["next_actions"]))

    async def test_audiouse_dual_pairs_and_voice_name_or_uid(self):
        self.use_platform("Darwin", "26.3.0", "27.3")
        self.fake_http()
        original = [
            doctor._AudioDevice("AudioUse Virtual Mic", "AudioUseVirtualMic_UID", "recording"),
            doctor._AudioDevice("AudioUse Virtual Sink", "AudioUseVirtualSink_UID", "playback"),
        ]
        for mic_name, mic_uid, sink_name, sink_uid in (
            ("AudioUse Voice Mic", "AudioUseVoiceMic_UID", "AudioUse Voice Sink", "AudioUseVoiceSink_UID"),
            ("AUDIOUSE VOICE MIC", "other-mic", "AUDIOUSE VOICE SINK", "other-sink"),
            ("renamed mic", "AudioUseVoiceMic_UID", "renamed sink", "AudioUseVoiceSink_UID"),
        ):
            voice = [doctor._AudioDevice(mic_name, mic_uid, "recording"),
                     doctor._AudioDevice(sink_name, sink_uid, "playback")]
            for devices in (voice, original + voice):
                with self.subTest(devices=devices), patch.object(doctor, "_mac_devices", return_value=devices):
                    report = await doctor.diagnose()
                desktop = report["desktop"]
                self.assertIs(desktop["virtual_microphone"], True)
                self.assertEqual([(d["id"], d["driver"], d["direction"]) for d in desktop["virtual_devices"]],
                                 [(d.id, "audiouse", "input" if d.direction == "recording" else "output")
                                  for d in devices])
                self.assertIn("AudioUse Voice Mic", desktop["routing_hint"])
                self.assertIn("AudioUse Voice Sink", desktop["routing_hint"])
                self.assertEqual("AudioUse Virtual Mic" in desktop["routing_hint"], len(devices) == 4)
                self.assertFalse(any("Install BlackHole" in a["message"] for a in report["next_actions"]))

    async def test_audiouse_voice_partial_wrong_direction_and_mixed_pairs(self):
        self.use_platform("Darwin", "26.3.0", "27.3")
        self.fake_http()
        for devices, microphone, directions in (
            ([doctor._AudioDevice("AudioUse Voice Mic", "AudioUseVoiceMic_UID", "recording")], True, ["input"]),
            ([doctor._AudioDevice("AudioUse Voice Sink", "AudioUseVoiceSink_UID", "playback")], False, ["output"]),
            ([doctor._AudioDevice("AudioUse Voice Mic", "AudioUseVoiceMic_UID", "duplex"),
              doctor._AudioDevice("AudioUse Voice Sink", "AudioUseVoiceSink_UID", "recording"),
              doctor._AudioDevice("AudioUse Voice Mic Preview", "other", "recording")], False, []),
            ([doctor._AudioDevice("AudioUse Virtual Mic", "AudioUseVirtualMic_UID", "recording"),
              doctor._AudioDevice("AudioUse Voice Sink", "AudioUseVoiceSink_UID", "playback")], True, ["input", "output"]),
        ):
            with self.subTest(devices=devices), patch.object(doctor, "_mac_devices", return_value=devices):
                report = await doctor.diagnose()
            desktop = report["desktop"]
            self.assertIs(desktop["virtual_microphone"], microphone)
            self.assertEqual([d["direction"] for d in desktop["virtual_devices"]], directions)
            self.assertNotIn("AudioUse", desktop["routing_hint"])

    async def test_windows_vb_cable_route_uses_render_then_capture(self):
        self.use_platform("Windows", "11", "10.0.20348")
        self.fake_http()
        with patch.object(doctor, "_windows_devices", return_value=[
            doctor._AudioDevice("CABLE Input (VB-Audio Virtual Cable)", "playback-id", "playback"),
            doctor._AudioDevice("CABLE Output (VB-Audio Virtual Cable)", "recording-id", "recording"),
        ]):
            report = await doctor.diagnose()
        desktop = report["desktop"]
        self.assertIs(desktop["virtual_microphone"], True)
        self.assertEqual([(d["id"], d["direction"], d["driver"]) for d in desktop["virtual_devices"]], [
            ("playback-id", "playback", "vb_cable"), ("recording-id", "recording", "vb_cable"),
        ])
        self.assertIn("CABLE Input (playback)", desktop["routing_hint"])
        self.assertIn("CABLE Output (recording)", desktop["routing_hint"])
        self.assertTrue(any(action["kind"] == "human_required" and "Select" in action["message"]
                            for action in report["next_actions"]))

    async def test_windows_native_capture_dependency_and_minimum_build(self):
        self.fake_http()
        for version, installed, expected in (
            ("10.0.20347", False, "unsupported"),
            ("10.0.20348", False, "missing"),
            ("10.0.26200", True, "installed"),
        ):
            with self.subTest(version=version):
                self.use_platform("Windows", "11", version)
                with patch.object(doctor, "_windows_devices", return_value="unknown"), patch.object(
                    doctor, "_has_module", side_effect=lambda name: name != "comtypes" or installed,
                ) as dependency:
                    report = await doctor.diagnose()
                self.assertEqual(report["desktop"]["native_capture_dependency"], {
                    "name": "comtypes", "status": expected,
                })
                actions = report["next_actions"]
                self.assertEqual(any("20348" in action["message"] for action in actions), expected == "unsupported")
                self.assertEqual(any("windows-capture" in action.get("command", "") for action in actions),
                                 expected == "missing")
                if expected != "unsupported":
                    dependency.assert_any_call("comtypes")

    async def test_install_commands_and_human_steps_are_separate(self):
        self.use_platform("Darwin", "23.2.0", "14.2")
        self.fake_http()
        with patch.object(doctor, "_mac_devices", return_value=[]), \
             patch.object(doctor, "_has_module", return_value=False), \
             patch.object(doctor.shutil, "which", return_value="/opt/homebrew/bin/brew"):
            report = await doctor.diagnose()
        actions = report["next_actions"]
        commands = {action["command"] for action in actions if action["kind"] == "agent_executable"}
        self.assertEqual(commands, {'pip install -e ".[mcp]"', 'brew install --cask blackhole-2ch', 'python gateway/server.py'})
        self.assertTrue(any(action["kind"] == "human_required" for action in actions))
        self.assertTrue(all("command" not in action for action in actions if action["kind"] == "human_required"))
        self.use_platform("Windows", "11", "10.0.20348")
        with patch.object(doctor, "_windows_devices", return_value=[
            doctor._AudioDevice("CABLE Input", "playback-id", "playback"),
        ]):
            report = await doctor.diagnose()
        self.assertIs(report["desktop"]["virtual_microphone"], False)
        self.assertTrue(any(action["kind"] == "human_required" and "administrator" in action["message"]
                            for action in report["next_actions"]))

    async def test_offline_report_stays_complete_and_drops_transport_error(self):
        paths = self.fake_http()
        report = await doctor.diagnose()
        self.assertCountEqual(paths, ["/v1/endpoints", "/v1/diagnostics"])
        self.assertEqual(set(report), {"version", "os", "gateway", "desktop", "next_actions"})
        self.assertEqual(report["gateway"], {
            "reachable": False, "authenticated": "unknown", "models": UNKNOWN_MODELS,
            "endpoints_summary": {"count": "unknown", "has_active_endpoint": "unknown"},
        })
        self.assertEqual(report["desktop"]["virtual_microphone"], "unknown")
        self.assert_no_secret(json.dumps(report))

    async def test_console_key_guidance_only_when_both_voice_engines_are_unconfigured(self):
        models = {"openai": {"key_configured": False}, "gemini": {"key_configured": False}}
        replies = {
            "/v1/endpoints": httpx.Response(200, json=ENDPOINTS),
            "/v1/diagnostics": httpx.Response(200, json={"models": models, "any_voice_ready": False}),
        }
        self.fake_http(replies)
        for openai, gemini in ((False, False), (True, False), (False, True)):
            with self.subTest(openai=openai, gemini=gemini):
                models["openai"]["key_configured"] = openai
                models["gemini"]["key_configured"] = gemini
                replies["/v1/diagnostics"] = httpx.Response(200, json={
                    "models": models, "any_voice_ready": openai or gemini,
                })
                report = await doctor.diagnose()
                key_actions = [action for action in report["next_actions"]
                               if "http://127.0.0.1:8765" in action["message"]]
                self.assertEqual(len(key_actions), int(not (openai or gemini)))
                if key_actions:
                    self.assertEqual(key_actions[0]["kind"], "human_required")
                    self.assertIn("OpenAI or Gemini", key_actions[0]["message"])
                    self.assertIn("custom realtime server", key_actions[0]["message"])

    async def test_missing_token_probes_reachability_without_credentials(self):
        paths = self.fake_http({"/v1/endpoints": httpx.Response(401, text=OPENAI_KEY)}, anonymous=True)
        with patch.object(doctor, "resolve_agent_token", side_effect=doctor.AgentError("configuration", TOKEN)):
            report = await doctor.diagnose()
        self.assertEqual(paths, ["/v1/endpoints"])
        self.assertIs(report["gateway"]["reachable"], True)
        self.assertIs(report["gateway"]["authenticated"], False)
        self.assertEqual(report["gateway"]["models"], UNKNOWN_MODELS)
        self.assert_no_secret(json.dumps(report))

    async def test_unauthorized_report_ignores_raw_response(self):
        self.fake_http({path: httpx.Response(401, json={"detail": TOKEN, "models": MODELS})
                        for path in ("/v1/endpoints", "/v1/diagnostics")})
        report = await doctor.diagnose()
        self.assertIs(report["gateway"]["reachable"], True)
        self.assertIs(report["gateway"]["authenticated"], False)
        self.assertEqual(report["gateway"]["models"], UNKNOWN_MODELS)
        self.assert_no_secret(json.dumps(report))

    async def test_legacy_gateway_uses_endpoints_and_marks_keys_unknown(self):
        self.fake_http({
            "/v1/endpoints": httpx.Response(200, json=ENDPOINTS),
            "/v1/diagnostics": httpx.Response(404, text=GEMINI_KEY),
        })
        report = await doctor.diagnose()
        self.assertEqual(report["gateway"], {
            "reachable": True, "authenticated": True, "models": UNKNOWN_MODELS,
            "endpoints_summary": {"count": 1, "has_active_endpoint": True},
        })
        self.assert_no_secret(json.dumps(report))

    async def test_redirect_is_not_followed_and_non_loopback_is_rejected(self):
        paths = self.fake_http({path: httpx.Response(302, headers={"Location": "http://proxy.invalid/next"})
                                for path in ("/v1/endpoints", "/v1/diagnostics")})
        rejected = await doctor.diagnose(host="proxy.invalid")
        self.assertEqual(paths, [])
        self.assertEqual(rejected["gateway"]["reachable"], "unknown")
        report = await doctor.diagnose(host="::1")
        self.assertCountEqual(paths, ["/v1/endpoints", "/v1/diagnostics"])
        self.assertIs(report["gateway"]["reachable"], True)
        self.assertEqual(report["gateway"]["authenticated"], "unknown")

    def test_cli_whitelists_success_response_and_local_device_strings(self):
        self.use_platform("Darwin", "23.2.0", "14.2")
        self.fake_http({
            "/v1/endpoints": httpx.Response(200, json={
                "endpoints": [{"id": TOKEN, "key": OPENAI_KEY}], "active_endpoint_id": TOKEN,
            }),
            "/v1/diagnostics": httpx.Response(200, json={
                "models": {"openai": {"key_configured": True, "api_key": OPENAI_KEY},
                           "gemini": {"key_configured": GEMINI_KEY}, TOKEN: {"key_configured": True}},
                "error": TOKEN,
            }),
        })
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), patch.object(doctor, "_mac_devices", return_value=[
            doctor._AudioDevice(f"BlackHole {TOKEN}", f"uid-{GEMINI_KEY}", "duplex"),
        ]):
            code = main(["--host", "localhost", "doctor", "--token", TOKEN, "--port", "9876", "--json"])
        self.assertEqual((code, stderr.getvalue()), (0, ""))
        self.assertEqual(len(stdout.getvalue().splitlines()), 1)
        self.assert_no_secret(stdout.getvalue() + stderr.getvalue())
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["gateway"]["models"], {
            "openai": {"key_configured": True}, "gemini": {"key_configured": "unknown"},
        })
        self.assertEqual(report["desktop"]["virtual_devices"][0]["name"], "unknown")

        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["doctor", "--port", TOKEN, "--json"]), 2)
        self.assert_no_secret(output.getvalue())
