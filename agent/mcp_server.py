"""Optional MCP tools that delegate to the local Audio Use Agent API."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import sys
from typing import Any, Literal

from .client import AgentClient, AgentError, validate_loopback
from .codex_voice import codex_voice_status, start_codex_voice, stop_codex_voice
from .doctor import diagnose
from .dialer import prepare_dial
from .schemas import CallAction, DesktopPreset, DialChannel, GateMode, JsonObject, NudgeScope, NudgeTiming, Provider

_INSTALL = 'pip install -e ".[mcp]"'
_RECEIPTS = (
    " Gateway receipt statuses are accepted, forwarded, flush_sent, flush_completed, "
    "and outcome_unknown. They describe gateway handling only."
)


def register_tools(server: Any, client: AgentClient) -> None:
    try:
        tool_params = inspect.signature(server.tool).parameters
    except (TypeError, ValueError):
        tool_params = {}
    annotations_cls = None
    if "annotations" in tool_params:
        try:
            from mcp.types import ToolAnnotations

            annotations_cls = ToolAnnotations
        except ImportError:
            pass

    def annotations(*, read_only: bool = False, destructive: bool = False) -> dict[str, Any]:
        if annotations_cls is None:
            return {}
        return {"annotations": annotations_cls(
            readOnlyHint=read_only, destructiveHint=destructive, openWorldHint=False,
        )}

    async def forward(method, *args, **kwargs) -> JsonObject:
        try:
            return await method(*args, **kwargs)
        except AgentError as exc:
            return {"error": exc.payload}

    @server.tool(description="Quickly list connected audio endpoints and their capability flags.",
                 **annotations(read_only=True))
    async def audio_devices() -> JsonObject:
        return await forward(client.devices)

    @server.tool(description=(
        "List runnable realtime engines plus reserved TTS pipeline and Web Voice Bridge slots, "
        "including availability, capabilities, and option schemas."
    ), **annotations(read_only=True))
    async def audio_providers() -> JsonObject:
        return await forward(client.providers)

    @server.tool(description=(
        "Prepare a call: launch=False previews safe URI/steps; launch=True opens the OS URL handler "
        "for tel:/facetime:/facetime-audio:/https:. On macOS pick ONLY ONE dial path: launch=True "
        "and confirm the system-level banner outside Phone.app (com.apple.mobilephone)'s accessibility tree, "
        "OR launch=False and click Call in the native app UI; never both. "
        "Do not re-dial once audio_read shows gate_state=='open' or live audio. "
        "WeChat always stays human-in-the-loop due to "
        "anti-automation risk controls; its UI is never automated."
    ), **annotations(read_only=False, destructive=False))
    async def audio_dial_prepare(channel: DialChannel, target: str, launch: bool = False) -> JsonObject:
        try:
            return prepare_dial(channel, target, launch=launch)
        except AgentError as exc:
            return {"error": exc.payload}

    @server.tool(description="Check local gateway, provider configuration, and desktop audio setup.",
                 **annotations(read_only=True))
    async def audio_doctor() -> JsonObject:
        return await forward(diagnose, host="127.0.0.1", port=8767)

    @server.tool(description="List desktop audio processes, optionally filtered by a preset.",
                 **annotations(read_only=True))
    async def audio_desktop_targets(preset: DesktopPreset | None = None) -> JsonObject:
        return await forward(client.desktop_targets, preset=preset)

    @server.tool(description=(
        "Inspect the macOS system default input (status), borrow it as AudioUse Voice Mic (voice_mic) "
        "for desktop voice apps without a mic picker such as ChatGPT/Codex Voice or Doubao, "
        "or restore the physical microphone (restore). Desktop Voice Bridge stop also restores a borrowed input."
    ), **annotations())
    async def audio_desktop_system_input(
        mode: Literal["status", "voice_mic", "restore"] = "status",
    ) -> JsonObject:
        return await forward(client.desktop_system_input, mode=mode)

    @server.tool(description=(
        "Control same-thread Voice in macOS Codex Desktop: status, start, or stop. "
        "Start defaults to detach=True: finish the current text reply immediately so the composer becomes idle. "
        "The helper waits for Start voice chat before borrowing AudioUse Voice Mic and clicking. "
        "Pass the current thread UUID to retain its context. Stop checks active Voice before sending the "
        "hangup shortcut and restores the microphone by default. Never use Ctrl+Shift+V to start: it creates a new thread."
    ), **annotations())
    async def audio_codex_voice(
        action: Literal["status", "start", "stop"], thread_id: str | None = None,
        timeout_s: float = 15.0, detach: bool = True, borrow_voice_mic: bool = True,
        restore_mic: bool = True,
    ) -> JsonObject:
        try:
            if action == "status":
                return await asyncio.to_thread(codex_voice_status)
            if action == "start":
                return await asyncio.to_thread(
                    start_codex_voice, thread_id=thread_id, timeout_s=timeout_s, detach=detach,
                    borrow_voice_mic=borrow_voice_mic, gateway_url=client.base_url, token=client.token,
                )
            if action == "stop":
                return await asyncio.to_thread(
                    stop_codex_voice, restore_mic=restore_mic, gateway_url=client.base_url, token=client.token,
                )
            raise AgentError("arguments", "action must be status, start, or stop")
        except AgentError as exc:
            return {"error": exc.payload}

    @server.tool(description=(
        "Start desktop process capture and optionally route AI playback to an output device. "
        "allow_system_loopback defaults to False; it is a Windows-only opt-in to system-wide audio capture."
    ), **annotations())
    async def audio_desktop_start(
        pid: int | None = None, target: str | None = None, preset: DesktopPreset | None = None,
        playback_device: str | int | None = None, allow_system_loopback: bool = False,
        request_id: str | None = None,
    ) -> JsonObject:
        return await forward(
            client.desktop_start, pid=pid, target=target, preset=preset, playback_device=playback_device,
            allow_system_loopback=allow_system_loopback, request_id=request_id,
        )

    @server.tool(description="Stop a desktop endpoint and release its audio streams.", **annotations())
    async def audio_desktop_stop(endpoint_id: str, request_id: str | None = None) -> JsonObject:
        return await forward(client.desktop_stop, endpoint_id, request_id=request_id)

    @server.tool(description=(
        "Request an AI session and return promptly after reservation, while the session is starting. "
        "Use audio_read to check session state; discover provider IDs and engine-specific options with audio_providers."
    ), **annotations())
    async def audio_start(
        provider: Provider, model: str | None = None, voice: str | None = None,
        prompt: str | None = None, language: str | None = None, wait_for_answer: bool | None = None,
        ai_speak_first: bool | None = None, gate_mode: GateMode | None = None,
        request_id: str | None = None, endpoint_id: str | None = None,
        options: JsonObject | None = None,
    ) -> JsonObject:
        return await forward(
            client.start, provider, model=model, voice=voice, prompt=prompt, language=language,
            wait_for_answer=wait_for_answer, ai_speak_first=ai_speak_first, gate_mode=gate_mode,
            request_id=request_id, endpoint_id=endpoint_id, options=options,
        )

    @server.tool(description=(
        "Quickly read session state and one page of retained transcripts. "
        "Use next_cursor to page through the transcript."
    ), **annotations(read_only=True))
    async def audio_read(
        session_id: str, after_seq: int = 0, limit: int = 50, byte_budget: int = 32_768,
    ) -> JsonObject:
        return await forward(client.read, session_id, after_seq=after_seq, limit=limit, byte_budget=byte_budget)

    @server.tool(description="Send an AI instruction and return promptly with a gateway receipt." + _RECEIPTS,
                 **annotations())
    async def audio_nudge(
        session_id: str, text: str, timing: NudgeTiming = "now", scope: NudgeScope | None = None,
        ttl_ms: int = 10_000, request_id: str | None = None,
    ) -> JsonObject:
        return await forward(
            client.nudge, session_id, text, timing=timing, scope=scope, ttl_ms=ttl_ms, request_id=request_id,
        )

    @server.tool(description="Send keypad tones and return promptly with a gateway receipt." + _RECEIPTS,
                 **annotations())
    async def audio_dtmf(session_id: str, digits: str, request_id: str | None = None) -> JsonObject:
        return await forward(client.dtmf, session_id, digits, request_id=request_id)

    @server.tool(description=(
        "End only the AI session and return promptly with a gateway receipt. "
        "To hang up the phone, call audio_call_control with action hangup on an endpoint that supports hardware_hook."
        + _RECEIPTS
    ), **annotations())
    async def audio_stop(session_id: str, request_id: str | None = None) -> JsonObject:
        return await forward(client.stop, session_id, request_id=request_id)

    @server.tool(description=(
        "Send an optional call-control action to an endpoint with hardware_hook and return promptly "
        "with the gateway's delivery status. Handset action remains unverified." + _RECEIPTS
    ), **annotations(destructive=True))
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
    if transport not in ("stdio", "streamable-http"):
        raise AgentError("arguments", "Transport must be stdio or streamable-http")
    mcp_port = validate_loopback(mcp_host, mcp_port)
    server_cls = _load_mcp_server_class()
    try:
        init_params = inspect.signature(server_cls).parameters
    except (TypeError, ValueError):
        init_params = {}
    run_kwargs: dict[str, Any] = {"transport": transport}
    if "host" in init_params and "port" in init_params:
        server = server_cls("audio-use", host=mcp_host, port=mcp_port)
    else:
        server = server_cls("audio-use")
        if transport == "streamable-http":
            run_kwargs.update({"host": mcp_host, "port": mcp_port})
    if transport == "streamable-http" and not (
        hasattr(server, "streamable_http_app") or "host" in run_kwargs
    ):
        raise AgentError("dependency", "Streamable HTTP requires a newer MCP SDK. Run: pip install -U mcp")
    register_tools(server, AgentClient(host="127.0.0.1", port=8767, token=token))
    server.run(**run_kwargs)


def main(argv: list[str] | None = None) -> int:
    """Run the standalone MCP executable, keeping diagnostics off protocol stdout."""
    class Parser(argparse.ArgumentParser):
        def error(self, message: str) -> None:
            raise AgentError("arguments", message)

    parser = Parser(prog="audio-use-mcp", description="Run the local Audio Use MCP server.")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--mcp-host", default="127.0.0.1")
    parser.add_argument("--mcp-port", type=int, default=8768)
    parser.add_argument("--token")
    try:
        run_mcp(**vars(parser.parse_args(argv)))
    except AgentError as exc:
        print(f"audio-use-mcp: {exc}", file=sys.stderr)
        return 2 if exc.payload["type"] == "arguments" else 1
    except (OSError, RuntimeError, ValueError):
        print("audio-use-mcp: Could not start MCP server; check dependencies and listener configuration", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
