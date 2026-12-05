"""macOS Codex Desktop same-thread Voice control through the native AX helper."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from .client import AgentError, resolve_agent_token, validate_loopback
from .schemas import JsonObject

_HELPER = Path(__file__).resolve().parents[1] / "drivers/macos-codex-voice/bin/codex-voice-helper"
_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_INSTRUCTION = (
    "Finish your current text reply immediately so the composer returns to idle; the background helper "
    "will focus the thread, borrow AudioUse Voice Mic, and click Start voice chat as soon as the button appears."
)


def _helper_path(helper_path: str | os.PathLike[str] | None) -> str:
    if sys.platform != "darwin":
        raise AgentError("platform", "Codex Desktop Voice control requires macOS")
    try:
        path = (Path(helper_path) if helper_path is not None else _HELPER).resolve()
    except (OSError, RuntimeError):
        raise AgentError("configuration", "Could not resolve Codex Voice helper path") from None
    if not path.is_file() or not os.access(path, os.X_OK):
        raise AgentError("configuration", "Codex Voice helper is missing or not executable; run ./drivers/macos-codex-voice/build.sh")
    return str(path)


def _gateway_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "http" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or any(char.isspace() for char in value)
        ):
            raise ValueError
        port = validate_loopback(parsed.hostname, parsed.port if parsed.port is not None else 80)
    except (ValueError, TypeError, AttributeError):
        raise AgentError("configuration", "Gateway URL must be an HTTP loopback origin") from None
    host = f"[{parsed.hostname}]" if parsed.hostname == "::1" else parsed.hostname
    return f"http://{host}:{port}"


def _environment(token: str | None, *, needs_token: bool) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("AUDIO_USE_AGENT_TOKEN", None)
    if needs_token:
        env["AUDIO_USE_AGENT_TOKEN"] = resolve_agent_token(token)
    return env


def _run(args: list[str], *, timeout: float, env: dict[str, str] | None = None) -> JsonObject:
    try:
        result = subprocess.run(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, env=env, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired:
        raise AgentError("timeout", "Codex Voice helper timed out") from None
    except (OSError, ValueError):
        raise AgentError("transport", "Could not launch Codex Voice helper") from None
    # Never surface helper diagnostics, argv, or environment in an error.
    if result.returncode:
        raise AgentError("codex_voice", "Codex Voice helper failed; check Accessibility permission and Codex Desktop state")
    try:
        body = json.loads(result.stdout)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise AgentError("response", "Expected a JSON object from Codex Voice helper")
    return cast(JsonObject, body)


def codex_voice_status(*, helper_path: str | os.PathLike[str] | None = None) -> JsonObject:
    return _run([_helper_path(helper_path), "status"], timeout=5.0)


def start_codex_voice(
    *, thread_id: str | None = None, timeout_s: float = 15.0, detach: bool = True,
    borrow_voice_mic: bool = True, gateway_url: str = "http://127.0.0.1:8767",
    token: str | None = None, helper_path: str | os.PathLike[str] | None = None,
) -> JsonObject:
    helper = _helper_path(helper_path)
    if thread_id is not None and (not isinstance(thread_id, str) or not _UUID.fullmatch(thread_id)):
        raise AgentError("configuration", "thread_id must be a UUID in 8-4-4-4-12 form")
    if (
        isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
        or not 0.5 <= timeout_s <= 60.0 or not math.isfinite(timeout_s)
    ):
        raise AgentError("configuration", "timeout_s must be a finite number from 0.5 to 60.0")
    if type(detach) is not bool or type(borrow_voice_mic) is not bool:
        raise AgentError("configuration", "detach and borrow_voice_mic must be booleans")
    gateway_url = _gateway_url(gateway_url)
    args = [helper, "start", "--timeout-ms", str(int(timeout_s * 1000)), "--gateway-url", gateway_url]
    if thread_id is not None:
        args += ["--thread-id", thread_id]
    if borrow_voice_mic:
        args.append("--borrow-voice-mic")
    env = _environment(token, needs_token=borrow_voice_mic)
    if not detach:
        # Include borrowing, confirmation, and restoration if click creation fails.
        return _run(args, timeout=timeout_s + 15.0, env=env)
    try:
        process = subprocess.Popen(
            args, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError):
        raise AgentError("transport", "Could not launch Codex Voice helper") from None
    # Reap without waiting on the text turn or leaking a zombie in long-lived MCP servers.
    threading.Thread(target=process.wait, daemon=True, name="codex-voice-reaper").start()
    return {
        "status": "scheduled", "pid": process.pid, "thread_id": thread_id, "timeout_s": timeout_s,
        "borrow_voice_mic": borrow_voice_mic, "instruction": _INSTRUCTION,
    }


def stop_codex_voice(
    *, restore_mic: bool = True, gateway_url: str = "http://127.0.0.1:8767",
    token: str | None = None, helper_path: str | os.PathLike[str] | None = None,
) -> JsonObject:
    helper = _helper_path(helper_path)
    if type(restore_mic) is not bool:
        raise AgentError("configuration", "restore_mic must be a boolean")
    args = [helper, "stop", "--gateway-url", _gateway_url(gateway_url)]
    if restore_mic:
        args.append("--restore-mic")
    return _run(args, timeout=10.0, env=_environment(token, needs_token=restore_mic))
