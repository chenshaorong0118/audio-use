import io
import json
import sys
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

    def test_desktop_commands_and_bound_session(self):
        cases = [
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
