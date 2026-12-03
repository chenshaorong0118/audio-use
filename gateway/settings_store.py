"""Loopback console voice configuration and credential-safe handshake results."""

import csv
import io
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlsplit

from dotenv import dotenv_values, load_dotenv
from dotenv.parser import parse_stream
from websockets.exceptions import InvalidStatus

from providers.base import LiveCallbacks, SessionConfig
from providers.gemini_live import GeminiLiveProvider, resolve_gemini_live_url
from providers.openai_realtime import OpenAIRealtimeProvider, resolve_openai_realtime_url
from providers.realtime_url import ProbeError, has_control_characters
from providers.registry import registry


@dataclass(frozen=True)
class VoiceSettings:
    key: str
    url: str
    base: str
    model: str
    voice: str
    resolve: Callable[[str | None], str]
    adapter: type[OpenAIRealtimeProvider] | type[GeminiLiveProvider]


ENGINES = {
    "openai": VoiceSettings("OPENAI_API_KEY", "OPENAI_REALTIME_URL", "OPENAI_BASE_URL",
                            "OPENAI_REALTIME_MODEL", "OPENAI_VOICE",
                            resolve_openai_realtime_url, OpenAIRealtimeProvider),
    "gemini": VoiceSettings("GEMINI_API_KEY", "GEMINI_LIVE_URL", "GEMINI_BASE_URL",
                            "GEMINI_LIVE_MODEL", "GEMINI_VOICE",
                            resolve_gemini_live_url, GeminiLiveProvider),
}


def load_gateway_env(path: Path) -> None:
    # Managed values are literal, including a possible dollar sign in a key.
    values = dotenv_values(path, interpolate=False, encoding="utf-8-sig")
    for engine in ENGINES.values():
        for name in (engine.key, engine.url, engine.base, engine.model, engine.voice):
            if values.get(name) is not None:
                os.environ.setdefault(name, values[name])
    load_dotenv(path, encoding="utf-8-sig")


def key_status() -> dict[str, bool]:
    return {provider: bool(os.getenv(engine.key, "").strip()) for provider, engine in ENGINES.items()}


def public_settings() -> dict:
    secrets = tuple(filter(None, (os.getenv(name, "").strip() for name in (
        "OPENAI_API_KEY", "GEMINI_API_KEY", "GATEWAY_TOKEN", "AGENT_API_TOKEN",
    ))))

    def public(value: str) -> str:
        return "" if any(secret in unquote(value) for secret in secrets) else value

    result = {}
    configured = key_status()
    for provider, engine in ENGINES.items():
        spec = registry.get_provider(provider)
        base_url = ""
        if os.getenv(engine.url) or os.getenv(engine.base):
            try:
                parts = urlsplit(engine.resolve(None))
                base_url = public(parts._replace(query="").geturl())
            except ValueError:
                pass
        result[provider] = {
            "configured": configured[provider], "base_url": base_url,
            "model": public(spec.default_model), "voice": public(spec.default_voice),
        }
    return {**result, "any_voice_ready": any(configured.values())}


def validate_input(body, *, probe: bool) -> dict:
    fields = {"provider", "api_key", "base_url", "model"}
    if not probe:
        fields.update(("voice", "clear_key"))
    if not isinstance(body, dict) or set(body) - fields:
        raise ValueError("Unexpected voice settings fields")
    if not isinstance(body.get("provider"), str) or body["provider"] not in ENGINES:
        raise ValueError("Choose OpenAI or Gemini")
    for name in fields - {"provider", "clear_key"}:
        if name in body:
            value = body[name]
            if not isinstance(value, str) or len(value) > 4096:
                raise ValueError("Voice settings must be strings of at most 4096 characters")
            if (name != "base_url" or not probe) and has_control_characters(value):
                raise ValueError("Voice settings must be strings without control characters")
    if "clear_key" in body and type(body["clear_key"]) is not bool:
        raise ValueError("clear_key must be a boolean")
    if not probe and "api_key" in body and (body.get("clear_key") or not body["api_key"].strip()):
        raise ValueError("Supply a nonempty API key or use clear_key")
    for name in ("model", "voice"):
        if name in body and not body[name].strip():
            raise ValueError("Model and voice must be nonempty")
    if len(body.get("model", "").strip()) > 256:
        raise ValueError("Model must be at most 256 characters")
    return body


_ENV_KEY = re.compile(r"(?:export[ \t]+)?(?:'[^']+'|[^=\s#]+)[ \t]*")
_QUOTED_VALUE = re.compile(r"""(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")""", re.DOTALL)


def _trailing_comment(line: str) -> str:
    remainder = line[_ENV_KEY.match(line).end():]
    if not remainder.startswith("="):
        return " " + remainder if remainder.startswith("#") else ""
    raw = remainder[1:]
    value = raw.lstrip(" \t")
    quoted = _QUOTED_VALUE.match(value)
    if quoted:
        tail = value[quoted.end():].strip()
        return " " + tail if tail.startswith("#") else ""
    comment = re.search(r"[ \t]+#[^\r\n]*$", raw)
    return comment.group() if comment else ""


def _updated_env(original: str, updates: dict[str, str]) -> str:
    newline = "\r\n" if "\r\n" in original else "\n"

    def assignment(key, value):
        safe = value.replace("\\", "\\\\").replace("'", "\\'")
        return f"{key}='{safe}'"

    result = []
    seen = set()
    for binding in parse_stream(io.StringIO(original)):
        raw = binding.original.string
        if binding.key in updates:
            match = re.fullmatch(r"(\s*)(.*?)(\r\n|\n|\r)?", raw, re.DOTALL)
            leading, line, ending = match.groups()
            raw = leading + assignment(binding.key, updates[binding.key]) + _trailing_comment(line) + (ending or "")
            seen.add(binding.key)
        result.append(raw)
    content = "".join(result)
    for key in updates:
        if key in seen:
            continue
        if content and not content.endswith(("\n", "\r")):
            content += newline
        content += assignment(key, updates[key]) + newline
    return content


def _restrict_file(path: Path, fd: int) -> None:
    if os.name != "nt":
        os.fchmod(fd, 0o600)
        return
    identity = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, check=True, timeout=5,
    )
    sid = next(csv.reader([identity.stdout.decode("ascii", errors="replace").strip()]))[-1]
    if not re.fullmatch(r"S-1-(?:\d+-)+\d+", sid):
        raise OSError("Could not resolve the current Windows user")
    subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"],
        capture_output=True, check=True, timeout=5,
    )


def _write_env(path: Path, updates: dict[str, str]) -> None:
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        original = b""
    encoding = "utf-8-sig" if original.startswith(b"\xef\xbb\xbf") else "utf-8"
    content = _updated_env(original.decode(encoding), updates).encode(encoding)
    fd, temporary = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            _restrict_file(temporary, stream.fileno())
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def save_settings(path: Path, body: dict) -> dict:
    provider = body["provider"]
    engine = ENGINES[provider]
    updates = {}
    if "base_url" in body:
        url = body["base_url"]
        updates[engine.url] = engine.resolve(url) if url else ""
        if not url:
            updates[engine.base] = ""
    if body.get("clear_key"):
        updates[engine.key] = ""
    elif "api_key" in body:
        updates[engine.key] = body["api_key"].strip()
    for field, name in (("model", engine.model), ("voice", engine.voice)):
        if field in body:
            updates[name] = body[field].strip()
    if updates:
        _write_env(path, updates)
        os.environ.update(updates)
        spec = registry.get_provider(provider)
        registry.register_provider(replace(
            spec, default_model=updates.get(engine.model, spec.default_model),
            default_voice=updates.get(engine.voice, spec.default_voice),
        ), replace=True)
    status = public_settings()
    return {**status[provider], "any_voice_ready": status["any_voice_ready"]}


PROBE_MESSAGES = {
    "ready": "Realtime handshake succeeded.",
    "missing_key": "Enter an API key or save one first.",
    "invalid_url": "The realtime server URL is invalid.",
    "auth_failed": "The realtime server rejected authentication.",
    "unreachable": "The realtime server could not be reached.",
    "timeout": "The realtime handshake timed out.",
    "protocol_error": "The server did not complete the realtime handshake. Check the endpoint and model.",
}


async def test_connection(body: dict) -> dict:
    provider = body["provider"]
    engine = ENGINES[provider]
    spec = registry.get_provider(provider)
    key = body.get("api_key", os.getenv(engine.key, "")).strip()
    try:
        endpoint = engine.resolve(body.get("base_url"))
    except ValueError:
        code = "invalid_url"
    else:
        code = "missing_key"
        if key:
            cfg = SessionConfig(provider, body.get("model", spec.default_model).strip(), spec.default_voice, "")

            async def unused(*args):
                pass

            adapter = engine.adapter(key, cfg, LiveCallbacks(unused, unused, unused, unused, unused, unused))
            try:
                await adapter.probe_connection(endpoint=endpoint)
            except ProbeError as exc:
                code = "auth_failed" if exc.code == "auth_failed" else "protocol_error"
            except InvalidStatus as exc:
                code = "auth_failed" if exc.response.status_code in (401, 403) else "protocol_error"
            except TimeoutError:
                code = "timeout"
            except OSError:
                code = "unreachable"
            except Exception:
                code = "protocol_error"
            else:
                code = "ready"
    return {"ok": code == "ready", "provider": provider, "code": code, "message": PROBE_MESSAGES[code]}
