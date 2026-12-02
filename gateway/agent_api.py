"""Loopback HTTP control and transcript streaming for the shared CallHub."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import tempfile
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from audio_dsp import pcm16_rms
from command_queue import IdempotencyConflictError
from endpoints import AudioEndpoint
from endpoints.native_desktop import (
    DESKTOP_PRESETS, AmbiguousTarget, CaptureUnavailable, TargetNotFound, create_windows_endpoint,
    platform_targets as list_targets, windows_capture_platform,
)
from endpoints.windows_capture import ProcessCaptureUnavailable
from events import CommandKind, CommandReceipt, SessionEvent
from protocol import validate_command
from providers import SessionConfig
from providers.base import NudgeScopeError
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
    try:
        validate_command({**body, "cmd": kind})
    except ValueError:
        raise HTTPException(422, "Invalid command parameters") from None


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

    @app.exception_handler(ProcessCaptureUnavailable)
    async def process_capture_error(request: Request, exc: ProcessCaptureUnavailable) -> JSONResponse:
        return JSONResponse({"code": exc.code, "detail": str(exc)}, status_code=503)

    def session_snapshot(session_id: str) -> SessionSnapshot:
        try:
            return hub.registry.get(session_id)
        except KeyError:
            raise HTTPException(404, "Session not found") from None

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
    async def diagnostics() -> dict[str, dict[str, dict[str, bool]]]:
        return {"models": {
            "openai": {"key_configured": bool(os.getenv("OPENAI_API_KEY", "").strip())},
            "gemini": {"key_configured": bool(os.getenv("GEMINI_API_KEY", "").strip())},
        }}

    async def desktop_operation(operation: Awaitable[dict[str, Any]]) -> dict[str, Any]:
        try:
            return await operation
        except TargetNotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except AmbiguousTarget as exc:
            raise HTTPException(409, str(exc)) from None
        except ProcessCaptureUnavailable:
            raise
        except CaptureUnavailable as exc:
            raise HTTPException(503, str(exc)) from None
        except HTTPException:
            raise
        except Exception:
            _logger.exception("Native desktop operation failed")
            raise HTTPException(503, "Native desktop audio unavailable") from None

    @app.get("/v1/desktop/targets")
    async def desktop_targets(preset: str | None = None) -> dict[str, Any]:
        async def enumerate_targets() -> dict[str, Any]:
            try:
                items = await asyncio.to_thread(list_targets, preset)
            except ValueError:
                raise HTTPException(422, "Unknown desktop target preset") from None
            return {"targets": [target.snapshot() for target in items]}

        return await desktop_operation(enumerate_targets())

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
        selectors = body.keys() & {"pid", "target", "preset"}
        request_id = _request_id(body, {"pid", "target", "preset", "playback_device", "allow_system_loopback"})
        if len(selectors) != 1:
            raise HTTPException(422, "Specify exactly one of pid, target, or preset")
        selector = next(iter(selectors))
        target = body[selector]
        if selector == "pid":
            if type(target) is not int or target <= 0:
                raise HTTPException(422, "Expected a positive PID")
        elif not isinstance(target, str) or not target.strip():
            raise HTTPException(422, "Expected a target name or preset")
        else:
            target = target.strip()
            if selector == "preset" and target.casefold() not in DESKTOP_PRESETS:
                raise HTTPException(422, "Unknown desktop target preset")
        playback = body.get("playback_device")
        if playback is not None and not (
            (type(playback) is int and playback >= 0) or (isinstance(playback, str) and playback.strip())
        ):
            raise HTTPException(422, "Expected a playback device name or nonnegative index")
        allow_system_loopback = body.get("allow_system_loopback", False)
        if type(allow_system_loopback) is not bool:
            raise HTTPException(422, "allow_system_loopback must be a JSON boolean")

        async def start() -> dict[str, Any]:
            if windows_capture_platform():
                async def on_pcm(pcm: bytes) -> None:
                    if hub.active_native_endpoint is endpoint:
                        hub.telemetry.on_uplink_frame(endpoint.endpoint_id, pcm, pcm16_rms(pcm))
                        await hub.forward_uplink(pcm)

                endpoint = create_windows_endpoint(
                    target, on_pcm=on_pcm, playback=playback, allow_system_loopback=allow_system_loopback,
                )
                await hub.register_native_endpoint(endpoint)
            else:
                if allow_system_loopback:
                    raise HTTPException(422, "allow_system_loopback is only available on Windows")
                endpoint = await hub.start_native_endpoint(target, playback=playback)
            return {**endpoint.snapshot(), "endpoint_id": endpoint.endpoint_id, "request_id": request_id,
                    "capabilities": asdict(endpoint.capabilities)}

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
        request_id = _request_id(body, defaults.keys() | {"provider", "model", "endpoint_id"})
        params = {**defaults, **{key: value for key, value in body.items() if key != "request_id"}}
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
        return {**asdict(snapshot), **asdict(page)}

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
