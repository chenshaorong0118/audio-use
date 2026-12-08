"""Launcher orchestration and credential boundaries, without desktop interaction."""

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent.client import AgentClient, AgentError, validate_loopback
from agent.codex_voice import codex_voice_status, start_codex_voice, stop_codex_voice

THREAD = "12345678-1234-1234-1234-123456789abc"
SECRET = "test-private-credential"


class CodexVoiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.helper = Path(self.temp.name).resolve() / "helper with spaces"
        self.helper.write_text("#!/bin/sh\nexit 0\n")
        self.helper.chmod(0o700)
        for item in (
            patch("agent.codex_voice.sys", SimpleNamespace(platform="darwin")),
            patch("agent.codex_voice._HELPER", self.helper),
            patch.dict(os.environ, {"AGENT_API_TOKEN": SECRET, "AUDIO_USE_AGENT_TOKEN": "stale"}),
        ):
            item.start()
            self.addCleanup(item.stop)

    def response(self, body=None, code=0):
        return SimpleNamespace(returncode=code, stdout=json.dumps({"status": "ok"} if body is None else body))

    def test_status_is_local_and_needs_no_token(self):
        body = {"trusted": True, "state": "idle", "bounds": [1, 2, 20, 20], "visited": 4}
        with patch("agent.codex_voice.subprocess.run", return_value=self.response(body)) as run, patch(
            "agent.codex_voice.resolve_agent_token", side_effect=AssertionError("must not resolve token"),
        ):
            self.assertEqual(codex_voice_status(helper_path=self.helper), body)
        run.assert_called_once_with(
            [str(self.helper), "status"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, env=None, timeout=5.0, check=False,
        )

    def test_all_operations_reject_other_platforms_cleanly(self):
        for platform in ("linux", "win32"):
            for operation in (codex_voice_status, start_codex_voice, stop_codex_voice):
                with self.subTest(platform=platform, operation=operation), patch(
                    "agent.codex_voice.sys", SimpleNamespace(platform=platform),
                ), patch("agent.codex_voice.subprocess.Popen") as spawn, patch("agent.codex_voice.subprocess.run") as run:
                    with self.assertRaisesRegex(AgentError, "requires macOS"):
                        operation()
                    spawn.assert_not_called()
                    run.assert_not_called()

    def test_missing_or_nonexecutable_binary_has_build_hint(self):
        for path in (Path(self.temp.name) / "missing", Path(self.temp.name), self.helper):
            if path == self.helper:
                path.chmod(0o600)
            for operation in (codex_voice_status, start_codex_voice, stop_codex_voice):
                with self.subTest(path=path, operation=operation), patch(
                    "agent.codex_voice.os.access", return_value=False,
                ), self.assertRaisesRegex(
                    AgentError, r"\./drivers/macos-codex-voice/build.sh",
                ):
                    operation(helper_path=path)

    def test_detach_returns_promptly_with_private_stdio_and_reaper(self):
        process = Mock(pid=123)
        with patch("agent.codex_voice.subprocess.Popen", return_value=process) as spawn, patch(
            "agent.codex_voice.threading.Thread",
        ) as thread, patch("agent.codex_voice.subprocess.run") as run:
            began = time.perf_counter()
            result = start_codex_voice(thread_id=THREAD, token=SECRET)
            self.assertLess(time.perf_counter() - began, 0.01)
        self.assertEqual({k: result[k] for k in ("status", "pid", "thread_id", "timeout_s", "borrow_voice_mic")}, {
            "status": "scheduled", "pid": 123, "thread_id": THREAD, "timeout_s": 15.0, "borrow_voice_mic": True,
        })
        self.assertEqual(result["instruction"],
                         "Finish your current text reply immediately so the composer returns to idle; the background helper "
                         "will focus the thread, borrow AudioUse Voice Mic, and click Start voice chat as soon as the button appears.")
        args, = spawn.call_args.args
        self.assertEqual(args, [str(self.helper), "start", "--timeout-ms", "15000", "--gateway-url",
                                "http://127.0.0.1:8767", "--thread-id", THREAD, "--borrow-voice-mic"])
        kwargs = spawn.call_args.kwargs
        self.assertTrue(kwargs["start_new_session"])
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(kwargs[stream], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"]["AUDIO_USE_AGENT_TOKEN"], SECRET)
        self.assertNotIn(SECRET, repr(args))
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertEqual(os.environ["AUDIO_USE_AGENT_TOKEN"], "stale")
        process.wait.assert_not_called()
        thread.assert_called_once_with(target=process.wait, daemon=True, name="codex-voice-reaper")
        thread.return_value.start.assert_called_once_with()
        run.assert_not_called()

    def test_synchronous_start_and_timeout_boundaries(self):
        body = {"status": "started", "verified_active": True, "mic_borrowed": True}
        with patch("agent.codex_voice.subprocess.run", return_value=self.response(body)) as run, patch(
            "agent.codex_voice.subprocess.Popen",
        ) as spawn:
            for timeout in (0.5, 15.0, 60.0):
                self.assertEqual(start_codex_voice(thread_id=THREAD.upper(), timeout_s=timeout, detach=False), body)
                args = run.call_args.args[0]
                self.assertEqual(args[args.index("--timeout-ms") + 1], str(int(timeout * 1000)))
                self.assertIn(THREAD.upper(), args)
                self.assertEqual(run.call_args.kwargs["timeout"], timeout + 15.0)
                self.assertEqual(run.call_args.kwargs["env"]["AUDIO_USE_AGENT_TOKEN"], SECRET)
            spawn.assert_not_called()

    def test_no_thread_id_means_no_navigation_argument(self):
        with patch("agent.codex_voice.subprocess.run", return_value=self.response()) as run:
            start_codex_voice(detach=False)
        self.assertNotIn("--thread-id", run.call_args.args[0])

    def test_relative_helper_paths_do_not_use_path_lookup(self):
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.helper.parent)
        with patch("agent.codex_voice.subprocess.run", return_value=self.response()) as run:
            codex_voice_status(helper_path=os.path.relpath(self.helper))
        self.assertEqual(run.call_args.args[0][0], str(self.helper))

    def test_mic_opt_out_does_not_discover_or_forward_stale_token(self):
        with patch("agent.codex_voice.resolve_agent_token", side_effect=AssertionError), patch(
            "agent.codex_voice.subprocess.run", return_value=self.response(),
        ) as run:
            start_codex_voice(detach=False, borrow_voice_mic=False)
            self.assertNotIn("--borrow-voice-mic", run.call_args.args[0])
            self.assertNotIn("AUDIO_USE_AGENT_TOKEN", run.call_args.kwargs["env"])
            stop_codex_voice(restore_mic=False)
            self.assertNotIn("--restore-mic", run.call_args.args[0])
            self.assertNotIn("AUDIO_USE_AGENT_TOKEN", run.call_args.kwargs["env"])

    def test_token_discovery_precedence_matches_client(self):
        with patch("agent.codex_voice.subprocess.run", return_value=self.response()) as run:
            for explicit, expected in (("explicit-token", "explicit-token"), (None, SECRET)):
                start_codex_voice(detach=False, token=explicit)
                self.assertEqual(run.call_args.kwargs["env"]["AUDIO_USE_AGENT_TOKEN"], expected)
            state = Path(self.temp.name) / ".audio-use"
            state.mkdir()
            (state / "agent_token").write_text("file-token\n")
            with patch.dict(os.environ, {}, clear=True), patch("agent.client.Path.home", return_value=Path(self.temp.name)):
                stop_codex_voice()
            self.assertEqual(run.call_args.kwargs["env"]["AUDIO_USE_AGENT_TOKEN"], "file-token")

    def test_invalid_or_missing_tokens_do_not_spawn(self):
        with patch("agent.codex_voice.subprocess.Popen") as spawn, patch("agent.codex_voice.subprocess.run") as run:
            with self.assertRaises(AgentError):
                start_codex_voice(token="invalid\ncredential")
            with patch.dict(os.environ, {}, clear=True), patch("agent.client.Path.home", return_value=Path(self.temp.name)):
                with self.assertRaises(AgentError):
                    stop_codex_voice()
            spawn.assert_not_called()
            run.assert_not_called()

    def test_thread_uuid_is_strict(self):
        values = ("", "../threads/x", THREAD.replace("-", ""), "{" + THREAD + "}", "urn:uuid:" + THREAD,
                  THREAD + "\n", THREAD + "?prompt=hello", "g" + THREAD[1:], 123, False)
        with patch("agent.codex_voice.subprocess.Popen") as spawn:
            for value in values:
                with self.subTest(value=value), self.assertRaisesRegex(AgentError, "UUID"):
                    start_codex_voice(thread_id=value)
            spawn.assert_not_called()

    def test_timeout_rejects_nonfinite_out_of_range_and_wrong_types(self):
        with patch("agent.codex_voice.subprocess.Popen") as spawn:
            for value in (0.49, 60.01, -1, 0, 10**1000, float("nan"), float("inf"), -float("inf"), "15", None, True):
                with self.subTest(value=value), self.assertRaisesRegex(AgentError, "timeout_s"):
                    start_codex_voice(timeout_s=value)
            spawn.assert_not_called()

    def test_boolean_options_are_strict(self):
        for options in ({"detach": 1}, {"borrow_voice_mic": "false"}):
            with self.assertRaises(AgentError):
                start_codex_voice(**options)
        with self.assertRaises(AgentError):
            stop_codex_voice(restore_mic=0)

    def test_loopback_origins_are_normalized_and_use_shared_validator(self):
        with patch("agent.codex_voice.subprocess.run", return_value=self.response()) as run:
            for url, expected in (("http://127.0.0.1:9000/", "http://127.0.0.1:9000"),
                                  ("http://localhost", "http://localhost:80"),
                                  ("http://[::1]:9001", "http://[::1]:9001")):
                with patch("agent.codex_voice.validate_loopback", wraps=validate_loopback) as validate:
                    start_codex_voice(detach=False, gateway_url=url)
                    validate.assert_called_once()
                args = run.call_args.args[0]
                self.assertEqual(args[args.index("--gateway-url") + 1], expected)

    def test_non_loopback_and_ambiguous_urls_are_rejected_without_leaks(self):
        urls = ("https://127.0.0.1:8767", "http://0.0.0.0:8767", "http://127.1:8767", "http://remote.invalid",
                "http://127.0.0.1.remote.invalid", "http://127.0.0.1:0", "http://localhost:65536", "http://localhost:bad",
                "http://[::2]:8767", "http://[::1", "http://localhost/path", "http://localhost?token=" + SECRET,
                "http://localhost#" + SECRET, "http://" + SECRET + "@localhost", "http://localhost\n", "file:///tmp/gw",
                "http://localhost\\@remote.invalid", "http://%31%32%37.0.0.1", "", None)
        with patch("agent.codex_voice.subprocess.Popen") as spawn, patch("agent.codex_voice.subprocess.run") as run:
            for url in urls:
                for operation in (start_codex_voice, stop_codex_voice):
                    with self.subTest(url=url, operation=operation), self.assertRaises(AgentError) as failure:
                        operation(gateway_url=url)
                    self.assertNotIn(SECRET, str(failure.exception))
            spawn.assert_not_called()
            run.assert_not_called()

    def test_stop_restores_by_default_and_returns_verification(self):
        for body in ({"status": "stopped", "verified_idle": True, "method": "shortcut", "mic_restored": True},
                     {"status": "already_idle", "mic_restored": True}):
            with patch("agent.codex_voice.subprocess.run", return_value=self.response(body)) as run:
                self.assertEqual(stop_codex_voice(token=SECRET, gateway_url="http://[::1]:9999"), body)
            self.assertEqual(run.call_args.args[0], [str(self.helper), "stop", "--gateway-url", "http://[::1]:9999", "--restore-mic"])
            self.assertEqual(run.call_args.kwargs["env"]["AUDIO_USE_AGENT_TOKEN"], SECRET)
            self.assertEqual(run.call_args.kwargs["timeout"], 10.0)

    def test_sync_failures_never_expose_subprocess_details(self):
        for failure in (OSError(SECRET), ValueError(SECRET), subprocess.TimeoutExpired([SECRET], 1, output=SECRET)):
            with patch("agent.codex_voice.subprocess.run", side_effect=failure):
                for operation in (codex_voice_status, stop_codex_voice):
                    with self.assertRaises(AgentError) as caught:
                        operation()
                    self.assertNotIn(SECRET, str(caught.exception))
                    self.assertIsNone(caught.exception.__cause__)
        with patch("agent.codex_voice.subprocess.run", return_value=self.response({"reason": SECRET}, code=1)):
            with self.assertRaises(AgentError) as caught:
                start_codex_voice(detach=False)
            self.assertNotIn(SECRET, json.dumps(caught.exception.payload))

    def test_detach_launch_failure_is_clean(self):
        with patch("agent.codex_voice.subprocess.Popen", side_effect=OSError(SECRET)):
            with self.assertRaises(AgentError) as caught:
                start_codex_voice()
        self.assertNotIn(SECRET, str(caught.exception))

    def test_invalid_helper_output_is_rejected(self):
        for output in ("", "not json " + SECRET, "[]", "null", "true", "1", '"string"', '{}\n{}'):
            with self.subTest(output=output), patch("agent.codex_voice.subprocess.run", return_value=SimpleNamespace(
                returncode=0, stdout=output,
            )), self.assertRaisesRegex(AgentError, "Expected a JSON object"):
                codex_voice_status()

    def test_client_exposes_resolved_origin_and_credential(self):
        client = AgentClient(host="::1", port=9876, token="explicit")
        self.assertEqual(client.base_url, "http://[::1]:9876")
        self.assertEqual(client.token, "explicit")


@unittest.skipUnless(os.sys.platform == "darwin", "native helper is macOS only")
class NativeOptionTests(unittest.TestCase):
    def test_invalid_native_options_emit_one_safe_json_line_before_any_ui_work(self):
        helper = Path(__file__).resolve().parents[2] / "drivers/macos-codex-voice/bin/codex-voice-helper"
        if not helper.is_file():
            self.skipTest("native helper has not been built")
        cases = (["start", "--thread-id", THREAD.replace("-", "")], ["start", "--timeout-ms", "nan"],
                 ["start", "--poll-ms", "0"], ["stop", "--gateway-url", "http://remote.invalid"],
                 ["stop", "--gateway-url", "http://" + SECRET + "@localhost"], ["status", "--restore-mic"],
                 ["start", "--thread-id"], ["start", "--borrow-voice-mic", "--borrow-voice-mic"], ["unknown"])
        for args in cases:
            with self.subTest(args=args):
                result = subprocess.run([str(helper), *args], capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(len(result.stdout.splitlines()), 1)
                self.assertEqual(json.loads(result.stdout)["status"], "error")
                self.assertNotIn(SECRET, result.stdout + result.stderr)
