"""Command-line entry point for the local Audio Use Agent API."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import shlex
import shutil
import sys
from contextlib import aclosing
from typing import get_args

from .client import AgentClient, AgentError, connection_options, validate_loopback
from .codex_voice import codex_voice_status, start_codex_voice, stop_codex_voice
from .doctor import diagnose
from .dialer import prepare_dial
from .schemas import DesktopPreset, DialChannel, JsonObject


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise AgentError("arguments", message)


def _nonempty(value: str) -> str:
    if not value.strip():
        raise AgentError("arguments", "Expected a non-empty string")
    return value


def _positive_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("Expected a finite positive number")
    return number


def _positive_pid(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("Expected a positive process ID")
    return number


def _options_json(value: str) -> JsonObject:
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError):
        raise AgentError("arguments", "--options-json must contain a valid JSON object") from None
    if not isinstance(parsed, dict):
        raise AgentError("arguments", "--options-json must contain a JSON object")
    return parsed


def _parser() -> argparse.ArgumentParser:
    connection = argparse.ArgumentParser(add_help=False)
    connection.add_argument("--host", default=argparse.SUPPRESS)
    connection.add_argument("--port", type=int, default=argparse.SUPPRESS)
    connection.add_argument("--token", default=argparse.SUPPRESS)
    connection.add_argument("--json", action="store_true", default=argparse.SUPPRESS, dest="as_json")
    parser = _Parser(prog="audio-use", description="Control the local Audio Use gateway.", parents=[connection])
    commands = parser.add_subparsers(dest="command", required=True)

    doctor = commands.add_parser("doctor", parents=[connection], help="Check local gateway and audio setup.")
    doctor.add_argument("--no-token-file", action="store_true", default=argparse.SUPPRESS,
                        help="Check setup without opening the local gateway token file.")
    commands.add_parser("devices", parents=[connection], help="List connected audio endpoints.")
    commands.add_parser("providers", parents=[connection], help="Discover engines and their option schemas.")

    dial = commands.add_parser("dial", parents=[connection], help="Prepare a call; optionally open its native handler.")
    dial.add_argument("--channel", choices=get_args(DialChannel), required=True)
    dial.add_argument("--target", required=True)
    dial.add_argument("--launch", action="store_true", default=False)

    config = commands.add_parser("mcp-config", parents=[connection], help="Print ready-to-use MCP configuration.")
    config.add_argument("--client", choices=("codex", "claude", "grok", "antigravity", "generic"), default="generic")
    config.add_argument("--command", dest="mcp_command", type=_nonempty)
    config.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")

    install = commands.add_parser("install-agent", help="Install local MCP configuration and skill.")
    install.add_argument("--client", choices=("auto", "codex", "claude", "grok", "antigravity"), default="auto")
    install.add_argument("--scope", choices=("user", "project"), default="user")
    install.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    install.add_argument("--command", dest="mcp_command", type=_nonempty)
    install.add_argument("--dry-run", action="store_true")
    install.add_argument("--json", action="store_true", default=argparse.SUPPRESS, dest="as_json")

    gateway = commands.add_parser("gateway", help="Start the gateway from the Audio Use checkout.")
    gateway.add_argument("--host", type=_nonempty, default=argparse.SUPPRESS)
    gateway.add_argument("--port", type=int, default=argparse.SUPPRESS)
    gateway.add_argument("--agent-port", type=int)

    desktop_targets = commands.add_parser("desktop-targets", parents=[connection], help="List audio processes.")
    desktop_targets.add_argument("--preset", choices=get_args(DesktopPreset))

    system_input = commands.add_parser(
        "desktop-system-input", parents=[connection], help="Inspect, borrow, or restore the macOS default microphone.",
    )
    system_input.add_argument("--mode", choices=("status", "voice_mic", "restore"), default="status")

    codex_voice = commands.add_parser(
        "codex-voice", parents=[connection], help="Control same-thread Voice in macOS Codex Desktop.",
    )
    codex_voice.add_argument("action", choices=("status", "start", "stop"))
    codex_voice.add_argument("--local", action="store_true",
                             help="Run the native helper locally without gateway dispatch (debugging only).")
    codex_voice.add_argument("--thread-id")
    codex_voice.add_argument("--timeout-s", type=float, default=15.0)
    codex_voice.add_argument("--no-detach", action="store_false", dest="detach", default=True)
    codex_voice.add_argument("--no-borrow-mic", action="store_false", dest="borrow_voice_mic", default=True)
    codex_voice.add_argument("--no-restore-mic", action="store_false", dest="restore_mic", default=True)

    inspect = commands.add_parser("desktop-inspect", parents=[connection], help="Inspect local process audio without a gateway.")
    selector = inspect.add_mutually_exclusive_group(required=True)
    selector.add_argument("--target", type=_nonempty)
    selector.add_argument("--pid", type=_positive_pid)
    inspect.add_argument("--seconds", type=_positive_float, default=10.0)
    inspect.add_argument("--mute", action="store_true", default=argparse.SUPPRESS, help="Mute captured app output using macOS CATapMuted.")
    inspect.add_argument("--interval", type=_positive_float, default=0.25)
    inspect.add_argument("--no-capture", action="store_true")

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
    start.add_argument("--provider", type=_nonempty, required=True)
    start.add_argument("--options-json", type=_options_json, dest="options", default=argparse.SUPPRESS)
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


def _mcp_config(*, client: str, mcp_command: str | None, transport: str) -> JsonObject:
    executable = mcp_command or shutil.which("audio-use-mcp") or shutil.which("audio-use") or "audio-use-mcp"
    basename = executable.replace("\\", "/").rsplit("/", 1)[-1].lower()
    args = (["mcp"] if basename in ("audio-use", "audio-use.exe", "audio-use.cmd") else [])
    args += ["--transport", transport]
    url = "http://127.0.0.1:8768/mcp"
    notes = [
        "Start the gateway at 127.0.0.1:8767 first; MCP uses its local token file or AGENT_API_TOKEN.",
        "Use an absolute executable path if the MCP client does not inherit your shell PATH.",
        "This command only prints configuration; it does not edit client settings or start a server.",
    ]
    if transport == "streamable-http":
        notes.append("Run command with args separately and keep it running before connecting to " + url + ".")
        notes.append("For Claude Desktop use stdio; HTTP configuration targets clients with Streamable HTTP support.")
    if client in ("codex", "grok"):
        if transport == "stdio":
            command_toml = json.dumps(executable, ensure_ascii=False).replace("\x7f", r"\u007f")
            snippet = f'[mcp_servers.audio-use]\ncommand = {command_toml}\nargs = {json.dumps(args)}\n'
            cli_args = [client, "mcp", "add", "audio-use", "--", executable, *args]
        else:
            snippet = f'[mcp_servers.audio-use]\nurl = "{url}"\n'
            cli_args = ["codex", "mcp", "add", "audio-use", "--url", url] if client == "codex" else None
    else:
        entry = {"command": executable, "args": args} if transport == "stdio" else (
            {"serverUrl": url} if client == "antigravity" else {"url": url}
        )
        if client == "claude" and transport == "streamable-http":
            entry["type"] = "http"
        snippet = {"mcpServers": {"audio-use": entry}}
        cli_args = None
    result: JsonObject = {
        "client": client, "command": executable, "args": args, "transport": transport,
        "config_snippet": snippet, "notes": notes,
    }
    if cli_args:
        # cmd.exe needs Windows quoting; POSIX shell snippets use shlex.
        if os.name == "nt":
            from subprocess import list2cmdline

            result["cli_command"] = list2cmdline(cli_args)
        else:
            result["cli_command"] = shlex.join(cli_args)
    return result


async def _run(command: str, connection: dict, options: dict, *, compact: bool) -> None:
    if command == "desktop-inspect":
        from .desktop_inspect import desktop_inspect

        await desktop_inspect(**options, emit=lambda event: _print_json(event, compact=compact))
        return
    if command == "doctor":
        _print_json(await diagnose(**connection, **options), compact=compact)
        return
    if command in ("dial", "mcp-config"):
        result = prepare_dial(**options) if command == "dial" else _mcp_config(**options)
        _print_json(result, compact=compact)
        return
    if command == "codex-voice" and options.pop("local"):
        action = options.pop("action")
        if action == "status":
            result = codex_voice_status()
        else:
            host = connection.get("host", os.getenv("AGENT_API_HOST", "127.0.0.1"))
            port = validate_loopback(host, connection.get("port", os.getenv("AGENT_API_PORT", "8767")))
            shared = {"gateway_url": connection_options(host, port, None)["base_url"], "token": connection.get("token")}
            if action == "start":
                result = start_codex_voice(
                    thread_id=options["thread_id"], timeout_s=options["timeout_s"],
                    detach=options["detach"], borrow_voice_mic=options["borrow_voice_mic"], **shared,
                )
            else:
                result = stop_codex_voice(restore_mic=options["restore_mic"], **shared)
        _print_json(result, compact=compact)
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
        if command == "install-agent":
            from .installer import install_agent

            result = install_agent(config_factory=_mcp_config, **options)
            _print_json(result, compact=compact)
        elif command == "gateway":
            from .installer import run_gateway

            return run_gateway(host=connection.get("host"), port=connection.get("port"), **options)
        elif command == "mcp":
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
