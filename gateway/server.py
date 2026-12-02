"""Audio Use Voice Gateway (FastAPI + WebSocket + UDP).

Core hub orchestrating:
  - /ws/device + UDP (port+1): Hardware (ESP32-S3 StickS3) & desktop virtual-audio endpoints
  - /ws/ui                   : Web Control Console (endpoint switcher, live transcripts,
                               whisper nudge, DTMF, HID hook, browser-mic test)

Submodules keep concerns separated:
  - protocol.py      : wire constants, JSON/command validation, language lock
  - udp_transport.py : connectionless 20ms UDP PCM16 audio ingress
  - pacer.py         : 650ms jitter-resilient downlink pacer & barge-in flush
  - call_gate.py     : optional outgoing-ringtone Answer Gate & heartbeat idle rearm
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Literal, Optional, Set

from dotenv import load_dotenv
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response

from audio_dsp import CallAnswerDetector, UplinkAGC, generate_dtmf, pcm16_rms
from call_gate import CallGateMixin
from endpoints import AudioEndpoint, EndpointConnAdapter
from events import TranscriptUpdate
from pacer import flush_downlink, run_downlink_pacer
from protocol import (
    BURST_STEP_S,
    CHUNK_FRAME_BYTES,
    CHUNK_FRAME_MS,
    MAX_OUT_BYTES,
    MAX_WS_PAYLOAD,
    TAIL_IDLE_S,
    TARGET_LEAD_MS,
    UDP_AUDIO_HDR,
    UDP_FLAG_FLUSH,
    UDP_MAGIC,
    UDP_TYPE_DOWNLINK,
    UDP_TYPE_HELLO,
    UDP_TYPE_UPLINK,
    UI_AUDIO_QUEUE_SIZE,
    VALID_GATE_MODES,
    VALID_HOOK_ACTIONS,
    WS_FRAME_DOWNLINK_AI,
    WS_FRAME_UPLINK_CALLER,
    WS_SEND_TIMEOUT,
    EndpointConn,
    apply_language_lock,
    generate_test_tone_16k,
    json_object as _json_object,
    validate_command,
)
from providers import (
    GeminiLiveProvider,
    LiveCallbacks,
    LiveProvider,
    OpenAIRealtimeProvider,
    SessionConfig,
)
from session_registry import SessionConflictError, SessionRegistry
from telemetry import CallTelemetry
from udp_transport import UdpAudioProtocol as _UdpAudioProtocol

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("audiouse.gateway")


def json_object(raw: str) -> Dict[str, Any]:
    return _json_object(raw, max_payload=MAX_WS_PAYLOAD)


class UdpAudioProtocol(_UdpAudioProtocol):
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(loop, hub_getter=lambda: hub)


@asynccontextmanager
async def lifespan(app: FastAPI):
    loop = asyncio.get_running_loop()
    host = os.getenv("GATEWAY_HOST", "0.0.0.0")
    udp_port = int(os.getenv("GATEWAY_PORT", "8765")) + 1
    transport, protocol = await loop.create_datagram_endpoint(
        lambda: UdpAudioProtocol(loop), local_addr=(host, udp_port)
    )
    logger.info("UDP 20ms audio transport listening on %s:%d", host, udp_port)
    try:
        yield
    finally:
        # Stop ingress first; cleanup must also run if provider.stop fails.
        transport.close()
        protocol._consumer.cancel()
        try:
            await hub.stop_session()
        finally:
            tasks = [protocol._consumer]
            for task in (hub._pacer_task, hub._metrics_task, *hub._ui_audio_tasks.values()):
                if task:
                    task.cancel()
                    tasks.append(task)
            if hub._udp_flush_handle:
                hub._udp_flush_handle.cancel()
                hub._udp_flush_handle = None
            await asyncio.gather(*tasks, return_exceptions=True)
            hub._pacer_task = hub._metrics_task = None
            hub._ui_audio_tasks.clear()
            hub._ui_audio_queues.clear()
            hub.ui_clients.clear()
            hub.monitor_clients.clear()
            hub.udp_transport = None
            hub.telemetry.close()


app = FastAPI(title="Audio Use Voice Gateway", lifespan=lifespan)


class CallHub(CallGateMixin):
    def __init__(self) -> None:
        self.endpoints: Dict[str, EndpointConn] = {}
        self._audio_endpoints: Dict[str, AudioEndpoint] = {}
        self.registry = SessionRegistry()
        self._pending_session_starts = 0
        self.active_endpoint_id: Optional[str] = None
        self.preferred_endpoint_id: Optional[str] = None
        self.ui_clients: Set[WebSocket] = set()
        self._ui_audio_queues: Dict[WebSocket, asyncio.Queue[bytes]] = {}
        self._ui_audio_tasks: Dict[WebSocket, asyncio.Task[None]] = {}
        self.monitor_clients: Set[WebSocket] = set()
        self.provider: Optional[LiveProvider] = None
        self.active_cfg: Optional[SessionConfig] = None
        self._provider_needs_reconnect = False
        self._hardware_was_active = False
        self._hardware_idle_since: Optional[float] = None
        self.call_state: Literal["idle", "armed", "live"] = "idle"
        self.gate_mode: Literal["auto_smart", "manual", "auto_mic"] = "auto_smart"
        self.wait_for_answer = True
        self.ai_speak_first = False
        self._call_generation = 0
        self._session_revision = 0
        self.answer_detector = CallAnswerDetector()
        self._answer_pending = bytearray()
        self._answer_frame_time: Optional[float] = None
        self._auto_answer_generation: Optional[int] = None
        self._uplink_lock = asyncio.Lock()
        self._out_buf = bytearray()
        self._out_event: Optional[asyncio.Event] = None
        self._pacer_task: Optional[asyncio.Task[None]] = None
        self._metrics_task: Optional[asyncio.Task[None]] = None
        self._pacer_gen = 0
        self._out_last_audio_at: Optional[float] = None
        self._last_downlink_sent_at: Optional[float] = None
        self._udp_flush_handle: Optional[asyncio.TimerHandle] = None
        self._lock = asyncio.Lock()
        self._ep_seq = 0
        self.udp_transport: Optional[asyncio.DatagramTransport] = None
        self.udp_peers: Dict[str, tuple[str, int]] = {}
        self._udp_tx_seq = 0
        self._udp_rx_last_seq: Dict[str, int] = {}
        self.udp_rx_lost = 0
        self.uplink_agc = UplinkAGC(target_rms=3200.0, noise_gate_rms=55.0, max_gain=4.0)
        self.telemetry = CallTelemetry(BASE_DIR / "logs")

    @property
    def active_endpoint(self) -> Optional[EndpointConn]:
        if self.active_endpoint_id and self.active_endpoint_id in self.endpoints:
            return self.endpoints[self.active_endpoint_id]
        return None

    @property
    def audio_endpoints(self) -> Dict[str, AudioEndpoint]:
        return dict(self._audio_endpoints)

    @property
    def active_audio_endpoint(self) -> Optional[AudioEndpoint]:
        return self._audio_endpoints.get(self.active_endpoint_id) if self.active_endpoint_id else None

    def endpoints_snapshot(self) -> List[Dict[str, Any]]:
        items = []
        for ep_id, ep in self.endpoints.items():
            st = dict(ep.status)
            st["id"] = ep_id
            st["active"] = (ep_id == self.active_endpoint_id)
            items.append(st)
        return items

    def active_device_status(self) -> Dict[str, Any]:
        ep = self.active_endpoint
        if not ep:
            return {"connected": False}
        st = dict(ep.status)
        st["id"] = ep.endpoint_id
        st["connected"] = True
        return st

    def register_endpoint(self, ws: WebSocket, requested_id: str) -> str:
        old_active = self.active_endpoint
        ep_id = requested_id.strip() or "device"
        connection = EndpointConn(endpoint_id=ep_id, ws=ws, status={"connected": True, "board": ep_id})
        self.endpoints[ep_id] = connection
        self._audio_endpoints[ep_id] = EndpointConnAdapter(connection, send_timeout=WS_SEND_TIMEOUT)
        if self.preferred_endpoint_id == ep_id:
            self.active_endpoint_id = ep_id
        elif not self.active_endpoint_id or self.active_endpoint_id not in self.endpoints:
            self.active_endpoint_id = ep_id
        elif self.preferred_endpoint_id is None and ep_id == "sticks3":
            self.active_endpoint_id = ep_id
        if old_active is not self.active_endpoint:
            self._call_generation += 1
            self._reset_answer_detector()
            self._hardware_was_active = False
            self._hardware_idle_since = None
        return ep_id

    def unregister_endpoint(self, ep_id: str, ws: WebSocket) -> bool:
        ep = self.endpoints.get(ep_id)
        if not ep or ep.ws is not ws:
            return False
        del self.endpoints[ep_id]
        self._audio_endpoints.pop(ep_id, None)
        self.udp_peers.pop(ep_id, None)
        self._udp_rx_last_seq.pop(ep_id, None)
        if self.active_endpoint_id == ep_id:
            self.active_endpoint_id = next(iter(self.endpoints), None)
            self._call_generation += 1
            self._reset_answer_detector()
            self._hardware_was_active = False
            self._hardware_idle_since = None
        return True

    async def set_active_endpoint(self, ep_id: str) -> bool:
        if ep_id not in self.endpoints:
            return False
        self.preferred_endpoint_id = ep_id
        if self.active_endpoint_id != ep_id:
            await self.send_flush()
            self.active_endpoint_id = ep_id
            self._call_generation += 1
            self._reset_answer_detector()
            self._hardware_was_active = False
            self._hardware_idle_since = None
        await self.broadcast_devices()
        await self.broadcast_ui({"type": "status", "message": f"Switched active endpoint to: {ep_id}"})
        return True

    async def broadcast_devices(self) -> None:
        await self.broadcast_ui(
            {
                "type": "devices",
                "active_id": self.active_endpoint_id,
                "endpoints": self.endpoints_snapshot(),
                "status": self.active_device_status(),
            }
        )

    async def broadcast_caller_monitor(self, pcm16: bytes) -> None:
        """Forward live caller audio (0x01) to UI clients that enabled real-time monitoring."""
        if not self.monitor_clients or not pcm16:
            return
        packet = bytes([WS_FRAME_UPLINK_CALLER]) + pcm16
        stale = []
        for ws in list(self.monitor_clients):
            try:
                await asyncio.wait_for(ws.send_bytes(packet), WS_SEND_TIMEOUT)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.monitor_clients.discard(ws)

    def is_ai_playing(self) -> bool:
        return bool(self._out_buf) or (
            self._last_downlink_sent_at is not None
            and asyncio.get_running_loop().time() - self._last_downlink_sent_at < 0.7
        )

    async def broadcast_ui(self, payload: Dict[str, Any]) -> None:
        if not self.ui_clients:
            return
        text = json.dumps(payload, ensure_ascii=False)
        stale = []
        for ws in list(self.ui_clients):
            try:
                await asyncio.wait_for(ws.send_text(text), WS_SEND_TIMEOUT)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.unregister_ui(ws)

    def register_ui(self, ws: WebSocket) -> None:
        self.ui_clients.add(ws)
        if ws not in self._ui_audio_queues:
            queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=UI_AUDIO_QUEUE_SIZE)
            self._ui_audio_queues[ws] = queue
            self._ui_audio_tasks[ws] = asyncio.create_task(self._ui_audio_sender(ws, queue))

    def unregister_ui(self, ws: WebSocket) -> None:
        self.ui_clients.discard(ws)
        self.monitor_clients.discard(ws)
        self._ui_audio_queues.pop(ws, None)
        task = self._ui_audio_tasks.pop(ws, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _ui_audio_sender(self, ws: WebSocket, queue: asyncio.Queue[bytes]) -> None:
        try:
            while True:
                await ws.send_bytes(await queue.get())
        except Exception:
            self.unregister_ui(ws)

    def _enqueue_ui_audio(self, packet: bytes) -> None:
        """UI monitoring is best effort and must never backpressure the UDP pacer."""
        for ws in list(self.ui_clients):
            self.register_ui(ws)
            queue = self._ui_audio_queues[ws]
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(packet)

    def _ensure_pacer(self) -> None:
        if self._out_event is None:
            self._out_event = asyncio.Event()
        if self._pacer_task is None or self._pacer_task.done():
            self._pacer_task = asyncio.create_task(self._downlink_pacer_loop())
        if self._metrics_task is None or self._metrics_task.done():
            self._metrics_task = asyncio.create_task(self._metrics_loop())

    async def _metrics_loop(self) -> None:
        while True:
            await asyncio.sleep(5.0)
            self.telemetry.maybe_flush_window(self.active_endpoint_id, len(self._out_buf))

    async def _downlink_pacer_loop(self) -> None:
        await run_downlink_pacer(
            self,
            get_target_lead_ms=lambda: TARGET_LEAD_MS,
            get_burst_step_s=lambda: BURST_STEP_S,
            get_tail_idle_s=lambda: TAIL_IDLE_S,
        )

    async def broadcast_audio_downlink(self, pcm16: bytes) -> None:
        """Enqueue 16kHz PCM16 for paced 20ms streaming to active endpoint & UI clients."""
        if not pcm16 or self.call_state == "armed":
            return
        self._ensure_pacer()
        aligned = len(pcm16) & ~1
        if aligned <= 0:
            return
        chunk = pcm16[:aligned]
        accepted = chunk[: max(0, MAX_OUT_BYTES - len(self._out_buf))]
        if not accepted:
            return
        self._out_buf.extend(accepted)
        self._out_last_audio_at = asyncio.get_running_loop().time()
        self.telemetry.on_ai_audio_enqueued(accepted, len(self._out_buf))
        assert self._out_event is not None
        self._out_event.set()

    async def send_flush(self) -> None:
        await flush_downlink(self)

    async def send_hook(self, action: str) -> str:
        ep = self.active_endpoint
        if not ep:
            return "no_device_connected"
        if action not in VALID_HOOK_ACTIONS:
            raise ValueError("Unsupported hook action")
        await asyncio.wait_for(ep.ws.send_text(json.dumps({"type": "hook", "action": action})), WS_SEND_TIMEOUT)
        await self.broadcast_ui({"type": "status", "message": f"Sent USB HID hook ({ep.endpoint_id}): {action}"})
        return f"hook_{action}_sent"

    async def inject_dtmf(self, digits: str) -> str:
        pcm = generate_dtmf(digits, sample_rate=16000)
        if not pcm:
            return "invalid_dtmf_digits"
        await self.broadcast_ui({"type": "status", "message": f"Injecting DTMF tones: {digits}"})
        await self.broadcast_audio_downlink(pcm)
        return f"dtmf_{digits}_sent"

    async def inject_test_tone(self) -> str:
        ep = self.active_endpoint
        pcm = generate_test_tone_16k(freq_hz=440.0, duration_s=3.0)
        target = ep.endpoint_id if ep else "browser-only"
        await self.broadcast_ui({"type": "status", "message": f"Injecting 3s clean 440Hz test tone -> {target}"})
        await self.broadcast_audio_downlink(pcm)
        return "test_tone_sent"

    @asynccontextmanager
    async def _session_start_lock(self, replace_active: bool) -> AsyncIterator[int]:
        # Reserve the start before awaiting the lifecycle lock. A competing
        # agent must fail without invalidating the current generation.
        if not replace_active and (self._pending_session_starts or self.registry.active or self.provider):
            raise SessionConflictError("An AI session is active or a start is pending")
        self._pending_session_starts += 1
        self._call_generation += 1
        self._session_revision += 1
        revision = self._session_revision
        try:
            async with self._lock:
                yield revision
        finally:
            self._pending_session_starts -= 1

    async def start_session(
        self,
        cfg: SessionConfig,
        wait_for_answer: bool = True,
        ai_speak_first: bool = False,
        gate_mode: Literal["auto_smart", "manual", "auto_mic"] = "auto_smart",
        *,
        replace_active: bool = True,
    ) -> None:
        if gate_mode not in VALID_GATE_MODES:
            raise ValueError(f"Unsupported gate mode: {gate_mode}")
        async with self._session_start_lock(replace_active) as revision:
            if revision != self._session_revision:
                return
            await self._stop_session_locked()
            session = self.registry.start(cfg.provider, cfg.model)
            transcripts = self.registry.transcripts(session.session_id)

            async def on_audio(pcm16: bytes) -> None:
                if self.provider is prov and not self._provider_needs_reconnect and self.call_state == "live":
                    await self.broadcast_audio_downlink(pcm16)

            async def on_flush() -> None:
                if self.provider is prov:
                    await self.send_flush()

            async def on_transcript(role: str, text: str, is_final: bool) -> None:
                if self.provider is not prov or self.call_state != "live":
                    return
                if role in ("ai", "assistant", "caller", "system") and (
                    getattr(prov, "PROVIDES_TRANSCRIPT_METADATA", False) is not True
                ):
                    normalized_role = "assistant" if role == "ai" else role
                    mode = "auto" if is_final else "delta"
                    transcripts.ingest(TranscriptUpdate(normalized_role, text, is_final, mode=mode))
                self.telemetry.on_transcript(role, text, is_final)
                await self.broadcast_ui({"type": "transcript", "role": role, "text": text, "final": is_final})

            async def on_transcript_metadata(update: TranscriptUpdate) -> None:
                if self.provider is prov and self.call_state == "live":
                    transcripts.ingest(update)

            async def on_tool(name: str, args: Dict[str, Any]) -> str:
                if self.provider is not prov or self.call_state != "live":
                    return "call_not_live"
                logger.info("AI tool call: %s(%s)", name, args)
                await self.broadcast_ui({"type": "tool", "name": name, "args": args})
                if name == "press_dtmf":
                    res = await self.inject_dtmf(str(args.get("digits", "")))
                elif name == "hang_up":
                    res = await self.send_hook("hangup")
                else:
                    res = f"unknown_tool:{name}"
                self.telemetry.on_tool_call(name, args, res)
                return res

            async def on_status(msg: str) -> None:
                if self.provider is not prov:
                    return
                logger.info("Provider status: %s", msg)
                self.telemetry.on_provider_event("status", {"message": msg})
                await self.broadcast_ui({"type": "status", "message": msg})

            async def on_disconnect(reason: str) -> None:
                await self._provider_disconnected(prov, reason)

            cbs = LiveCallbacks(
                on_audio_16k=on_audio,
                on_flush=on_flush,
                on_transcript=on_transcript,
                on_tool_call=on_tool,
                on_status=on_status,
                on_disconnect=on_disconnect,
                on_transcript_metadata=on_transcript_metadata,
            )

            try:
                cfg = apply_language_lock(cfg)
                self.uplink_agc.reset()
                self._reset_answer_detector()

                if cfg.provider == "gemini":
                    api_key = os.getenv("GEMINI_API_KEY", "").strip()
                    prov: LiveProvider = GeminiLiveProvider(api_key, cfg, cbs)
                elif cfg.provider == "openai":
                    api_key = os.getenv("OPENAI_API_KEY", "").strip()
                    prov = OpenAIRealtimeProvider(api_key, cfg, cbs)
                else:
                    raise ValueError(f"Unsupported provider: {cfg.provider}")
            except Exception:
                self.registry.finish(session.session_id, failed=True)
                raise

            self.provider = prov
            self.active_cfg = cfg
            self.wait_for_answer = wait_for_answer
            self.ai_speak_first = ai_speak_first
            self.gate_mode = gate_mode
            try:
                await self._set_call_state("armed" if wait_for_answer else "live")
                await prov.start()
                if revision != self._session_revision:
                    await self._stop_session_locked()
                    await self.broadcast_ui({"type": "session", "active": False})
                    return
                if not wait_for_answer and ai_speak_first:
                    await prov.send_text_nudge("电话刚刚接通，现在请立刻自然地开口说你的第一句开场白。")
            except BaseException as exc:
                await self._stop_session_locked(failed=not isinstance(exc, asyncio.CancelledError))
                await self.broadcast_ui({"type": "session", "active": False})
                raise
            self.registry.set_ready(session.session_id)
            await self.broadcast_ui(
                {"type": "session", "active": True, "provider": cfg.provider, "model": cfg.model}
            )

    async def _stop_session_locked(self, *, failed: bool = False) -> None:
        session = self.registry.active
        if session is not None:
            self.registry.begin_stop(session.session_id)
        provider = self.provider
        self.provider = None
        self.active_cfg = None
        self._provider_needs_reconnect = False
        self._reset_answer_detector()
        try:
            try:
                await self._set_call_state("idle")
            finally:
                if provider:
                    await provider.stop()
        except BaseException:
            failed = True
            raise
        finally:
            if session is not None:
                self.registry.finish(session.session_id, failed=failed)

    async def stop_session(self) -> None:
        self._call_generation += 1
        self._session_revision += 1
        async with self._lock:
            await self._stop_session_locked()
            await self.broadcast_ui({"type": "session", "active": False})
            await self.broadcast_ui({"type": "status", "message": "AI session stopped"})


hub = CallHub()


@app.get("/favicon.ico")
async def favicon() -> Response:
    return Response(status_code=204)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/api/defaults")
async def defaults() -> Dict[str, Any]:
    return {
        "gemini_configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
        "openai_configured": bool(os.getenv("OPENAI_API_KEY", "").strip()),
        "gemini_model": os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live"),
        "gemini_voice": os.getenv("GEMINI_VOICE", "Puck"),
        "openai_model": os.getenv("OPENAI_REALTIME_MODEL", "gpt-realtime-2.1"),
        "openai_voice": os.getenv("OPENAI_VOICE", "marin"),
        "device": hub.active_device_status(),
        "active_endpoint_id": hub.active_endpoint_id,
        "endpoints": hub.endpoints_snapshot(),
        "session_active": hub.provider is not None,
        "call_state": hub.call_state,
        "gate_mode": hub.gate_mode,
    }


@app.get("/api/metrics")
async def metrics() -> Dict[str, Any]:
    return {
        "run_id": hub.telemetry.run_id,
        "log_file": hub.telemetry.jsonl_path.name,
        "latest_window": hub.telemetry.latest_window,
        "disconnects": hub.telemetry.disconnect_history[-20:],
        "endpoints": hub.endpoints_snapshot(),
        "udp_peers": {k: f"{v[0]}:{v[1]}" for k, v in hub.udp_peers.items()},
        "udp_rx_lost": hub.udp_rx_lost,
        "pacer_queue_ms": round(len(hub._out_buf) / 32.0, 1),
    }


@app.websocket("/ws/device")
async def ws_device(
    ws: WebSocket,
    token: str = Query(default=""),
    id: str = Query(default="sticks3"),
) -> None:
    expected = os.getenv("GATEWAY_TOKEN", "").strip()
    if expected and token != expected:
        await ws.close(code=4401, reason="Invalid token")
        return

    await ws.accept()
    hub._ensure_pacer()
    ep_id = hub.register_endpoint(ws, id)
    client_host = ws.client.host if ws.client else "unknown"
    hub.telemetry.on_endpoint_connect(ep_id, client_host, hub.active_endpoint_id)
    logger.info("Audio endpoint connected: %s (active=%s)", ep_id, hub.active_endpoint_id)
    await hub.broadcast_devices()

    close_code: Optional[int] = None
    close_reason = ""
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                close_code = msg.get("code")
                close_reason = str(msg.get("reason") or "")
                break
            if hub.endpoints.get(ep_id) is not None and hub.endpoints[ep_id].ws is not ws:
                break
            if "bytes" in msg and msg["bytes"]:
                raw = msg["bytes"]
                if raw[0] == WS_FRAME_UPLINK_CALLER and 1 < len(raw) <= MAX_WS_PAYLOAD and len(raw) % 2 == 1:
                    pcm = raw[1:]
                    hub.telemetry.on_uplink_frame(ep_id, pcm, pcm16_rms(pcm))
                    if ep_id == hub.active_endpoint_id:
                        await hub.forward_uplink(pcm)
            elif "text" in msg and msg["text"]:
                try:
                    data = json_object(msg["text"])
                except (ValueError, RecursionError):
                    continue
                if data.get("type") == "status":
                    await hub.handle_heartbeat(ep_id, data)
    except WebSocketDisconnect as exc:
        close_code = exc.code
        close_reason = str(getattr(exc, "reason", "") or "")
    except Exception as exc:
        close_reason = f"exception:{exc}"
    finally:
        if hub.unregister_endpoint(ep_id, ws):
            hub.telemetry.on_endpoint_disconnect(ep_id, close_code, close_reason)
            logger.info("Audio endpoint disconnected: %s (active=%s)", ep_id, hub.active_endpoint_id)
            await hub.broadcast_devices()
        else:
            logger.info("Superseded audio endpoint socket closed: %s", ep_id)


@app.websocket("/ws/ui")
async def ws_ui(ws: WebSocket) -> None:
    await ws.accept()
    await ws.send_text(
        json.dumps(
            {
                "type": "init",
                "device": hub.active_device_status(),
                "active_id": hub.active_endpoint_id,
                "endpoints": hub.endpoints_snapshot(),
                "session_active": hub.provider is not None,
                "call_state": hub.call_state,
                "gate_mode": hub.gate_mode,
                "provider_sleeping": hub._provider_needs_reconnect,
            }
        )
    )
    hub.register_ui(ws)
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if "bytes" in msg and msg["bytes"]:
                raw = msg["bytes"]
                if raw[0] == WS_FRAME_UPLINK_CALLER and 1 < len(raw) <= MAX_WS_PAYLOAD and len(raw) % 2 == 1:
                    await hub.forward_uplink(raw[1:])
            elif "text" in msg and msg["text"]:
                try:
                    data = json_object(msg["text"])
                    validate_command(data)
                    cmd = data["cmd"]
                    if cmd == "start":
                        cfg = SessionConfig(
                            provider=data["provider"],
                            model=data["model"],
                            voice=data.get("voice", ""),
                            system_prompt=data.get("system_prompt", ""),
                            language=data.get("language", "zh"),
                        )
                        await hub.start_session(
                            cfg,
                            wait_for_answer=bool(data.get("wait_for_answer", True)),
                            ai_speak_first=bool(data.get("ai_speak_first", False)),
                            gate_mode=data.get("gate_mode", "auto_smart"),
                        )
                    elif cmd == "stop":
                        await hub.stop_session()
                    elif cmd == "call_answered":
                        await hub.activate_call("manual")
                    elif cmd == "arm_call":
                        await hub.arm_call()
                    elif cmd == "select_endpoint":
                        await hub.set_active_endpoint(str(data.get("id", "")))
                    elif cmd == "test_tone":
                        await hub.inject_test_tone()
                    elif cmd == "monitor":
                        if data.get("enabled"):
                            hub.monitor_clients.add(ws)
                        else:
                            hub.monitor_clients.discard(ws)
                    elif cmd == "interrupt":
                        if hub.provider:
                            await hub.provider.cancel_response()
                        await hub.send_flush()
                    elif cmd == "nudge" and hub.provider:
                        txt = str(data.get("text", "")).strip()
                        if txt:
                            await hub.provider.send_text_nudge(txt)
                            await hub.broadcast_ui(
                                {"type": "transcript", "role": "owner", "text": txt, "final": True}
                            )
                    elif cmd == "dtmf":
                        await hub.inject_dtmf(str(data.get("digits", "")))
                    elif cmd == "hook":
                        await hub.send_hook(str(data.get("action", "pulse")))
                except Exception as exc:
                    message = str(exc)
                    for name in ("GEMINI_API_KEY", "OPENAI_API_KEY", "GATEWAY_TOKEN"):
                        secret = os.getenv(name, "").strip()
                        if secret:
                            message = message.replace(secret, "[redacted]")
                    await ws.send_text(json.dumps({"type": "status", "message": f"Error: {message}"}))
    except WebSocketDisconnect:
        pass
    finally:
        task = hub._ui_audio_tasks.get(ws)
        hub.unregister_ui(ws)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("GATEWAY_HOST", "0.0.0.0")
    port = int(os.getenv("GATEWAY_PORT", "8765"))
    uvicorn.run(
        "server:app",
        host=host,
        port=port,
        reload=False,
        ws_ping_interval=None,
        ws_ping_timeout=None,
    )
