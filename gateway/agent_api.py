"""Loopback HTTP control and transcript streaming for the shared CallHub."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import subprocess
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from agent import codex_voice
from agent.client import AgentError

from command_queue import IdempotencyConflictError
from desktop_control import (
    desktop_operation, enrich_desktop_targets, process_capture_error,
    probe_macos_call_processes,
    start_desktop_endpoint, system_input_manager, validate_desktop_start,
)
from endpoints import AudioEndpoint
from endpoints.native_desktop import (
    create_windows_endpoint,
    list_platform_targets as list_targets, windows_capture_platform,
)
from endpoints.windows_capture import ProcessCaptureUnavailable
from events import CommandKind, CommandReceipt, SessionEvent
from protocol import validate_command
from providers import SessionConfig, registry
from providers.base import NudgeScopeError
from settings_store import key_status
from session_registry import SessionConflictError, SessionSnapshot

if TYPE_CHECKING:
    from server import CallHub

_SSE_QUEUE_SIZE = 64
_SSE_KEEPALIVE = 15.0
_SSE_SEND_TIMEOUT = 5.0
_COMMAND_WAIT = 1.0
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
_logger = logging.getLogger("audiouse.agent")


def _restrict_windows_file(path: Path) -> None:
    identity = subprocess.check_output(
        ["whoami.exe", "/user", "/fo", "csv", "/nh"], text=True,
        stderr=subprocess.DEVNULL,
    )
    sid = next(csv.reader(identity.splitlines()))[1]
    subprocess.run(
        ["icacls.exe", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def resolve_agent_token() -> str:
    configured = os.getenv("AGENT_API_TOKEN", "").strip()
    if configured:
        return configured
    local_app_data = os.getenv("LOCALAPPDATA") if os.name == "nt" else None
    directory = Path(local_app_data) / "audio-use" if local_app_data else Path.home() / ".audio-use"
    directory = directory.resolve()
    if directory.is_relative_to(Path(__file__).resolve().parents[1]):
        raise RuntimeError("Agent token storage must be outside the repository")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / "agent_token"
    if not target.exists():
        fd, name = tempfile.mkstemp(prefix=".agent_token-", dir=directory)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                if os.name == "nt":
                    _restrict_windows_file(temporary)
                stream.write(secrets.token_urlsafe(32) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            try:
                # Publish the complete file atomically. Concurrent starts reuse the winner.
                if os.name == "nt":
                    temporary.rename(target)
                else:
                    os.link(temporary, target)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
    if target.is_symlink() or not target.is_file():
        raise RuntimeError("Agent token must be a regular user state file")
    if os.name != "nt" and target.stat().st_mode & 0o077:
        target.chmod(0o600)
    token = target.read_bytes().strip()
    if not token or any(byte <= 32 or byte >= 127 for byte in token):
        raise RuntimeError("Invalid agent token state file")
    return token.decode("ascii")


class _AgentSecurity:
    def __init__(self, app, *, token: bytes, port: int) -> None:
        self.app = app
        self.token = token
        self.hosts = {f"{host}:{port}" for host in ("127.0.0.1", "localhost", "[::1]")}

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Request(scope).headers
        hosts = headers.getlist("host")
        origins = headers.getlist("origin")
        if len(hosts) != 1 or hosts[0] not in self.hosts:
            response = JSONResponse({"detail": "Invalid Host"}, status_code=400)
        elif origins and origins != [f"http://{hosts[0]}"]:
            response = JSONResponse({"detail": "Invalid Origin"}, status_code=403)
        elif scope["path"].startswith("/v1/") and not self._authorized(headers.getlist("authorization")):
            response = JSONResponse(
                {"detail": "Unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"},
            )
        else:
            await self.app(scope, receive, send)
            return
        await response(scope, receive, send)

    def _authorized(self, values: list[str]) -> bool:
        if len(values) != 1:
            return False
        scheme, _, credential = values[0].partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(credential.encode("latin-1"), self.token)


class _Subscriber:
    def __init__(self, after_seq: int) -> None:
        self.queue: asyncio.Queue[SessionEvent | None] = asyncio.Queue(_SSE_QUEUE_SIZE)
        self.after_seq = after_seq
        self.closed = False

    def notify(self, event: SessionEvent) -> None:
        if self.closed or event.seq <= self.after_seq:
            return
        if self.queue.full():
            self.close()
        else:
            self.queue.put_nowait(event)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)


class _EventStream(StreamingResponse):
    def __init__(self, content: AsyncGenerator[str, None]) -> None:
        super().__init__(content, media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    async def stream_response(self, send) -> None:
        async def send_with_deadline(message) -> None:
            await asyncio.wait_for(send(message), _SSE_SEND_TIMEOUT)

        async with aclosing(self.body_iterator):
            try:
                await super().stream_response(send_with_deadline)
            except TimeoutError:
                # Ending the ASGI response closes a transport that cannot drain.
                return


def _event_frame(event: SessionEvent) -> str:
    data = json.dumps(asdict(event), ensure_ascii=False, separators=(",", ":"))
    return f"id: {event.seq}\nevent: {event.type}\ndata: {data}\n\n"


def _request_id(body: dict[str, Any], fields: set[str]) -> str:
    value = body.get("request_id")
    if not isinstance(value, str) or not value.strip() or body.keys() - (fields | {"request_id"}):
        raise HTTPException(422, "Expected request_id and supported fields")
    return value


def _validated_command(kind: str, body: dict[str, Any]) -> None:
    command = {**body, "cmd": kind}
    try:
        validate_command(command)
    except ValueError:
        raise HTTPException(422, "Invalid command parameters") from None
    body.update({key: value for key, value in command.items() if key != "cmd"})


def create_agent_app(hub: CallHub, *, token: str, host: str = "127.0.0.1", port: int = 8767) -> FastAPI:
    if host not in _LOOPBACK_HOSTS or not 1 <= port <= 65535:
        raise ValueError("Agent API requires a loopback host and a valid TCP port")
    if not token or any(not 33 <= ord(char) <= 126 for char in token):
        raise ValueError("Agent API requires an ASCII bearer token without whitespace")

    subscribers: set[_Subscriber] = set()
    streams_closed = False
    start_tasks: set[asyncio.Task[None]] = set()
    starts: dict[str, tuple[bytes, asyncio.Future[SessionSnapshot | int]]] = {}
    hooks: dict[tuple[str, str], tuple[str, asyncio.Task[dict[str, str]]]] = {}
    desktop_requests: dict[str, tuple[tuple, asyncio.Task[dict[str, Any]]]] = {}

    def close_event_streams() -> None:
        nonlocal streams_closed
        streams_closed = True
        for subscriber in subscribers:
            subscriber.close()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:
            close_event_streams()
            for task in start_tasks:
                task.cancel()
            await asyncio.gather(*start_tasks, return_exceptions=True)
            await asyncio.gather(*(task for _, task in hooks.values()), return_exceptions=True)
            await asyncio.gather(*(task for _, task in desktop_requests.values()), return_exceptions=True)

    app = FastAPI(title="Audio Use Agent API", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.registry = hub.registry
    app.state.close_event_streams = close_event_streams
    app.add_middleware(_AgentSecurity, token=token.encode("ascii"), port=port)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "Invalid request parameters"}, status_code=422)

    app.add_exception_handler(ProcessCaptureUnavailable, process_capture_error)

    def session_snapshot(session_id: str) -> SessionSnapshot:
        try:
            return hub.registry.get(session_id)
        except KeyError:
            raise HTTPException(404, "Session not found") from None

    @app.get("/v1/providers")
    async def providers() -> dict[str, Any]:
        return {"providers": registry.list_public_providers()}

    @app.get("/v1/endpoints")
    async def endpoints() -> dict[str, Any]:
        audio_endpoints = hub.audio_endpoints
        return {
            "active_endpoint_id": hub.active_endpoint_id,
            "endpoints": [
                {**status, "capabilities": asdict(audio_endpoints[status["id"]].capabilities)}
                for status in hub.endpoints_snapshot()
            ],
        }

    @app.get("/v1/diagnostics")
    async def diagnostics() -> dict[str, Any]:
        configured = key_status()
        return {
            "models": {provider: {"key_configured": ready} for provider, ready in configured.items()},
            "any_voice_ready": any(configured.values()),
        }

    @app.get("/v1/desktop/targets")
    async def desktop_targets(preset: str | None = None) -> dict[str, Any]:
        async def enumerate_targets() -> dict[str, Any]:
            try:
                items = await asyncio.to_thread(list_targets, preset)
            except ValueError:
                raise HTTPException(422, "Unknown desktop target preset") from None
            return {"targets": await asyncio.to_thread(enrich_desktop_targets, items)}

        return await desktop_operation(enumerate_targets())

    @app.get("/v1/desktop/system-input")
    async def desktop_system_input_status() -> dict[str, Any]:
        return await asyncio.to_thread(system_input_manager.status)

    @app.post("/v1/desktop/system-input")
    async def desktop_system_input(body: dict[str, Any]) -> dict[str, Any]:
        mode = body.get("mode")
        if set(body) != {"mode"} or not isinstance(mode, str) or mode not in ("voice_mic", "restore"):
            raise HTTPException(422, "Expected mode 'voice_mic' or 'restore'")
        return await asyncio.to_thread(system_input_manager.set_mode, mode)

    @app.post("/v1/desktop/codex-voice")
    async def desktop_codex_voice(request: Request, body: Any = Body(...)) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise HTTPException(422, "Expected a JSON object")
        action = body.get("action")
        if not isinstance(action, str) or action not in ("status", "start", "stop"):
            raise HTTPException(422, "action must be status, start, or stop")
        fields = {
            "status": set(),
            "start": {"thread_id", "timeout_s", "detach", "borrow_voice_mic"},
            "stop": {"restore_mic"},
        }[action]
        if body.keys() - (fields | {"action"}):
            raise HTTPException(422, "Unsupported fields for action")
        options = {key: value for key, value in body.items() if key != "action"}
        if action == "start":
            options = {"thread_id": None, "timeout_s": 15.0, "detach": True, "borrow_voice_mic": True, **options}
            if options["thread_id"] is not None and not isinstance(options["thread_id"], str):
                raise HTTPException(422, "thread_id must be a string or null")
            timeout = options["timeout_s"]
            if type(timeout) not in (int, float) or (isinstance(timeout, float) and not math.isfinite(timeout)):
                raise HTTPException(422, "timeout_s must be a finite number")
        elif action == "stop":
            options.setdefault("restore_mic", True)
        for key in fields & {"detach", "borrow_voice_mic", "restore_mic"}:
            if type(options[key]) is not bool:
                raise HTTPException(422, f"{key} must be a boolean")

        # Native helpers inherit the host gateway's macOS permission context.
        # Credentials stay in memory (and the helper environment), never argv.
        if action != "status":
            options.update(gateway_url=f"http://127.0.0.1:{request.url.port or 8767}", token=token)
        operation = {
            "status": codex_voice.codex_voice_status,
            "start": codex_voice.start_codex_voice,
            "stop": codex_voice.stop_codex_voice,
        }[action]
        try:
            return await asyncio.to_thread(operation, **options)
        except AgentError as exc:
            raise HTTPException(422 if exc.payload["type"] == "arguments" else 503, exc.payload["detail"]) from None

    async def desktop_request(
        request_id: str, fingerprint: tuple, operation: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        if request_id in desktop_requests:
            previous, task = desktop_requests[request_id]
            if previous != fingerprint:
                raise HTTPException(409, "Request ID already used with different parameters")
        else:
            if streams_closed:
                raise HTTPException(503, "Gateway is shutting down")
            task = asyncio.create_task(desktop_operation(operation()))
            desktop_requests[request_id] = fingerprint, task
        return await asyncio.shield(task)

    @app.post("/v1/desktop/endpoints", status_code=201)
    async def desktop_start(body: dict[str, Any]) -> dict[str, Any]:
        request_id = _request_id(body, {"pid", "target", "preset", "playback_device", "allow_system_loopback"})
        selector, target, playback, allow_system_loopback = validate_desktop_start(body)

        async def start() -> dict[str, Any]:
            snapshot = await start_desktop_endpoint(
                hub, target, playback, allow_system_loopback,
                is_windows=windows_capture_platform, windows_factory=create_windows_endpoint,
            )
            return {**snapshot, "request_id": request_id}

        return await desktop_request(request_id, ("start", selector, target, playback, allow_system_loopback), start)

    @app.post("/v1/desktop/endpoints/{endpoint_id}/stop")
    async def desktop_stop(endpoint_id: str, body: dict[str, Any]) -> dict[str, Any]:
        request_id = _request_id(body, set())

        async def stop() -> dict[str, Any]:
            if not await hub.unregister_native_endpoint(endpoint_id):
                raise HTTPException(404, "Native desktop endpoint not found")
            return {"endpoint_id": endpoint_id, "request_id": request_id, "status": "stopped"}

        return await desktop_request(request_id, ("stop", endpoint_id), stop)

    async def start_worker(
        request_id: str, admitted: asyncio.Future[SessionSnapshot | int],
        config: SessionConfig, options: dict[str, Any],
    ) -> None:
        failure = 503
        try:
            await hub.start_session(config, **options, replace_active=False, on_reserved=admitted.set_result)
        except SessionConflictError:
            failure = 409
        except KeyError:
            failure = 404
        except Exception:
            _logger.warning("Agent session failed to start")
        finally:
            if not admitted.done():
                starts.pop(request_id, None)
                admitted.set_result(failure)

    @app.post("/v1/sessions", status_code=202)
    async def start_session(body: dict[str, Any]) -> dict[str, Any]:
        defaults = {
            "voice": "", "system_prompt": "", "language": "zh",
            "wait_for_answer": True, "ai_speak_first": False, "gate_mode": "auto_smart",
        }
        request_id = _request_id(body, defaults.keys() | {"provider", "model", "endpoint_id", "options"})
        params = {**defaults, **{key: value for key, value in body.items() if key != "request_id"}}
        if params.get("provider") in registry.runnable_provider_ids() and registry.get_provider(params["provider"]).kind == "desktop_bridge":
            params.setdefault("model", "")
            if "wait_for_answer" not in body:
                params["wait_for_answer"] = False
        if "endpoint_id" in params and (
            not isinstance(params["endpoint_id"], str) or not params["endpoint_id"].strip()
        ):
            raise HTTPException(422, "Expected an endpoint ID")
        _validated_command("start", params)
        fingerprint = hashlib.sha256(json.dumps(params, sort_keys=True).encode("ascii")).digest()
        if request_id in starts:
            original, admitted = starts[request_id]
            if original != fingerprint:
                raise HTTPException(409, "Request ID already used with different parameters")
        else:
            if streams_closed:
                raise HTTPException(503, "Gateway is shutting down")
            admitted = asyncio.get_running_loop().create_future()
            starts[request_id] = fingerprint, admitted
            options = {key: params.pop(key) for key in ("wait_for_answer", "ai_speak_first", "gate_mode")}
            if "endpoint_id" in params:
                options["endpoint_id"] = params.pop("endpoint_id")
            task = asyncio.create_task(start_worker(request_id, admitted, SessionConfig(**params), options))
            start_tasks.add(task)
            task.add_done_callback(start_tasks.discard)
        result = await asyncio.shield(admitted)
        if isinstance(result, int):
            detail = {404: "Endpoint not found", 409: "An AI session is already active"}.get(
                result, "Session start unavailable",
            )
            raise HTTPException(result, detail)
        return {
            "session_id": result.session_id, "state": result.state, "gate_state": result.gate_state,
            "remote_call_state": result.remote_call_state, "next_cursor": result.next_cursor,
        }

    @app.get("/v1/sessions/{session_id}")
    async def read_session(
        session_id: str, after_seq: int = Query(0, ge=0),
        limit: int = Query(50, ge=1), byte_budget: int = Query(32_768, ge=2),
    ) -> dict[str, Any]:
        snapshot = session_snapshot(session_id)
        page = hub.registry.transcripts(session_id).page(after_seq, limit, byte_budget)
        diagnostics = {}
        active = hub.registry.active
        if active is not None and active.session_id == session_id:
            diagnostics["downlink_rms"] = hub.telemetry.recent_downlink_rms()
            endpoint = hub.active_native_endpoint
            if endpoint is not None:
                diagnostics["call_endpoint"] = {
                    "id": endpoint.endpoint_id, "capture_rms": endpoint.capture_rms,
                    "silence_warning": endpoint.silence_warning,
                    "target": endpoint.target.snapshot() if endpoint.target else None,
                }
            bridge = getattr(hub.provider, "bridge_diagnostics", None)
            if callable(bridge):
                diagnostics["provider_bridge"] = bridge()
            try:
                telephony = await asyncio.wait_for(asyncio.to_thread(probe_macos_call_processes), 0.25)
            except Exception:
                telephony = {}
            processes = telephony.get("telephony_processes", [])
            if processes:
                diagnostics["telephony_processes"] = processes
            is_active = (snapshot.gate_state == "open"
                         or diagnostics.get("call_endpoint", {}).get("capture_rms", 0) > 0
                         or any(p.get(key, False) for p in processes
                                for key in ("is_running", "is_outputting", "is_inputting")))
            diagnostics["call_activity"] = "active" if is_active else "idle"
            active = hub.registry.active
            if active is None or active.session_id != session_id:
                diagnostics = {}
        return {**asdict(snapshot), **asdict(page), "diagnostics": diagnostics}

    async def command_response(
        session_id: str, request_id: str, command: CommandKind, submission: Awaitable[CommandReceipt],
    ) -> JSONResponse:
        try:
            receipt = await asyncio.wait_for(submission, _COMMAND_WAIT)
        except IdempotencyConflictError:
            raise HTTPException(409, "Request ID already used with different parameters") from None
        except NudgeScopeError as exc:
            return JSONResponse({"detail": "Unsupported nudge scope", "supported_scopes": exc.supported_scopes}, 422)
        except KeyError:
            raise HTTPException(404, "Session not found") from None
        except ValueError:
            raise HTTPException(422, "Invalid command parameters") from None
        except TimeoutError:
            # CallHub shields admitted commands from cancellation. Replay can read the final receipt.
            return JSONResponse(asdict(CommandReceipt(session_id, request_id, command, "accepted")), 202)
        return JSONResponse(asdict(receipt))

    @app.post("/v1/sessions/{session_id}/nudges")
    async def nudge(session_id: str, body: dict[str, Any]) -> JSONResponse:
        request_id = _request_id(body, {"text", "timing", "scope", "ttl_ms"})
        scope = body.get("scope")
        if "scope" in body and scope not in ("next_turn", "session"):
            raise HTTPException(422, "Invalid nudge scope")
        return await command_response(session_id, request_id, "nudge", hub.submit_nudge(
            session_id, request_id, body.get("text"), timing=body.get("timing", "now"),
            scope=scope, ttl_ms=body.get("ttl_ms", 10_000),
        ))

    @app.post("/v1/sessions/{session_id}/dtmf")
    async def dtmf(session_id: str, body: dict[str, Any]) -> JSONResponse:
        request_id = _request_id(body, {"digits"})
        _validated_command("dtmf", body)
        return await command_response(
            session_id, request_id, "dtmf", hub.submit_dtmf(session_id, request_id, body.get("digits")),
        )

    @app.post("/v1/sessions/{session_id}/stop")
    async def stop_session(session_id: str, body: dict[str, Any]) -> JSONResponse:
        request_id = _request_id(body, set())
        return await command_response(session_id, request_id, "stop", hub.submit_stop(session_id, request_id))

    async def send_hook(endpoint: AudioEndpoint, request_id: str, action: str) -> dict[str, str]:
        endpoint_id = endpoint.endpoint_id
        status = "outcome_unknown"
        try:
            if (hub.audio_endpoints.get(endpoint_id) is endpoint and endpoint.capabilities.hardware_hook
                    and await hub.send_hook(action, endpoint_id=endpoint_id) == f"hook_{action}_sent"):
                status = "forwarded"
        except Exception:
            pass
        return {"endpoint_id": endpoint_id, "request_id": request_id, "action": action, "status": status}

    @app.post("/v1/endpoints/{endpoint_id}/call-control")
    async def call_control(endpoint_id: str, body: dict[str, Any]) -> dict[str, str]:
        request_id = _request_id(body, {"action"})
        _validated_command("hook", body)
        action = body["action"]
        key = endpoint_id, request_id
        if key in hooks:
            previous, task = hooks[key]
            if previous != action:
                raise HTTPException(409, "Request ID already used with different parameters")
        else:
            endpoint = hub.audio_endpoints.get(endpoint_id)
            if endpoint is None:
                raise HTTPException(404, "Endpoint not found")
            if not endpoint.capabilities.hardware_hook:
                raise HTTPException(422, "Endpoint does not support hardware hook")
            task = asyncio.create_task(send_hook(endpoint, request_id, action))
            hooks[key] = action, task
        return await asyncio.shield(task)

    @app.get("/v1/sessions/{session_id}/events")
    async def events(session_id: str, request: Request, after_seq: int = Query(0, ge=0)) -> StreamingResponse:
        session_snapshot(session_id)
        cursors = request.headers.getlist("last-event-id")
        if cursors and cursors != [""]:
            if len(cursors) != 1 or not cursors[0].isascii() or not cursors[0].isdecimal() or len(cursors[0]) > 20:
                raise HTTPException(422, "Invalid Last-Event-ID")
            after_seq = int(cursors[0])
        assembler = hub.registry.transcripts(session_id)

        async def stream() -> AsyncGenerator[str, None]:
            if streams_closed:
                return
            subscriber = _Subscriber(after_seq)
            subscribers.add(subscriber)
            try:
                with assembler.subscribe(subscriber.notify, after_seq) as history:
                    if history and history[0].seq > after_seq + 1:
                        yield f'event: gap\ndata: {{"first_available_seq":{history[0].seq}}}\n\n'
                    for event in history:
                        if subscriber.closed:
                            return
                        yield _event_frame(event)
                    while not subscriber.closed:
                        try:
                            event = await asyncio.wait_for(subscriber.queue.get(), _SSE_KEEPALIVE)
                        except TimeoutError:
                            yield ": keepalive\n\n"
                            continue
                        if event is None or subscriber.closed:
                            return
                        yield _event_frame(event)
            finally:
                subscribers.discard(subscriber)

        return _EventStream(stream())

    return app
