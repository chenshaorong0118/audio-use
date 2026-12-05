"""Async HTTP and SSE client for the local gateway."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Literal, cast
from urllib.parse import quote
from uuid import uuid4

import httpx

from .schemas import (
    DesktopEndpoint, DesktopPreset, DiagnosticsModels, EndpointsSummary, GateMode, GatewayCallAction, GatewayDiagnostics,
    JsonObject, ModelKeyStatus, NudgeScope, NudgeTiming, Provider, StreamEvent, Unknown,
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
        code: str | None = None,
    ) -> None:
        super().__init__(str(detail))
        self.payload: JsonObject = {"type": kind, "detail": detail}
        if status_code is not None:
            self.payload["status_code"] = status_code
        if request_id is not None:
            self.payload["request_id"] = request_id
        if supported_scopes is not None:
            self.payload["supported_scopes"] = supported_scopes
        if code is not None:
            self.payload["code"] = code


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
        code=body["code"] if isinstance(body.get("code"), str) else None,
    )


def connection_options(host: str, port: int, token: str | None) -> dict:
    authority = f"[{host}]:{port}" if host == "::1" else f"{host}:{port}"
    headers = {"Host": authority}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return {
        "base_url": f"http://{authority}", "headers": headers,
        "trust_env": False, "follow_redirects": False,
    }


def unknown_models() -> DiagnosticsModels:
    return {"openai": {"key_configured": "unknown"}, "gemini": {"key_configured": "unknown"}}


def _key_status(models: object, provider: Provider) -> ModelKeyStatus:
    model = models.get(provider) if isinstance(models, dict) else None
    value = model.get("key_configured") if isinstance(model, dict) else None
    return {"key_configured": value if isinstance(value, bool) else "unknown"}


async def diagnostic_get(
    options: dict, path: str, timeout: float, *, status_only: bool = False,
) -> tuple[int, JsonObject | None]:
    """Read a local diagnostic response without propagating server or transport details."""
    async def request() -> tuple[int, JsonObject | None]:
        async with httpx.AsyncClient(**options, timeout=timeout) as http:
            async with http.stream("GET", path) as response:
                status = response.status_code
                if status_only or not response.is_success:
                    return status, None
                try:
                    await response.aread()
                    body = response.json()
                except (ValueError, RecursionError):
                    body = None
                return status, body if isinstance(body, dict) else None

    try:
        return await asyncio.wait_for(request(), timeout)
    except (asyncio.TimeoutError, httpx.RequestError):
        raise AgentError("transport", "Gateway diagnostic request failed") from None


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
        self._options = connection_options(host, port, resolve_agent_token(token))
        self._timeout = timeout

    @property
    def base_url(self) -> str:
        """Resolved loopback origin for local native helpers."""
        return self._options["base_url"]

    @property
    def token(self) -> str:
        """Resolved credential; callers must keep it out of argv and diagnostics."""
        return self._options["headers"]["Authorization"].removeprefix("Bearer ")

    async def _request(
        self, method: str, path: str, *, params: dict[str, int | str] | None = None,
        body: JsonObject | None = None, request_id: str | None = None,
        include_request_id: bool = True, timeout: float | None = None,
    ) -> JsonObject:
        if body is not None and include_request_id:
            request_id = str(uuid4()) if request_id is None else request_id
            body = {**body, "request_id": request_id}
        try:
            async with httpx.AsyncClient(**self._options, timeout=self._timeout if timeout is None else timeout) as http:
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

    async def providers(self) -> JsonObject:
        return await self._request("GET", "/v1/providers")

    async def desktop_targets(self, *, preset: DesktopPreset | None = None) -> JsonObject:
        params = {"preset": preset} if preset is not None else None
        return await self._request("GET", "/v1/desktop/targets", params=params)

    async def desktop_system_input(
        self, mode: Literal["status", "voice_mic", "restore"] = "status",
    ) -> JsonObject:
        if mode == "status":
            return await self._request("GET", "/v1/desktop/system-input")
        if mode not in ("voice_mic", "restore"):
            raise AgentError("configuration", "mode must be status, voice_mic, or restore")
        return await self._request(
            "POST", "/v1/desktop/system-input", body={"mode": mode}, include_request_id=False,
        )

    async def codex_voice(
        self, action: Literal["status", "start", "stop"], *, thread_id: str | None = None,
        timeout_s: float = 15.0, detach: bool = True, borrow_voice_mic: bool = True,
        restore_mic: bool = True,
    ) -> JsonObject:
        body: JsonObject = {"action": action}
        if action == "start":
            body.update(thread_id=thread_id, timeout_s=timeout_s, detach=detach, borrow_voice_mic=borrow_voice_mic)
        elif action == "stop":
            body["restore_mic"] = restore_mic
        elif action != "status":
            raise AgentError("arguments", "action must be status, start, or stop")
        # Synchronous helpers can outlive the ordinary gateway request timeout:
        # start allows timeout_s + 15s for mic borrowing/confirmation/restoration.
        timeout = self._timeout
        if action == "start" and detach is False and type(timeout_s) in (int, float) and 0.5 <= timeout_s <= 60.0:
            timeout = max(timeout, timeout_s + 20.0)
        elif action == "stop":
            timeout = max(timeout, 15.0)
        return await self._request(
            "POST", "/v1/desktop/codex-voice", body=body, include_request_id=False, timeout=timeout,
        )

    async def desktop_start(
        self, *, pid: int | None = None, target: str | None = None, preset: DesktopPreset | None = None,
        playback_device: str | int | None = None, request_id: str | None = None,
        allow_system_loopback: bool = False,
    ) -> DesktopEndpoint:
        if type(allow_system_loopback) is not bool:
            raise AgentError("configuration", "allow_system_loopback must be a boolean")
        fields = {"pid": pid, "target": target, "preset": preset, "playback_device": playback_device}
        body = {key: value for key, value in fields.items() if value is not None}
        if allow_system_loopback:
            body["allow_system_loopback"] = True
        return cast(DesktopEndpoint, await self._request(
            "POST", "/v1/desktop/endpoints", body=body, request_id=request_id,
        ))

    async def desktop_stop(self, endpoint_id: str, *, request_id: str | None = None) -> JsonObject:
        path = _resource_path("desktop/endpoints", endpoint_id)
        return await self._request("POST", f"{path}/stop", body={}, request_id=request_id)

    async def _diagnostic_body(self, path: str) -> JsonObject:
        status, body = await diagnostic_get(self._options, path, self._timeout)
        if not 200 <= status < 300:
            raise AgentError("http", "Gateway diagnostic request rejected", status_code=status)
        if body is None:
            raise AgentError("response", "Invalid gateway diagnostic response", status_code=status)
        return body

    async def diagnostics(self) -> GatewayDiagnostics:
        body = await self._diagnostic_body("/v1/diagnostics")
        models = body.get("models")
        return {"models": {"openai": _key_status(models, "openai"), "gemini": _key_status(models, "gemini")}}

    async def endpoints_summary(self) -> EndpointsSummary:
        body = await self._diagnostic_body("/v1/endpoints")
        endpoints, active = body.get("endpoints"), body.get("active_endpoint_id")
        has_active: bool | Unknown = "unknown"
        if isinstance(active, str):
            has_active = bool(active)
        elif "active_endpoint_id" in body and active is None:
            has_active = False
        return {"count": len(endpoints) if isinstance(endpoints, list) else "unknown", "has_active_endpoint": has_active}

    async def start(
        self, provider: Provider, *, model: str | None = None, voice: str | None = None,
        prompt: str | None = None, language: str | None = None, wait_for_answer: bool | None = None,
        ai_speak_first: bool | None = None, gate_mode: GateMode | None = None,
        request_id: str | None = None, endpoint_id: str | None = None,
        options: JsonObject | None = None,
    ) -> JsonObject:
        if not isinstance(provider, str) or not provider.strip():
            raise AgentError("configuration", "Provider must be a non-empty string")
        if options is not None and not isinstance(options, dict):
            raise AgentError("configuration", "options must be a JSON object")
        if model is None and provider in _MODELS:
            variable, default = _MODELS[provider]
            model = os.getenv(variable, "").strip() or default
        fields = {
            "provider": provider, "model": model, "voice": voice, "system_prompt": prompt,
            "language": language, "wait_for_answer": wait_for_answer,
            "ai_speak_first": ai_speak_first, "gate_mode": gate_mode,
            "endpoint_id": endpoint_id, "options": options,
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
