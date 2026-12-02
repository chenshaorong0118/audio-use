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
            ("start", {"provider": "gemini", "prompt": "test", "request_id": "r"}, ("gemini",), {
                "model": None, "voice": None, "prompt": "test", "language": None, "wait_for_answer": None,
                "ai_speak_first": None, "gate_mode": None, "request_id": "r",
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
                setattr(client, method, operation)
                tool, description = registry.tools[f"audio_{method}"]
                self.assertEqual(await tool(**options), result)
                operation.assert_awaited_once_with(*args, **kwargs)
                if method in ("nudge", "dtmf", "stop", "call_control"):
                    for status in ("accepted", "forwarded", "flush_sent", "flush_completed", "outcome_unknown"):
                        self.assertIn(status, description)
        stop_description = registry.tools["audio_stop"][1]
        self.assertIn("hardware_hook", stop_description)
        self.assertIn("audio_call_control", stop_description)

    async def test_mcp_preserves_structured_errors(self):
        error = AgentError("timeout", "Gateway request timed out", request_id="r")
        client = SimpleNamespace(stop=AsyncMock(side_effect=error))
        registry = ToolRegistry()
        register_tools(registry, client)
        self.assertEqual(await registry.tools["audio_stop"][0]("s", "r"), {"error": error.payload})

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
        self.assertEqual(len(tools), 7)
        schema = getattr(tools["audio_read"], "input_schema", None) or tools["audio_read"].inputSchema
        self.assertEqual(schema["required"], ["session_id"])
        result = await server.call_tool("audio_read", {"session_id": "s", "after_seq": 2})
        self.assertIn("next_cursor", str(result))
        client.read.assert_awaited_once_with("s", after_seq=2, limit=50, byte_budget=32768)
