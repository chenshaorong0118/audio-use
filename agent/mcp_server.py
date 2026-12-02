"""Optional MCP tools that delegate to the local Audio Use Agent API."""

from __future__ import annotations

import inspect
from typing import Any, Literal

from .client import AgentClient, AgentError, validate_loopback
from .schemas import CallAction, GateMode, JsonObject, NudgeScope, NudgeTiming, Provider

_INSTALL = 'pip install -e ".[mcp]"'
_RECEIPTS = (
    " Gateway receipt statuses are accepted, forwarded, flush_sent, flush_completed, "
    "and outcome_unknown. They describe gateway handling only."
)


def register_tools(server: Any, client: AgentClient) -> None:
    async def forward(method, *args, **kwargs) -> JsonObject:
        try:
            return await method(*args, **kwargs)
        except AgentError as exc:
            return {"error": exc.payload}

    @server.tool(description="Quickly list connected audio endpoints and their capability flags.")
    async def audio_devices() -> JsonObject:
        return await forward(client.devices)

    @server.tool(description=(
        "Request an AI session and return promptly after reservation, while the session is starting. "
        "Use audio_read to check session state."
    ))
    async def audio_start(
        provider: Provider, model: str | None = None, voice: str | None = None,
        prompt: str | None = None, language: str | None = None, wait_for_answer: bool | None = None,
        ai_speak_first: bool | None = None, gate_mode: GateMode | None = None,
        request_id: str | None = None,
    ) -> JsonObject:
        return await forward(
            client.start, provider, model=model, voice=voice, prompt=prompt, language=language,
            wait_for_answer=wait_for_answer, ai_speak_first=ai_speak_first, gate_mode=gate_mode,
            request_id=request_id,
        )

    @server.tool(description=(
        "Quickly read session state and one page of retained transcripts. "
        "Use next_cursor to page through the transcript."
    ))
    async def audio_read(
        session_id: str, after_seq: int = 0, limit: int = 50, byte_budget: int = 32_768,
    ) -> JsonObject:
        return await forward(client.read, session_id, after_seq=after_seq, limit=limit, byte_budget=byte_budget)

    @server.tool(description="Send an AI instruction and return promptly with a gateway receipt." + _RECEIPTS)
    async def audio_nudge(
        session_id: str, text: str, timing: NudgeTiming = "now", scope: NudgeScope | None = None,
        ttl_ms: int = 10_000, request_id: str | None = None,
    ) -> JsonObject:
        return await forward(
            client.nudge, session_id, text, timing=timing, scope=scope, ttl_ms=ttl_ms, request_id=request_id,
        )

    @server.tool(description="Send keypad tones and return promptly with a gateway receipt." + _RECEIPTS)
    async def audio_dtmf(session_id: str, digits: str, request_id: str | None = None) -> JsonObject:
        return await forward(client.dtmf, session_id, digits, request_id=request_id)

    @server.tool(description=(
        "End only the AI session and return promptly with a gateway receipt. "
        "To hang up the phone, call audio_call_control with action hangup on an endpoint that supports hardware_hook."
        + _RECEIPTS
    ))
    async def audio_stop(session_id: str, request_id: str | None = None) -> JsonObject:
        return await forward(client.stop, session_id, request_id=request_id)

    @server.tool(description=(
        "Send an optional call-control action to an endpoint with hardware_hook and return promptly "
        "with the gateway's delivery status. Handset action remains unverified." + _RECEIPTS
    ))
    async def audio_call_control(
        endpoint_id: str, action: CallAction, request_id: str | None = None,
    ) -> JsonObject:
        return await forward(client.call_control, endpoint_id, action, request_id=request_id)


def _load_mcp_server_class() -> type[Any]:
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP

            return FastMCP
        except ImportError:
            raise AgentError("dependency", f"MCP SDK unavailable. Install it with: {_INSTALL}") from None


def run_mcp(
    *, transport: Literal["stdio", "streamable-http"] = "stdio",
    mcp_host: str = "127.0.0.1", mcp_port: int = 8768, token: str | None = None,
) -> None:
    mcp_port = validate_loopback(mcp_host, mcp_port)
    server_cls = _load_mcp_server_class()
    try:
        init_params = inspect.signature(server_cls).parameters
    except (TypeError, ValueError):
        init_params = {}
    if "host" in init_params and "port" in init_params:
        server = server_cls("audio-use", host=mcp_host, port=mcp_port)
        run_kwargs: dict[str, Any] = {"transport": transport}
    else:
        server = server_cls("audio-use")
        run_kwargs = {"transport": transport}
        if transport == "streamable-http":
            run_kwargs.update({"host": mcp_host, "port": mcp_port})
    if transport == "streamable-http" and not (
        hasattr(server, "streamable_http_app") or "host" in run_kwargs
    ):
        raise AgentError("dependency", "Streamable HTTP requires a newer MCP SDK. Run: pip install -U mcp")
    register_tools(server, AgentClient(host="127.0.0.1", port=8767, token=token))
    server.run(**run_kwargs)
