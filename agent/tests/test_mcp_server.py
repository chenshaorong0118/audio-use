import importlib.util
import io
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agent.client import AgentError
from agent.mcp_server import _load_mcp_server_class, main, register_tools, run_mcp


class ToolRegistry:
    def __init__(self):
        self.tools = {}

    def tool(self, *, description):
        def register(function):
            self.tools[function.__name__] = (function, description)
            return function

        return register


class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_and_target_tools_preserve_diagnostics_and_activity(self):
        diagnostics = {"downlink_rms": 100, "call_activity": "active", "provider_bridge": {
            "targets": [{"pid": 1}], "capture_rms": 123, "silence_warning": False, "waiting_for_audio": False,
        }}
        targets = [{"pid": 1, "is_running": True, "is_inputting": False, "is_outputting": True}]
        client = SimpleNamespace(read=AsyncMock(return_value={"diagnostics": diagnostics}),
                                 desktop_targets=AsyncMock(return_value={"targets": targets}))
        registry = ToolRegistry()
        register_tools(registry, client)
        self.assertEqual(await registry.tools["audio_read"][0]("session"), {"diagnostics": diagnostics})
        self.assertEqual(await registry.tools["audio_desktop_targets"][0](preset="phone"), {"targets": targets})

    async def test_codex_voice_dispatch_defaults_overrides_and_errors(self):
        client = SimpleNamespace(codex_voice=AsyncMock(return_value={"status": "ok"}))
        registry = ToolRegistry()
        register_tools(registry, client)
        tool, description = registry.tools["audio_codex_voice"]
        for text in ("same-thread", "detach=True", "immediately", "Ctrl+Shift+V", "new thread"):
            self.assertIn(text, description)
        defaults = {"thread_id": None, "timeout_s": 15.0, "detach": True,
                    "borrow_voice_mic": True, "restore_mic": True}
        with patch("agent.codex_voice.subprocess.Popen") as spawn, patch("agent.codex_voice.subprocess.run") as run:
            for action, overrides in (("status", {}), ("start", {}), ("stop", {}),
                                      ("start", {"thread_id": "thread", "timeout_s": 25.0,
                                                 "detach": False, "borrow_voice_mic": False}),
                                      ("stop", {"restore_mic": False})):
                self.assertEqual(await tool(action, **overrides), {"status": "ok"})
                client.codex_voice.assert_awaited_with(action, **{**defaults, **overrides})
            spawn.assert_not_called()
            run.assert_not_called()
        for action in ("status", "start", "stop", "invalid"):
            error = AgentError("arguments" if action == "invalid" else "codex_voice", "Safe failure")
            client.codex_voice.side_effect = error
            with self.subTest(action=action):
                self.assertEqual(await tool(action), {"error": error.payload})
        import inspect

        signature = inspect.signature(tool)
        self.assertEqual(list(signature.parameters), ["action", *defaults])
        for key, value in defaults.items():
            self.assertEqual(signature.parameters[key].default, value)

    async def test_system_input_default_and_modes(self):
        client = Mock(desktop_system_input=AsyncMock(return_value={"borrowed": True}))
        registry = ToolRegistry()
        register_tools(registry, client)
        tool, description = registry.tools["audio_desktop_system_input"]
        for args, mode in (({}, "status"), ({"mode": "voice_mic"}, "voice_mic"), ({"mode": "restore"}, "restore")):
            self.assertEqual(await tool(**args), {"borrowed": True})
            client.desktop_system_input.assert_awaited_with(mode=mode)
        for text in ("AudioUse Voice Mic", "ChatGPT/Codex Voice", "Doubao", "restore"):
            self.assertIn(text, description)
        dial_description = registry.tools["audio_dial_prepare"][1]
        for text in ("ONLY ONE", "system-level banner", "com.apple.mobilephone", "never both", "gate_state=='open'", "live audio"):
            self.assertIn(text, dial_description)

    async def test_all_tools_forward_to_client_with_no_sdk(self):
        registry = ToolRegistry()
        client = Mock()
        cases = [
            ("devices", {}, (), {}),
            ("providers", {}, (), {}),
            ("doctor", {}, (), {"host": "127.0.0.1", "port": 8767}),
            ("desktop_targets", {"preset": "wechat"}, (), {"preset": "wechat"}),
            ("desktop_system_input", {"mode": "voice_mic"}, (), {"mode": "voice_mic"}),
            ("desktop_start", {
                "pid": 55, "target": "WeChat", "preset": "wechat", "playback_device": "BlackHole 2ch",
                "request_id": "desktop-start",
            }, (), {
                "pid": 55, "target": "WeChat", "preset": "wechat", "playback_device": "BlackHole 2ch",
                "allow_system_loopback": False, "request_id": "desktop-start",
            }),
            ("desktop_stop", {"endpoint_id": "desktop-e", "request_id": "desktop-stop"}, ("desktop-e",), {
                "request_id": "desktop-stop",
            }),
            ("start", {
                "provider": "custom_voice", "prompt": "test", "request_id": "r", "endpoint_id": "desktop-e",
                "options": {"voice_id": "42"},
            }, ("custom_voice",), {
                "model": None, "voice": None, "prompt": "test", "language": None, "wait_for_answer": None,
                "ai_speak_first": None, "gate_mode": None, "request_id": "r", "endpoint_id": "desktop-e",
                "options": {"voice_id": "42"},
            }),
            ("read", {"session_id": "s", "after_seq": 10}, ("s",), {"after_seq": 10, "limit": 50, "byte_budget": 32768}),
            ("nudge", {"session_id": "s", "text": "test", "scope": "session"}, ("s", "test"), {
                "timing": "now", "scope": "session", "ttl_ms": 10000, "request_id": None,
            }),
            ("dtmf", {"session_id": "s", "digits": "9"}, ("s", "9"), {"request_id": None}),
            ("stop", {"session_id": "s", "request_id": "r"}, ("s",), {"request_id": "r"}),
            ("call_control", {"endpoint_id": "e", "action": "hangup"}, ("e", "hangup"), {"request_id": None}),
        ]
        with patch.dict(sys.modules, {"mcp.server.mcpserver": None, "mcp.server.fastmcp": None}):
            register_tools(registry, client)
        self.assertEqual(set(registry.tools), {f"audio_{method}" for method, *_ in cases} | {"audio_dial_prepare", "audio_codex_voice"})
        self.assertEqual(len(registry.tools), 15)
        for method, options, args, kwargs in cases:
            with self.subTest(method=method):
                result = {"method": method}
                operation = AsyncMock(return_value=result)
                tool, description = registry.tools[f"audio_{method}"]
                if method == "doctor":
                    with patch("agent.mcp_server.diagnose", operation):
                        self.assertEqual(await tool(**options), result)
                else:
                    setattr(client, method, operation)
                    self.assertEqual(await tool(**options), result)
                operation.assert_awaited_once_with(*args, **kwargs)
                if method in ("nudge", "dtmf", "stop", "call_control"):
                    for status in ("accepted", "forwarded", "flush_sent", "flush_completed", "outcome_unknown"):
                        self.assertIn(status, description)
        stop_description = registry.tools["audio_stop"][1]
        self.assertIn("hardware_hook", stop_description)
        self.assertIn("audio_call_control", stop_description)

    async def test_desktop_defaults_and_explicit_windows_loopback_opt_in(self):
        client = SimpleNamespace(
            desktop_targets=AsyncMock(return_value={}), desktop_start=AsyncMock(return_value={}),
            desktop_stop=AsyncMock(return_value={}), start=AsyncMock(return_value={}),
        )
        registry = ToolRegistry()
        register_tools(registry, client)
        await registry.tools["audio_desktop_targets"][0]()
        client.desktop_targets.assert_awaited_once_with(preset=None)
        tool, description = registry.tools["audio_desktop_start"]
        await tool()
        client.desktop_start.assert_awaited_once_with(
            pid=None, target=None, preset=None, playback_device=None, allow_system_loopback=False, request_id=None,
        )
        for text in ("allow_system_loopback", "defaults to False", "Windows-only", "opt-in"):
            self.assertIn(text, description)
        client.desktop_start.reset_mock()
        await tool(pid=55, playback_device=0, allow_system_loopback=True, request_id="consent")
        client.desktop_start.assert_awaited_once_with(
            pid=55, target=None, preset=None, playback_device=0, allow_system_loopback=True, request_id="consent",
        )
        await registry.tools["audio_desktop_stop"][0]("e")
        client.desktop_stop.assert_awaited_once_with("e", request_id=None)
        await registry.tools["audio_start"][0]("openai")
        client.start.assert_awaited_once_with(
            "openai", model=None, voice=None, prompt=None, language=None, wait_for_answer=None,
            ai_speak_first=None, gate_mode=None, request_id=None, endpoint_id=None, options=None,
        )

    async def test_dial_tool_previews_launches_and_returns_structured_errors(self):
        registry = ToolRegistry()
        register_tools(registry, Mock())
        tool, description = registry.tools["audio_dial_prepare"]
        for text in ("launch=False", "launch=True", "tel:", "facetime:", "https:", "human-in-the-loop", "anti-automation"):
            self.assertIn(text, description)
        for launch in (False, True):
            with patch("agent.mcp_server.prepare_dial", return_value={"launched": launch}) as dial:
                self.assertEqual(await tool("phone", "112", launch=launch), {"launched": launch})
                dial.assert_called_once_with("phone", "112", launch=launch)
        with patch("agent.mcp_server.prepare_dial", return_value={}) as dial:
            await tool("phone", "112")
            dial.assert_called_once_with("phone", "112", launch=False)
        result = await tool("meeting", "javascript:alert(1)")
        self.assertEqual(result["error"]["type"], "dial")

    async def test_doctor_uses_fixed_gateway_despite_environment_overrides(self):
        registry = ToolRegistry()
        register_tools(registry, Mock())
        with (
            patch.dict(os.environ, {"AGENT_API_HOST": "remote.invalid", "AGENT_API_PORT": "9999"}),
            patch("agent.mcp_server.diagnose", new_callable=AsyncMock, return_value={"version": "test"}) as diagnose,
        ):
            self.assertEqual(await registry.tools["audio_doctor"][0](), {"version": "test"})
        diagnose.assert_awaited_once_with(host="127.0.0.1", port=8767)

    async def test_mcp_preserves_structured_errors(self):
        error = AgentError("timeout", "Gateway request timed out", request_id="r")
        client = Mock()
        registry = ToolRegistry()
        register_tools(registry, client)
        cases = [
            ("devices", {}), ("providers", {}), ("doctor", {}), ("desktop_targets", {}), ("desktop_start", {"pid": 55}),
            ("desktop_system_input", {}),
            ("desktop_stop", {"endpoint_id": "e", "request_id": "r"}),
            ("start", {"provider": "openai", "endpoint_id": "e"}), ("read", {"session_id": "s"}),
            ("nudge", {"session_id": "s", "text": "test"}), ("dtmf", {"session_id": "s", "digits": "9"}),
            ("stop", {"session_id": "s", "request_id": "r"}),
            ("call_control", {"endpoint_id": "e", "action": "hangup"}),
        ]
        for method, options in cases:
            with self.subTest(method=method):
                operation = AsyncMock(side_effect=error)
                tool = registry.tools[f"audio_{method}"][0]
                if method == "doctor":
                    with patch("agent.mcp_server.diagnose", operation):
                        result = await tool(**options)
                else:
                    setattr(client, method, operation)
                    result = await tool(**options)
                self.assertEqual(result, {"error": error.payload})
                operation.assert_awaited_once()

    def test_runner_allows_only_loopback_and_fixes_gateway_address(self):
        with self.assertRaisesRegex(AgentError, "Host must"):
            run_mcp(mcp_host="0.0.0.0")
        registry = ToolRegistry()
        registry.run = Mock()
        registry.streamable_http_app = Mock()
        sdk = Mock(return_value=registry)
        def fake_sdk(name, *, host="127.0.0.1", port=8000):
            return sdk(name, host=host, port=port)

        with (
            patch.dict(
                sys.modules,
                {"mcp.server.mcpserver": SimpleNamespace(MCPServer=fake_sdk), "mcp.server.fastmcp": None},
            ),
            patch.dict(os.environ, {"AGENT_API_HOST": "localhost", "AGENT_API_PORT": "9999"}),
            patch("agent.mcp_server.AgentClient") as client,
        ):
            run_mcp(transport="streamable-http", mcp_host="::1", mcp_port=9010, token="test")
        sdk.assert_called_once_with("audio-use", host="::1", port=9010)
        client.assert_called_once_with(host="127.0.0.1", port=8767, token="test")
        registry.run.assert_called_once_with(transport="streamable-http")

    def test_runner_falls_back_to_fastmcp(self):
        registry = ToolRegistry()
        registry.run = Mock()
        registry.streamable_http_app = Mock()

        def fastmcp(name, *, host="127.0.0.1", port=8768):
            self.assertEqual((name, host, port), ("audio-use", "127.0.0.1", 8768))
            return registry

        with patch.dict(sys.modules, {
            "mcp.server.mcpserver": None, "mcp.server.fastmcp": SimpleNamespace(FastMCP=fastmcp),
        }), patch("agent.mcp_server.AgentClient"):
            self.assertIs(_load_mcp_server_class(), fastmcp)
            run_mcp()
        self.assertEqual(len(registry.tools), 15)
        registry.run.assert_called_once_with(transport="stdio")

    def test_annotations_with_compatible_sdk(self):
        class AnnotatedRegistry(ToolRegistry):
            def tool(self, *, description, annotations=None):
                def register(function):
                    self.tools[function.__name__] = (function, description, annotations)
                    return function
                return register

        registry = AnnotatedRegistry()
        with patch.dict(sys.modules, {"mcp.types": SimpleNamespace(ToolAnnotations=SimpleNamespace)}):
            register_tools(registry, Mock())
        self.assertEqual(len(registry.tools), 15)
        for name in ("audio_devices", "audio_doctor", "audio_providers", "audio_desktop_targets", "audio_read"):
            self.assertIs(registry.tools[name][2].readOnlyHint, True)
        annotations = registry.tools["audio_dial_prepare"][2]
        self.assertIs(annotations.readOnlyHint, False)
        self.assertIs(annotations.destructiveHint, False)

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK is unavailable")
    async def test_real_fastmcp_registration_and_forwarding(self):
        server = _load_mcp_server_class()("audio-use-test")
        client = SimpleNamespace(
            read=AsyncMock(return_value={"next_cursor": 5, "events": []}),
            providers=AsyncMock(return_value={"providers": []}), start=AsyncMock(return_value={"session_id": "s"}),
        )
        register_tools(server, client)
        tools = {tool.name: tool for tool in await server.list_tools()}
        self.assertEqual(set(tools), {
            "audio_devices", "audio_doctor", "audio_desktop_targets", "audio_desktop_start", "audio_desktop_stop",
            "audio_start", "audio_read", "audio_nudge", "audio_dtmf", "audio_stop", "audio_call_control",
            "audio_providers", "audio_dial_prepare", "audio_desktop_system_input", "audio_codex_voice",
        })
        annotations = {name: tool.annotations.model_dump(by_alias=True) for name, tool in tools.items()}
        for name in ("audio_doctor", "audio_devices", "audio_providers", "audio_desktop_targets", "audio_read"):
            with self.subTest(tool=name):
                self.assertIs(annotations[name]["readOnlyHint"], True)
                self.assertIs(annotations[name]["destructiveHint"], False)
                self.assertIs(annotations[name]["openWorldHint"], False)
        for name in (
            "audio_desktop_start", "audio_desktop_stop", "audio_start", "audio_nudge", "audio_dtmf", "audio_stop",
            "audio_dial_prepare", "audio_desktop_system_input", "audio_codex_voice",
        ):
            with self.subTest(tool=name):
                self.assertIs(annotations[name]["readOnlyHint"], False)
                self.assertIs(annotations[name]["destructiveHint"], False)
                self.assertIs(annotations[name]["openWorldHint"], False)
        self.assertIs(annotations["audio_call_control"]["readOnlyHint"], False)
        self.assertIs(annotations["audio_call_control"]["destructiveHint"], True)
        self.assertIs(annotations["audio_call_control"]["openWorldHint"], False)
        schema = getattr(tools["audio_read"], "input_schema", None) or tools["audio_read"].inputSchema
        self.assertEqual(schema["required"], ["session_id"])
        start_schema = getattr(tools["audio_start"], "input_schema", None) or tools["audio_start"].inputSchema
        self.assertEqual(start_schema["required"], ["provider"])
        self.assertIsNone(start_schema["properties"]["endpoint_id"]["default"])
        self.assertEqual(start_schema["properties"]["provider"]["type"], "string")
        self.assertNotIn("enum", start_schema["properties"]["provider"])
        self.assertIsNone(start_schema["properties"]["options"]["default"])
        dial_schema = (getattr(tools["audio_dial_prepare"], "input_schema", None)
                       or tools["audio_dial_prepare"].inputSchema)
        self.assertEqual(dial_schema["properties"]["channel"]["enum"],
                         ["phone", "facetime", "facetime_audio", "meeting", "wechat"])
        self.assertIs(dial_schema["properties"]["launch"]["default"], False)
        desktop_schema = (getattr(tools["audio_desktop_start"], "input_schema", None)
                          or tools["audio_desktop_start"].inputSchema)
        self.assertIs(desktop_schema["properties"]["allow_system_loopback"]["default"], False)
        input_schema = (getattr(tools["audio_desktop_system_input"], "input_schema", None)
                        or tools["audio_desktop_system_input"].inputSchema)
        self.assertEqual(input_schema["properties"]["mode"]["enum"], ["status", "voice_mic", "restore"])
        self.assertEqual(input_schema["properties"]["mode"]["default"], "status")
        voice_schema = (getattr(tools["audio_codex_voice"], "input_schema", None)
                        or tools["audio_codex_voice"].inputSchema)
        self.assertEqual(voice_schema["required"], ["action"])
        self.assertEqual(voice_schema["properties"]["action"]["enum"], ["status", "start", "stop"])
        self.assertEqual(voice_schema["properties"]["timeout_s"]["default"], 15.0)
        for option in ("detach", "borrow_voice_mic", "restore_mic"):
            self.assertIs(voice_schema["properties"][option]["default"], True)
        result = await server.call_tool("audio_read", {"session_id": "s", "after_seq": 2})
        self.assertIn("next_cursor", str(result))
        client.read.assert_awaited_once_with("s", after_seq=2, limit=50, byte_budget=32768)
        await server.call_tool("audio_providers", {})
        client.providers.assert_awaited_once_with()
        await server.call_tool("audio_start", {"provider": "custom_voice", "options": {"voice_id": "42"}})
        self.assertEqual(client.start.await_args.args, ("custom_voice",))
        self.assertEqual(client.start.await_args.kwargs["options"], {"voice_id": "42"})
        with patch("agent.dialer.subprocess.run") as run:
            result = await server.call_tool("audio_dial_prepare", {"channel": "wechat", "target": "Alice", "launch": True})
            self.assertIn("human_in_the_loop", str(result))
            run.assert_not_called()


class MCPMainTests(unittest.TestCase):
    def invoke(self, *argv):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = main(list(argv))
        return code, output.getvalue(), error.getvalue()

    def test_defaults_and_explicit_options(self):
        with patch("agent.mcp_server.run_mcp") as run:
            self.assertEqual(self.invoke(), (0, "", ""))
            run.assert_called_once_with(transport="stdio", mcp_host="127.0.0.1", mcp_port=8768, token=None)
        with patch("agent.mcp_server.run_mcp") as run:
            self.assertEqual(self.invoke("--transport", "streamable-http", "--mcp-host", "::1", "--mcp-port", "9010", "--token", "test"), (0, "", ""))
            run.assert_called_once_with(transport="streamable-http", mcp_host="::1", mcp_port=9010, token="test")

    def test_errors_stay_on_stderr_with_correct_exit_codes(self):
        for argv in (("--transport", "sse"), ("--mcp-port", "invalid"), ("--unknown",)):
            code, output, error = self.invoke(*argv)
            self.assertEqual((code, output), (2, ""))
            self.assertIn("audio-use-mcp:", error)
        for argv in (("--mcp-host", "0.0.0.0"), ("--mcp-port", "0")):
            code, output, error = self.invoke(*argv)
            self.assertEqual((code, output), (1, ""))
            self.assertIn("audio-use-mcp:", error)
        for failure in (AgentError("dependency", "MCP SDK unavailable"), OSError("address in use"), ValueError("bad SDK")):
            with patch("agent.mcp_server.run_mcp", side_effect=failure):
                code, output, error = self.invoke()
                self.assertEqual((code, output), (1, ""))
                self.assertIn("audio-use-mcp:", error)
        with patch("agent.mcp_server.run_mcp", side_effect=KeyboardInterrupt):
            self.assertEqual(self.invoke(), (130, "", ""))
        with patch.dict(sys.modules, {"mcp.server.mcpserver": None, "mcp.server.fastmcp": None}):
            code, output, error = self.invoke()
            self.assertEqual((code, output), (1, ""))
            self.assertIn('pip install -e ".[mcp]"', error)
