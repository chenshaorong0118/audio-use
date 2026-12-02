"""Async HTTP and SSE client for the local gateway."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import httpx

from .schemas import (
    GateMode, GatewayCallAction, JsonObject, NudgeScope, NudgeTiming, Provider, StreamEvent,
)

_MODELS = {
    "openai": ("OPENAI_REALTIME_MODEL", "gpt-realtime-2.1"),
    "gemini": ("GEMINI_LIVE_MODEL", "gemini-3.8-live"),
}
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


class AgentError(RuntimeError):
    """A configuration, HTTP, transport, or response error safe to display."""

    def __init__(
        self, kind: str, detail: object, *, status_code: int | None = None,
        request_id: str | None = None, supported_scopes: list[str] | None = None,
    ) -> None:
        super().__init__(str(detail))
        self.payload: JsonObject = {"type": kind, "detail": detail}
        if status_code is not None:
            self.payload["status_code"] = status_code
        if request_id is not None:
            self.payload["request_id"] = request_id
        if supported_scopes is not None:
            self.payload["supported_scopes"] = supported_scopes


def resolve_agent_token(explicit: str | None = None) -> str:
    configured = (explicit or "").strip() or os.getenv("AGENT_API_TOKEN", "").strip()
    if configured:
        if any(not 33 <= ord(char) <= 126 for char in configured):
            raise AgentError("configuration", "Agent token must be printable ASCII without whitespace")
        return configured

    local_app_data = os.getenv("LOCALAPPDATA") if os.name == "nt" else None
    directory = Path(local_app_data) / "audio-use" if local_app_data else Path.home() / ".audio-use"
    try:
        directory = directory.resolve()
        if directory.is_relative_to(Path(__file__).resolve().parents[1]):
            raise AgentError("configuration", "Agent token storage must be outside the repository")
        target = directory / "agent_token"
        if target.is_symlink() or not target.is_file():
            raise AgentError(
                "configuration",
                "Agent token state file must exist and be a regular file. Start the gateway or set AGENT_API_TOKEN.",
            )
        token = target.read_bytes().strip()
    except OSError:
        raise AgentError("configuration", "Could not read the agent token state file") from None
    if not token or any(not 33 <= byte <= 126 for byte in token):
        raise AgentError("configuration", "Invalid agent token state file")
    return token.decode("ascii")


def validate_loopback(host: str, port: int | str) -> int:
    if host not in _LOOPBACK_HOSTS:
        raise AgentError("configuration", "Host must be 127.0.0.1, localhost, or ::1")
    try:
        if isinstance(port, bool) or not isinstance(port, (int, str)):
            raise ValueError
        number = int(port)
    except ValueError:
        raise AgentError("configuration", "Port must be an integer from 1 to 65535") from None
    if not 1 <= number <= 65535:
        raise AgentError("configuration", "Port must be an integer from 1 to 65535")
    return number


def _resource_path(resource: str, identifier: str) -> str:
    if not identifier or identifier in (".", "..") or any(char in identifier for char in "/\\"):
        raise AgentError("configuration", "Invalid resource ID")
    return f"/v1/{resource}/{quote(identifier, safe='')}"


def _check_status(response: httpx.Response, request_id: str | None = None) -> None:
    if response.is_success:
        return
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        body = {}
    raise AgentError(
        "http", body.get("detail", f"Gateway returned HTTP {response.status_code}"),
        status_code=response.status_code, request_id=request_id,
        supported_scopes=body.get("supported_scopes"),
    )


async def _sse_events(response: httpx.Response) -> AsyncIterator[StreamEvent]:
    event, event_id, data = "message", None, []
    async for line in response.aiter_lines():
        if not line:
            if data:
                try:
                    payload = json.loads("\n".join(data))
                except ValueError:
                    raise AgentError("response", "Invalid JSON in gateway event stream") from None
                if not isinstance(payload, dict):
                    raise AgentError("response", "Expected an object in gateway event stream")
                yield {"id": event_id, "event": event, "data": payload}
            event, event_id, data = "message", None, []
        elif not line.startswith(":"):
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "data":
                data.append(value)
            elif field == "event":
                event = value or "message"
            elif field == "id" and value.isascii() and value.isdecimal() and len(value) <= 20:
                event_id = int(value)


class AgentClient:
    def __init__(
        self, *, host: str | None = None, port: int | None = None,
        token: str | None = None, timeout: float = 10.0,
    ) -> None:
        host = os.getenv("AGENT_API_HOST", "127.0.0.1") if host is None else host
        port = validate_loopback(host, os.getenv("AGENT_API_PORT", "8767") if port is None else port)
        authority = f"[{host}]:{port}" if host == "::1" else f"{host}:{port}"
        self._options = {
            "base_url": f"http://{authority}",
            "headers": {"Authorization": f"Bearer {resolve_agent_token(token)}", "Host": authority},
            "trust_env": False,
            "follow_redirects": False,
        }
        self._timeout = timeout

    async def _request(
        self, method: str, path: str, *, params: dict[str, int] | None = None,
        body: JsonObject | None = None, request_id: str | None = None,
    ) -> JsonObject:
        if body is not None:
            request_id = str(uuid4()) if request_id is None else request_id
            body = {**body, "request_id": request_id}
        try:
            async with httpx.AsyncClient(**self._options, timeout=self._timeout) as http:
                response = await http.request(method, path, params=params, json=body)
        except httpx.TimeoutException:
            raise AgentError("timeout", "Gateway request timed out", request_id=request_id) from None
        except httpx.RequestError:
            raise AgentError("transport", "Gateway request failed", request_id=request_id) from None
        _check_status(response, request_id)
        try:
            result = response.json()
        except ValueError:
            result = None
        if not isinstance(result, dict):
            raise AgentError("response", "Expected a JSON object from the gateway", request_id=request_id)
        if request_id is not None:
            result.setdefault("request_id", request_id)
        return result

    async def devices(self) -> JsonObject:
        return await self._request("GET", "/v1/endpoints")

    async def start(
        self, provider: Provider, *, model: str | None = None, voice: str | None = None,
        prompt: str | None = None, language: str | None = None, wait_for_answer: bool | None = None,
        ai_speak_first: bool | None = None, gate_mode: GateMode | None = None,
        request_id: str | None = None,
    ) -> JsonObject:
        if provider not in _MODELS:
            raise AgentError("configuration", "Provider must be openai or gemini")
        if model is None:
            variable, default = _MODELS[provider]
            model = os.getenv(variable, "").strip() or default
        fields = {
            "provider": provider, "model": model, "voice": voice, "system_prompt": prompt,
            "language": language, "wait_for_answer": wait_for_answer,
            "ai_speak_first": ai_speak_first, "gate_mode": gate_mode,
        }
        return await self._request(
            "POST", "/v1/sessions",
            body={key: value for key, value in fields.items() if value is not None}, request_id=request_id,
        )

    async def read(
        self, session_id: str, *, after_seq: int = 0, limit: int = 50, byte_budget: int = 32_768,
    ) -> JsonObject:
        return await self._request("GET", _resource_path("sessions", session_id), params={
            "after_seq": after_seq, "limit": limit, "byte_budget": byte_budget,
        })

    async def nudge(
        self, session_id: str, text: str, *, timing: NudgeTiming = "now",
        scope: NudgeScope | None = None, ttl_ms: int = 10_000, request_id: str | None = None,
    ) -> JsonObject:
        body = {"text": text, "timing": timing, "ttl_ms": ttl_ms}
        if scope is not None:
            body["scope"] = scope
        return await self._request(
            "POST", f"{_resource_path('sessions', session_id)}/nudges", body=body, request_id=request_id,
        )

    async def dtmf(self, session_id: str, digits: str, *, request_id: str | None = None) -> JsonObject:
        return await self._request(
            "POST", f"{_resource_path('sessions', session_id)}/dtmf",
            body={"digits": digits}, request_id=request_id,
        )

    async def stop(self, session_id: str, *, request_id: str | None = None) -> JsonObject:
        return await self._request(
            "POST", f"{_resource_path('sessions', session_id)}/stop", body={}, request_id=request_id,
        )

    async def call_control(
        self, endpoint_id: str, action: GatewayCallAction, *, request_id: str | None = None,
    ) -> JsonObject:
        return await self._request(
            "POST", f"{_resource_path('endpoints', endpoint_id)}/call-control",
            body={"action": "pulse" if action == "toggle" else action}, request_id=request_id,
        )

    async def watch(self, session_id: str, *, after_seq: int = 0) -> AsyncIterator[StreamEvent]:
        path = f"{_resource_path('sessions', session_id)}/events"
        timeout = httpx.Timeout(self._timeout, read=max(self._timeout, 30.0))
        cursor, reconnect, last_gap = after_seq, False, None
        delay = 0.25
        async with httpx.AsyncClient(**self._options, timeout=timeout) as http:
            while True:
                headers = {"Accept": "text/event-stream"}
                if reconnect:
                    headers["Last-Event-ID"] = str(cursor)
                try:
                    async with http.stream("GET", path, params={"after_seq": after_seq}, headers=headers) as response:
                        if not response.is_success:
                            await response.aread()
                            _check_status(response)
                        content_type = response.headers.get("Content-Type", "").split(";", 1)[0]
                        if content_type.strip().lower() != "text/event-stream":
                            raise AgentError("response", "Expected a gateway event stream")
                        async for frame in _sse_events(response):
                            if frame["event"] == "gap":
                                first_available = frame["data"].get("first_available_seq")
                                if first_available == last_gap:
                                    continue
                                last_gap = first_available
                            elif frame["id"] is not None:
                                if frame["id"] <= cursor:
                                    continue
                                cursor = frame["id"]
                                delay = 0.25
                            yield frame
                except httpx.TransportError:
                    pass
                reconnect = True
                await asyncio.sleep(delay)
                delay = min(delay * 2, 5.0)
