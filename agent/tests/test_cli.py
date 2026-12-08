import io
import json
import sys
import shlex
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import AsyncMock, patch

from agent.cli import main
from agent.client import AgentError


class CLITests(unittest.TestCase):
    def invoke(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_codex_voice_status_local_debug_opt_in(self):
        with patch("agent.cli.AgentClient") as client, patch("agent.cli.codex_voice_status", return_value={"state": "idle"}) as status:
            self.assertEqual(self.invoke("codex-voice", "status", "--local", "--json"), (0, '{"state":"idle"}\n', ""))
            client.assert_not_called()
            status.assert_called_once_with()

    def test_codex_voice_forwards_defaults_and_flags_with_resolved_connection(self):
        defaults = {"thread_id": None, "timeout_s": 15.0, "detach": True,
                    "borrow_voice_mic": True, "restore_mic": True}
        for action, flags, overrides in (
            ("status", [], {}), ("start", [], {}), ("stop", [], {}),
            ("start", ["--thread-id", "thread", "--timeout-s", "20", "--no-detach", "--no-borrow-mic"],
             {"thread_id": "thread", "timeout_s": 20.0, "detach": False, "borrow_voice_mic": False}),
            ("stop", ["--no-restore-mic"], {"restore_mic": False}),
        ):
            with (
                self.subTest(action=action, flags=flags),
                patch("agent.cli.AgentClient") as client,
                patch("agent.cli.codex_voice_status") as status,
                patch("agent.cli.start_codex_voice") as start,
                patch("agent.cli.stop_codex_voice") as stop,
            ):
                client.return_value.codex_voice = AsyncMock(return_value={"status": "ok"})
                code, output, error = self.invoke("codex-voice", action, *flags, "--host", "::1", "--port", "9876",
                                                  "--token", "explicit", "--json")
                self.assertEqual((code, json.loads(output), error), (0, {"status": "ok"}, ""))
                client.assert_called_once_with(host="::1", port=9876, token="explicit")
                client.return_value.codex_voice.assert_awaited_once_with(action=action, **{**defaults, **overrides})
                status.assert_not_called()
                start.assert_not_called()
                stop.assert_not_called()

    def test_codex_voice_local_start_stop_use_direct_helpers(self):
        for action, flags, expected in (
            ("start", [], {"thread_id": None, "timeout_s": 15.0, "detach": True, "borrow_voice_mic": True}),
            ("start", ["--thread-id", "thread", "--timeout-s", "20", "--no-detach", "--no-borrow-mic"],
             {"thread_id": "thread", "timeout_s": 20.0, "detach": False, "borrow_voice_mic": False}),
            ("stop", [], {"restore_mic": True}),
            ("stop", ["--no-restore-mic"], {"restore_mic": False}),
        ):
            with self.subTest(action=action, flags=flags), patch("agent.cli.AgentClient") as client, patch(
                "agent.cli." + ("start_codex_voice" if action == "start" else "stop_codex_voice"),
                return_value={"status": "ok"},
            ) as operation:
                code, output, error = self.invoke("codex-voice", action, "--local", *flags, "--host", "::1", "--port", "9876", "--token", "explicit", "--json")
                self.assertEqual((code, json.loads(output), error), (0, {"status": "ok"}, ""))
                client.assert_not_called()
                operation.assert_called_once_with(**expected, gateway_url="http://[::1]:9876", token="explicit")

    def test_codex_voice_local_without_mic_does_not_require_gateway_credentials(self):
        with patch("agent.cli.AgentClient") as client, patch("agent.cli.start_codex_voice", return_value={}) as start:
            self.assertEqual(self.invoke("codex-voice", "start", "--local", "--no-borrow-mic", "--json")[0], 0)
            client.assert_not_called()
            self.assertIsNone(start.call_args.kwargs["token"])
            self.assertIs(start.call_args.kwargs["borrow_voice_mic"], False)

    def test_codex_voice_errors_and_action_validation(self):
        for args in ([], ["unknown"], ["start", "--timeout-s", "invalid"]):
            self.assertEqual(self.invoke("codex-voice", *args, "--json")[0], 2)
        error = AgentError("platform", "Codex Desktop Voice control requires macOS")
        with patch("agent.cli.AgentClient") as client:
            client.return_value.codex_voice = AsyncMock(side_effect=error)
            code, output, stderr = self.invoke("codex-voice", "status", "--json")
        self.assertEqual((code, json.loads(output), stderr), (1, {"error": error.payload}, ""))
        with patch("agent.cli.codex_voice_status", side_effect=error):
            code, output, stderr = self.invoke("codex-voice", "status", "--local", "--json")
        self.assertEqual((code, json.loads(output), stderr), (1, {"error": error.payload}, ""))

    def test_providers_and_custom_start_options(self):
        with patch("agent.cli.AgentClient") as client:
            client.return_value.providers = AsyncMock(return_value={"providers": []})
            code, output, error = self.invoke("providers", "--json")
            self.assertEqual((code, json.loads(output), error), (0, {"providers": []}, ""))
            client.return_value.providers.assert_awaited_once_with()
            client.return_value.start = AsyncMock(return_value={"session_id": "s"})
            self.assertEqual(self.invoke("start", "--provider", "custom_voice", "--options-json", '{"voice_id":"42"}', "--json")[0], 0)
            self.assertEqual(client.return_value.start.await_args.kwargs["options"], {"voice_id": "42"})
            self.assertEqual(client.return_value.start.await_args.kwargs["provider"], "custom_voice")
        for value in ("{", "[]", "null", "true", '"string"'):
            with self.subTest(value=value), patch("agent.cli.AgentClient") as client:
                code, output, error = self.invoke("start", "--provider", "custom", "--options-json", value, "--json")
                self.assertEqual((code, error), (2, ""))
                self.assertEqual(json.loads(output)["error"]["type"], "arguments")
                client.assert_not_called()
        self.assertEqual(self.invoke("start", "--provider", " ", "--json")[0], 2)

    def test_dial_is_local_and_preview_by_default(self):
        with patch("agent.cli.AgentClient") as client, patch("agent.cli.prepare_dial", return_value={"launched": False}) as dial:
            for launch in (False, True):
                args = ["--launch"] if launch else []
                code, output, error = self.invoke("dial", "--channel", "wechat", "--target", "Alice", *args, "--json")
                self.assertEqual((code, json.loads(output), error), (0, {"launched": False}, ""))
                dial.assert_called_with(channel="wechat", target="Alice", launch=launch)
            client.assert_not_called()
        for args in ([], ["--channel", "phone"], ["--channel", "unknown", "--target", "112"]):
            self.assertEqual(self.invoke("dial", *args, "--json")[0], 2)
        code, output, _ = self.invoke("dial", "--channel", "meeting", "--target", "file:///tmp/a", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["error"]["type"], "dial")

    def test_mcp_config_for_all_clients_and_transports(self):
        for name in ("codex", "claude", "grok", "antigravity", "generic"):
            for transport in ("stdio", "streamable-http"):
                with self.subTest(client=name, transport=transport), patch("agent.cli.AgentClient") as client:
                    code, output, error = self.invoke("mcp-config", "--client", name, "--command", "/a path/audio-use-mcp",
                                                       "--transport", transport, "--json")
                    self.assertEqual((code, error), (0, ""))
                    result = json.loads(output)
                    self.assertEqual(result["client"], name)
                    self.assertEqual(result["command"], "/a path/audio-use-mcp")
                    self.assertEqual(result["args"], ["--transport", transport])
                    self.assertTrue(result["notes"])
                    if name in ("codex", "grok"):
                        # The generated values use JSON strings/arrays, a TOML subset (also on Python 3.10).
                        lines = result["config_snippet"].splitlines()
                        self.assertEqual(lines[0], "[mcp_servers.audio-use]")
                        config = {key.strip(): json.loads(value) for key, value in
                                  (line.split("=", 1) for line in lines[1:])}
                        if transport == "stdio":
                            self.assertEqual(config, {"command": result["command"], "args": result["args"]})
                            self.assertEqual(shlex.split(result["cli_command"]),
                                             [name, "mcp", "add", "audio-use", "--", result["command"], *result["args"]])
                        else:
                            self.assertEqual(config, {"url": "http://127.0.0.1:8768/mcp"})
                            if name == "grok":
                                self.assertNotIn("cli_command", result)
                    else:
                        entry = result["config_snippet"]["mcpServers"]["audio-use"]
                        if transport == "stdio":
                            self.assertEqual(entry, {"command": result["command"], "args": result["args"]})
                        else:
                            self.assertEqual(entry.get("serverUrl" if name == "antigravity" else "url"), "http://127.0.0.1:8768/mcp")
                            if name == "claude":
                                self.assertEqual(entry["type"], "http")
                    client.assert_not_called()
        self.assertEqual(self.invoke("mcp-config", "--client", "cursor", "--json")[0], 2)

    def test_mcp_config_detects_both_executables_and_falls_back(self):
        for paths, executable, args in (
            ({"audio-use-mcp": "/env/bin/audio-use-mcp", "audio-use": "/env/bin/audio-use"}, "/env/bin/audio-use-mcp", ["--transport", "stdio"]),
            ({"audio-use": "/env/bin/audio-use"}, "/env/bin/audio-use", ["mcp", "--transport", "stdio"]),
            ({}, "audio-use-mcp", ["--transport", "stdio"]),
        ):
            with self.subTest(paths=paths), patch("agent.cli.shutil.which", side_effect=paths.get):
                code, output, error = self.invoke("mcp-config", "--json")
                self.assertEqual((code, error), (0, ""))
                result = json.loads(output)
                self.assertEqual((result["client"], result["command"], result["args"]), ("generic", executable, args))
        for executable in ("/env/bin/audio-use", r"C:\Audio Use\audio-use.exe"):
            code, output, _ = self.invoke("mcp-config", "--command", executable, "--json")
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output)["args"], ["mcp", "--transport", "stdio"])
        self.assertEqual(self.invoke("mcp-config", "--command", " ", "--json")[0], 2)

    def test_desktop_commands_and_bound_session(self):
        cases = [
            (["desktop-system-input"], "desktop_system_input", {"mode": "status"}),
            *[(["desktop-system-input", "--mode", mode], "desktop_system_input", {"mode": mode})
              for mode in ("status", "voice_mic", "restore")],
            (["desktop-targets", "--preset", "phone"], "desktop_targets", {"preset": "phone"}),
            (["desktop-start", "--pid", "9", "--playback-device", "BlackHole 2ch", "--request-id", "r"],
             "desktop_start", {"pid": 9, "target": None, "preset": None,
                               "playback_device": "BlackHole 2ch", "request_id": "r"}),
            (["desktop-stop", "--endpoint", "native-1", "--request-id", "s"], "desktop_stop",
             {"endpoint_id": "native-1", "request_id": "s"}),
        ]
        for argv, method, options in cases:
            with self.subTest(command=argv[0]), patch("agent.cli.AgentClient") as client:
                command = AsyncMock(return_value={"status": "ok"})
                setattr(client.return_value, method, command)
                code, output, error = self.invoke(*argv, "--json")
                self.assertEqual((code, error, json.loads(output)), (0, "", {"status": "ok"}))
                command.assert_awaited_once_with(**options)
        with patch("agent.cli.AgentClient") as client:
            client.return_value.start = AsyncMock(return_value={"session_id": "s"})
            self.assertEqual(self.invoke("start", "--provider", "openai", "--endpoint", "native-1", "--json")[0], 0)
            self.assertEqual(client.return_value.start.await_args.kwargs["endpoint_id"], "native-1")
        for argv in ([], ["--pid", "9", "--preset", "phone"]):
            self.assertEqual(self.invoke("desktop-start", *argv, "--json")[0], 2)
        with patch("agent.cli.AgentClient") as client:
            self.assertEqual(self.invoke("desktop-system-input", "--mode", "bogus", "--json")[0], 2)
            client.assert_not_called()

    def test_windows_system_loopback_flag_is_explicit(self):
        with patch("agent.cli.AgentClient") as client:
            start = client.return_value.desktop_start = AsyncMock(return_value={"capture_mode": "system_loopback"})
            code, output, stderr = self.invoke(
                "desktop-start", "--pid", "9", "--allow-system-loopback", "--json",
            )
            self.assertEqual((code, stderr, json.loads(output)), (0, "", {"capture_mode": "system_loopback"}))
            self.assertIs(start.await_args.kwargs["allow_system_loopback"], True)
            self.invoke("desktop-start", "--pid", "9", "--json")
            self.assertNotIn("allow_system_loopback", start.await_args.kwargs)

    def test_commands_forward_options_and_print_one_json_line(self):
        cases = [
            (["devices"], "devices", {}),
            (["start", "--provider", "openai", "--model", "model", "--voice", "voice", "--prompt", "Hello",
              "--language", "en", "--no-wait-for-answer", "--ai-speak-first", "--gate-mode", "manual",
              "--request-id", "create"], "start", {
                "provider": "openai", "model": "model", "voice": "voice", "prompt": "Hello",
                "language": "en", "wait_for_answer": False, "ai_speak_first": True,
                "gate_mode": "manual", "request_id": "create",
            }),
            (["read", "--session", "s", "--after-seq", "9", "--limit", "2", "--byte-budget", "100"], "read", {
                "session_id": "s", "after_seq": 9, "limit": 2, "byte_budget": 100,
            }),
            (["nudge", "--session", "s", "--text", "text", "--timing", "next_turn", "--scope", "session",
              "--ttl-ms", "999", "--request-id", "r"], "nudge", {
                "session_id": "s", "text": "text", "timing": "next_turn", "scope": "session", "ttl_ms": 999,
                "request_id": "r",
            }),
            (["dtmf", "--session", "s", "--digits", "*1#", "--request-id", "r"], "dtmf", {
                "session_id": "s", "digits": "*1#", "request_id": "r",
            }),
            (["stop", "--session", "s", "--request-id", "r"], "stop", {"session_id": "s", "request_id": "r"}),
            (["call-control", "--endpoint", "e", "--action", "toggle", "--request-id", "r"], "call_control", {
                "endpoint_id": "e", "action": "toggle", "request_id": "r",
            }),
        ]
        for argv, method, kwargs in cases:
            with self.subTest(command=argv[0]), patch("agent.cli.AgentClient") as client:
                response = {"detail": "测试\nline"}
                operation = AsyncMock(return_value=response)
                setattr(client.return_value, method, operation)
                code, output, stderr = self.invoke("--port", "9876", *argv, "--host", "::1", "--token", "test", "--json")
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual(len(output.splitlines()), 1)
                self.assertEqual(json.loads(output), response)
                client.assert_called_once_with(port=9876, host="::1", token="test")
                operation.assert_awaited_once_with(**kwargs)

    def test_http_and_argument_errors_have_nonzero_json_results(self):
        failure = AgentError("http", "Unsupported nudge scope", status_code=422, supported_scopes=["next_turn"])
        with patch("agent.cli.AgentClient") as client:
            client.return_value.nudge = AsyncMock(side_effect=failure)
            code, output, stderr = self.invoke("--json", "nudge", "--session", "s", "--text", "test")
        self.assertEqual((code, stderr), (1, ""))
        self.assertEqual(json.loads(output), {"error": failure.payload})
        code, output, stderr = self.invoke("start", "--json")
        self.assertEqual((code, stderr), (2, ""))
        self.assertEqual(json.loads(output)["error"]["type"], "arguments")

    def test_watch_prints_ndjson(self):
        frames = [
            {"id": None, "event": "gap", "data": {"first_available_seq": 8}},
            {"id": 8, "event": "transcript", "data": {"seq": 8}},
        ]

        async def watch(**options):
            self.assertEqual(options, {"session_id": "s", "after_seq": 2})
            for frame in frames:
                yield frame

        with patch("agent.cli.AgentClient") as client:
            client.return_value.watch = watch
            code, stdout, stderr = self.invoke("watch", "s", "--after-seq", "2", "--format", "ndjson")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual([json.loads(line) for line in stdout.splitlines()], frames)

    def test_mcp_missing_sdk_has_install_hint(self):
        with patch.dict(sys.modules, {"mcp.server.mcpserver": None, "mcp.server.fastmcp": None}):
            code, stdout, stderr = self.invoke("mcp")
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn('pip install -e ".[mcp]"', stderr)

    def test_mcp_options_and_fixed_gateway(self):
        with patch("agent.mcp_server.run_mcp") as run:
            code, output, stderr = self.invoke(
                "mcp", "--transport", "streamable-http", "--mcp-host", "::1", "--mcp-port", "9010", "--token", "test",
            )
            self.assertEqual((code, output, stderr), (0, "", ""))
            run.assert_called_once_with(transport="streamable-http", mcp_host="::1", mcp_port=9010, token="test")
        code, output, _ = self.invoke("mcp", "--port", "9000", "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(output)["error"]["type"], "configuration")
