import importlib.util
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agent.client import AgentError
from agent.mcp_server import _load_mcp_server_class, register_tools, run_mcp


class ToolRegistry:
    def __init__(self):
        self.tools = {}

    def tool(self, *, description):
        def register(function):
            self.tools[function.__name__] = (function, description)
            return function

        return register


class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_tools_forward_to_client_with_no_sdk(self):
        registry = ToolRegistry()
        client = Mock()
        cases = [
            ("devices", {}, (), {}),
            ("doctor", {}, (), {"host": "127.0.0.1", "port": 8767}),
            ("desktop_targets", {"preset": "wechat"}, (), {"preset": "wechat"}),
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
                "provider": "gemini", "prompt": "test", "request_id": "r", "endpoint_id": "desktop-e",
            }, ("gemini",), {
                "model": None, "voice": None, "prompt": "test", "language": None, "wait_for_answer": None,
                "ai_speak_first": None, "gate_mode": None, "request_id": "r", "endpoint_id": "desktop-e",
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
        self.assertEqual(set(registry.tools), {f"audio_{method}" for method, *_ in cases})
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
            ai_speak_first=None, gate_mode=None, request_id=None, endpoint_id=None,
        )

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
            ("devices", {}), ("doctor", {}), ("desktop_targets", {}), ("desktop_start", {"pid": 55}),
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

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK is unavailable")
    async def test_real_fastmcp_registration_and_forwarding(self):
        server_cls = _load_mcp_server_class()
        server = server_cls("audio-use-test")
        client = SimpleNamespace(read=AsyncMock(return_value={"next_cursor": 5, "events": []}))
        register_tools(server, client)
        tools = {tool.name: tool for tool in await server.list_tools()}
        self.assertEqual(set(tools), {
            "audio_devices", "audio_doctor", "audio_desktop_targets", "audio_desktop_start", "audio_desktop_stop",
            "audio_start", "audio_read", "audio_nudge", "audio_dtmf", "audio_stop", "audio_call_control",
        })
        annotations = {name: tool.annotations.model_dump(by_alias=True) for name, tool in tools.items()}
        for name in ("audio_doctor", "audio_devices", "audio_desktop_targets", "audio_read"):
            with self.subTest(tool=name):
                self.assertIs(annotations[name]["readOnlyHint"], True)
                self.assertIs(annotations[name]["destructiveHint"], False)
                self.assertIs(annotations[name]["openWorldHint"], False)
        for name in (
            "audio_desktop_start", "audio_desktop_stop", "audio_start", "audio_nudge", "audio_dtmf", "audio_stop",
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
        desktop_schema = (getattr(tools["audio_desktop_start"], "input_schema", None)
                          or tools["audio_desktop_start"].inputSchema)
        self.assertIs(desktop_schema["properties"]["allow_system_loopback"]["default"], False)
        result = await server.call_tool("audio_read", {"session_id": "s", "after_seq": 2})
        self.assertIn("next_cursor", str(result))
        client.read.assert_awaited_once_with("s", after_seq=2, limit=50, byte_budget=32768)
