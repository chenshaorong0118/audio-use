"""Command-line entry point for the local Audio Use Agent API."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from contextlib import aclosing
from typing import get_args

from .client import AgentClient, AgentError
from .doctor import diagnose
from .schemas import DesktopPreset, JsonObject


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise AgentError("arguments", message)


def _parser() -> argparse.ArgumentParser:
    connection = argparse.ArgumentParser(add_help=False)
    connection.add_argument("--host", default=argparse.SUPPRESS)
    connection.add_argument("--port", type=int, default=argparse.SUPPRESS)
    connection.add_argument("--token", default=argparse.SUPPRESS)
    connection.add_argument("--json", action="store_true", default=argparse.SUPPRESS, dest="as_json")
    parser = _Parser(prog="audio-use", description="Control the local Audio Use gateway.", parents=[connection])
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("doctor", parents=[connection], help="Check local gateway and audio setup.")
    commands.add_parser("devices", parents=[connection], help="List connected audio endpoints.")

    desktop_targets = commands.add_parser("desktop-targets", parents=[connection], help="List audio processes.")
    desktop_targets.add_argument("--preset", choices=get_args(DesktopPreset))

    desktop_start = commands.add_parser("desktop-start", parents=[connection], help="Capture a desktop process.")
    target = desktop_start.add_mutually_exclusive_group(required=True)
    target.add_argument("--pid", type=int)
    target.add_argument("--target")
    target.add_argument("--preset", choices=get_args(DesktopPreset))
    desktop_start.add_argument("--playback-device", help="Name of the output device (for example, BlackHole 2ch).")
    desktop_start.add_argument(
        "--allow-system-loopback", action="store_true", default=argparse.SUPPRESS,
        help="Authorize Windows to capture all audio on the default output if process capture cannot start.",
    )
    desktop_start.add_argument("--request-id")

    desktop_stop = commands.add_parser("desktop-stop", parents=[connection], help="Release desktop audio streams.")
    desktop_stop.add_argument("--endpoint", required=True, dest="endpoint_id")
    desktop_stop.add_argument("--request-id")

    start = commands.add_parser("start", parents=[connection], help="Request a new AI session.")
    start.add_argument("--provider", choices=("openai", "gemini"), required=True)
    start.add_argument("--model")
    start.add_argument("--voice")
    start.add_argument("--prompt")
    start.add_argument("--language")
    start.add_argument("--wait-for-answer", action=argparse.BooleanOptionalAction, default=None)
    start.add_argument("--ai-speak-first", action="store_true", default=None)
    start.add_argument("--gate-mode", choices=("auto_smart", "manual", "auto_mic"))
    start.add_argument("--endpoint", dest="endpoint_id", default=argparse.SUPPRESS)
    start.add_argument("--request-id")

    read = commands.add_parser("read", parents=[connection], help="Read a page of transcript events.")
    read.add_argument("--session", required=True, dest="session_id")
    read.add_argument("--after-seq", type=int, default=0)
    read.add_argument("--limit", type=int, default=50)
    read.add_argument("--byte-budget", type=int, default=32_768)

    nudge = commands.add_parser("nudge", parents=[connection], help="Send an instruction to the AI.")
    nudge.add_argument("--session", required=True, dest="session_id")
    nudge.add_argument("--text", required=True)
    nudge.add_argument("--timing", choices=("now", "next_turn"), default="now")
    nudge.add_argument("--scope", choices=("next_turn", "session"))
    nudge.add_argument("--ttl-ms", type=int, default=10_000)
    nudge.add_argument("--request-id")

    dtmf = commands.add_parser("dtmf", parents=[connection], help="Send keypad tones.")
    dtmf.add_argument("--session", required=True, dest="session_id")
    dtmf.add_argument("--digits", required=True)
    dtmf.add_argument("--request-id")

    stop = commands.add_parser("stop", parents=[connection], help="End the AI session.")
    stop.add_argument("--session", required=True, dest="session_id")
    stop.add_argument("--request-id")

    watch = commands.add_parser("watch", parents=[connection], help="Stream transcript events as NDJSON.")
    watch.add_argument("session_id")
    watch.add_argument("--after-seq", type=int, default=0)
    watch.add_argument("--format", choices=("ndjson",), default="ndjson")

    control = commands.add_parser("call-control", parents=[connection], help="Send a hardware hook action.")
    control.add_argument("--endpoint", required=True, dest="endpoint_id")
    control.add_argument("--action", choices=("answer", "hangup", "mute", "toggle"), required=True)
    control.add_argument("--request-id")

    mcp = commands.add_parser("mcp", parents=[connection], help="Run the optional MCP server.")
    mcp.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    mcp.add_argument("--mcp-host", default="127.0.0.1")
    mcp.add_argument("--mcp-port", type=int, default=8768)
    return parser


def _print_json(result: JsonObject, *, compact: bool, file=None) -> None:
    if compact:
        print(json.dumps(result, separators=(",", ":")), file=file, flush=True)
    else:
        print(json.dumps(result, indent=2), file=file)


async def _run(command: str, connection: dict, options: dict, *, compact: bool) -> None:
    if command == "doctor":
        _print_json(await diagnose(**connection), compact=compact)
        return
    client = AgentClient(**connection)
    if command == "watch":
        options.pop("format")
        async with aclosing(client.watch(**options)) as events:
            async for event in events:
                _print_json(event, compact=True)
        return
    method = getattr(client, command.replace("-", "_"))
    _print_json(await method(**options), compact=compact)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    compact = "--json" in argv
    try:
        options = vars(_parser().parse_args(argv))
        command = options.pop("command")
        compact = options.pop("as_json", False) or command == "watch"
        connection = {key: options.pop(key) for key in ("host", "port", "token") if key in options}
        if command == "mcp":
            from .mcp_server import run_mcp

            if connection.get("host", "127.0.0.1") != "127.0.0.1" or connection.get("port", 8767) != 8767:
                raise AgentError("configuration", "MCP uses the gateway at 127.0.0.1:8767")
            run_mcp(**options, token=connection.get("token"))
        else:
            asyncio.run(_run(command, connection, options, compact=compact))
    except AgentError as exc:
        if "doctor" in argv and exc.payload["type"] == "arguments":
            exc = AgentError("arguments", "Invalid doctor arguments. See audio-use doctor --help.")
        if compact:
            _print_json({"error": exc.payload}, compact=True)
        else:
            print(f"audio-use: {exc}", file=sys.stderr)
        return 2 if exc.payload["type"] == "arguments" else 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
