"""Audio Use Voice Gateway (FastAPI + WebSocket + UDP).

Core hub orchestrating:
  - Native desktop endpoints : macOS CoreAudio Process Tap / Windows WASAPI Loopback
  - /ws/device + UDP (port+1): Optional remote/USB hardware endpoints (audio-use-esp32 compatible)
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
import re
import signal
import socket
import subprocess
import threading
from contextlib import ExitStack, asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, AsyncIterator, Callable, Dict, List, Literal, Optional, Set
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response

from audio_dsp import CallAnswerDetector, UplinkAGC, generate_dtmf, pcm16_rms
from call_gate import CallGateMixin, opening_nudge_text
from command_queue import CommandQueue
from desktop_control import (
    desktop_doctor, desktop_operation, enrich_desktop_targets, process_capture_error,
    start_desktop_endpoint, system_input_manager, validate_desktop_start,
)
from endpoints import AudioEndpoint, EndpointConnAdapter
from endpoints.base import FlushStatus
from endpoints.macos_capture import MacOSCaptureEndpoint
from endpoints.native_desktop import (
    DESKTOP_PRESETS, DesktopTarget, NativeDesktopEndpoint, create_platform_endpoint,
    list_platform_targets as platform_targets,
)
from endpoints.windows_capture import ProcessCaptureUnavailable
from events import CommandKind, CommandReceipt, CommandStatus, TranscriptUpdate
from pacer import (
    DtmfSegment, PlaybackProgress, PlaybackTracker, discard_downlink, finish_dtmf, flush_downlink,
    run_downlink_pacer,
)
# Keep wire constants re-exported here for existing embedders and regression tests.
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
from providers.base import AudioStream, Nudge, NudgeScope, NudgeScopeError
from providers import (
    GeminiLiveProvider,
    LiveCallbacks,
    LiveProvider,
    OpenAIRealtimeProvider,
    SessionConfig,
    registry,
)
from session_registry import SessionConflictError, SessionRegistry, SessionSnapshot
from settings_store import key_status, load_gateway_env, public_settings, save_settings, test_connection, validate_input
from telemetry import CallTelemetry
from udp_transport import UdpAudioProtocol as _UdpAudioProtocol

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
load_gateway_env(ENV_PATH)

# Late-bound factories at the composition root preserve adapter injection for embedders.
for provider_id, factory, model_env, voice_env in (
    ("gemini", lambda *args: GeminiLiveProvider(*args), "GEMINI_LIVE_MODEL", "GEMINI_VOICE"),
    ("openai", lambda *args: OpenAIRealtimeProvider(*args), "OPENAI_REALTIME_MODEL", "OPENAI_VOICE"),
):
    spec = registry.get_provider(provider_id)
    registry.register_provider(replace(
        spec, factory=factory, default_model=os.getenv(model_env, spec.default_model),
        default_voice=os.getenv(voice_env, spec.default_voice),
    ), replace=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("audiouse.gateway")
UiAudio = bytes | tuple[bytes, Callable[[], None]]
_stop_flush: ContextVar[asyncio.Future[FlushStatus] | None] = ContextVar("stop_flush", default=None)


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
    hub._native_closing = False
    logger.info("UDP 20ms audio transport listening on %s:%d", host, udp_port)
    try:
        yield
    finally:
        # Stop ingress first; cleanup must also run if provider.stop fails.
        transport.close()
        protocol._consumer.cancel()
        try:
            try:
                await hub.stop_session()
            finally:
                await hub.stop_native_endpoints()
                system_input_manager.restore_if_borrowed()
        finally:
            tasks = [protocol._consumer]
            for task in (hub._pacer_task, hub._metrics_task, hub._ui_telemetry_task, *hub._ui_audio_tasks.values()):
                if task:
                    task.cancel()
                    tasks.append(task)
            if hub._udp_flush_handle:
                hub._udp_flush_handle.cancel()
                hub._udp_flush_handle = None
                if hub._udp_flush_result is not None and not hub._udp_flush_result.done():
                    hub._udp_flush_result.set_result(False)
            await asyncio.gather(*tasks, return_exceptions=True)
            hub._pacer_task = hub._metrics_task = None
            hub._ui_audio_tasks.clear()
            hub._ui_audio_queues.clear()
            hub._ui_send_locks.clear()
            hub.ui_clients.clear()
            hub._ui_telemetry_task = None
            hub.telemetry.live_enabled = False
            hub.monitor_clients.clear()
            hub.udp_transport = None
            hub.telemetry.close()


app = FastAPI(title="Audio Use Voice Gateway", lifespan=lifespan)
app.add_exception_handler(ProcessCaptureUnavailable, process_capture_error)


_DEFAULT_TARGET_LEAD_MS = TARGET_LEAD_MS
_DESKTOP_TARGET_LEAD_MS = 90.0


class CallHub(CallGateMixin):
    def __init__(self) -> None:
        self.endpoints: Dict[str, EndpointConn] = {}
        self._desktop_endpoints: set[str] = set()
        self._audio_endpoints: Dict[str, AudioEndpoint] = {}
        self._native_endpoints: dict[str, NativeDesktopEndpoint] = {}
        self._native_lock = asyncio.Lock()
        self._native_closing = False
        self._bound_endpoint_id: str | None = None
        self.registry = SessionRegistry()
        self._commands: dict[str, CommandQueue] = {}
        self._nudge_submitted_at: dict[str, dict[str, float]] = {}
        self._pending_session_starts = 0
        self.active_endpoint_id: Optional[str] = None
        self.preferred_endpoint_id: Optional[str] = None
        self.ui_clients: Set[WebSocket] = set()
        self._ui_telemetry_task: asyncio.Task[None] | None = None
        self._ui_audio_queues: Dict[WebSocket, asyncio.Queue[UiAudio]] = {}
        self._ui_audio_tasks: Dict[WebSocket, asyncio.Task[None]] = {}
        self._ui_send_locks: dict[WebSocket, asyncio.Lock] = {}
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
        self.stream_epoch = 0
        self._out_epoch = 0
        self._playback = PlaybackTracker()
        self._flushing = 0
        self._dtmf: DtmfSegment | None = None
        self._dtmf_preempted = False
        self._endpoint_send_lock = asyncio.Lock()
        self._out_last_audio_at: Optional[float] = None
        self._last_downlink_sent_at: Optional[float] = None
        self._udp_flush_handle: Optional[asyncio.TimerHandle] = None
        self._udp_flush_result: asyncio.Future[bool] | None = None
        self._lock = asyncio.Lock()
        self.udp_transport: Optional[asyncio.DatagramTransport] = None
        self.udp_peers: Dict[str, tuple[str, int]] = {}
        self._udp_tx_seq = 0
        self._udp_rx_last_seq: Dict[str, int] = {}
        self.udp_rx_lost = 0
        self.bypass_uplink_agc: bool = False
        try:
            self.uplink_agc = UplinkAGC(
                target_rms=3200.0, noise_gate_rms=55.0, max_gain=4.0,
                echo_floor_rms=float(os.getenv("UPLINK_ECHO_FLOOR_RMS", "900.0")),
                echo_pass_rms=float(os.getenv("UPLINK_ECHO_PASS_RMS", "1300.0")),
            )
        except ValueError:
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

    @property
    def active_native_endpoint(self) -> NativeDesktopEndpoint | None:
        return self._native_endpoints.get(self.active_endpoint_id or "")

    async def start_native_endpoint(
        self, target: DesktopTarget | str | int, *, playback: str | int | None = None,
    ) -> NativeDesktopEndpoint:
        async def on_pcm(pcm: bytes) -> None:
            if self.active_native_endpoint is endpoint:
                self.telemetry.on_uplink_frame(endpoint.endpoint_id, pcm, pcm16_rms(pcm))
                await self.forward_uplink(pcm)

        # This legacy method remains the macOS lifecycle/monkeypatch hook.
        endpoint = create_platform_endpoint(
            target, on_pcm=on_pcm, playback=playback,
            is_windows=lambda: False, macos_factory=MacOSCaptureEndpoint,
        )
        await self.register_native_endpoint(endpoint)
        return endpoint

    async def register_native_endpoint(self, endpoint: NativeDesktopEndpoint) -> None:
        async with self._native_lock:
            if self._native_closing:
                raise RuntimeError("Gateway is shutting down")
            ep_id = endpoint.endpoint_id
            if ep_id in self._audio_endpoints:
                raise ValueError("Endpoint ID already registered")
            await endpoint.start()
            if ep_id in self._audio_endpoints:
                await endpoint.stop()
                raise ValueError("Endpoint ID already registered")

            def reset_uplink() -> None:
                if self.active_native_endpoint is endpoint:
                    self._call_generation += 1
                    self._reset_answer_detector()

            endpoint.on_capture_reset = reset_uplink
            self._audio_endpoints[ep_id] = self._native_endpoints[ep_id] = endpoint
            self._desktop_endpoints.add(ep_id)
            if self.active_endpoint_id is None:
                discard_downlink(self)
                self._select_endpoint(ep_id)
            self.telemetry.on_endpoint_connect(ep_id, "local", self.active_endpoint_id)
        await self.broadcast_devices()

    async def unregister_native_endpoint(self, ep_id: str) -> bool:
        async with self._native_lock:
            endpoint = self._native_endpoints.pop(ep_id, None)
            if endpoint is None:
                return False
            del self._audio_endpoints[ep_id]
            endpoint.on_capture_reset = None
            self._desktop_endpoints.discard(ep_id)
            if self.preferred_endpoint_id == ep_id:
                self.preferred_endpoint_id = None
            if self.active_endpoint_id == ep_id:
                discard_downlink(self)
                self._select_endpoint(self._bound_endpoint_id or next(iter(self._audio_endpoints), None))
            try:
                await endpoint.stop()
            finally:
                self.telemetry.on_endpoint_disconnect(ep_id, None, "native endpoint stopped")
        await self.broadcast_devices()
        return True

    async def stop_native_endpoints(self) -> None:
        self._native_closing = True
        async with self._native_lock:
            ids = tuple(self._native_endpoints)
        results = await asyncio.gather(*(self.unregister_native_endpoint(ep_id) for ep_id in ids),
                                       return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                logger.error("Native endpoint shutdown failed", exc_info=result)

    def _select_endpoint(self, ep_id: str | None) -> None:
        self.active_endpoint_id = ep_id
        self._call_generation += 1
        finish_dtmf(self)
        self._reset_answer_detector()
        self._hardware_was_active = False
        self._hardware_idle_since = None

    def endpoints_snapshot(self) -> List[Dict[str, Any]]:
        items = []
        for ep_id, ep in self.endpoints.items():
            st = dict(ep.status)
            st["id"] = ep_id
            st["active"] = (ep_id == self.active_endpoint_id)
            items.append(st)
        items.extend({**ep.snapshot(), "active": ep_id == self.active_endpoint_id}
                     for ep_id, ep in self._native_endpoints.items())
        return items

    def active_device_status(self) -> Dict[str, Any]:
        native = self.active_native_endpoint
        if native is not None:
            return native.snapshot()
        ep = self.active_endpoint
        if not ep:
            return {"connected": False}
        st = dict(ep.status)
        st["id"] = ep.endpoint_id
        st["connected"] = True
        return st

    def register_endpoint(self, ws: WebSocket, requested_id: str, kind: str = "") -> str:
        old_active = self.active_audio_endpoint
        ep_id = requested_id.strip() or "device"
        if ep_id in self._native_endpoints:
            ep_id = f"ws-{uuid4().hex}"
        connection = EndpointConn(endpoint_id=ep_id, ws=ws, status={"connected": True, "board": ep_id})
        self.endpoints[ep_id] = connection
        if kind == "desktop":
            self._desktop_endpoints.add(ep_id)
        else:
            self._desktop_endpoints.discard(ep_id)
        self._audio_endpoints[ep_id] = EndpointConnAdapter(connection, send_timeout=WS_SEND_TIMEOUT)
        if self._bound_endpoint_id is None and (
            self.preferred_endpoint_id == ep_id
            or self.active_endpoint_id not in self._audio_endpoints
            or (self.preferred_endpoint_id is None and ep_id == "sticks3" and not self.active_native_endpoint)
        ):
            self.active_endpoint_id = ep_id
        if old_active is not self.active_audio_endpoint:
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
        self._desktop_endpoints.discard(ep_id)
        self._audio_endpoints.pop(ep_id, None)
        self.udp_peers.pop(ep_id, None)
        self._udp_rx_last_seq.pop(ep_id, None)
        if self.active_endpoint_id == ep_id:
            self._select_endpoint(self._bound_endpoint_id or next(iter(self._audio_endpoints), None))
        return True

    async def set_active_endpoint(self, ep_id: str) -> bool:
        if ep_id not in self._audio_endpoints or self._bound_endpoint_id not in (None, ep_id):
            return False
        self.preferred_endpoint_id = ep_id
        if self.active_endpoint_id != ep_id:
            await self.send_flush()
            if ep_id not in self._audio_endpoints or self._bound_endpoint_id not in (None, ep_id):
                return False
            self._select_endpoint(ep_id)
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

    async def _ui_telemetry_loop(self) -> None:
        while self.ui_clients:
            await asyncio.sleep(1.0)
            if self.ui_clients:
                endpoint = self.active_audio_endpoint
                await self.broadcast_ui({
                    "type": "telemetry", **self.telemetry.live_snapshot(),
                    "pacer_queue_ms": round(len(self._out_buf) / 32.0, 1),
                    "active_endpoint_id": self.active_endpoint_id,
                    "active_endpoint_type": ("desktop_native" if self.active_native_endpoint else
                                             "desktop" if self.active_endpoint_id in self._desktop_endpoints else
                                             "hardware" if endpoint else "browser"),
                })

    def register_ui(self, ws: WebSocket) -> None:
        if not self.ui_clients:
            self.telemetry.start_live()
            self._ui_telemetry_task = asyncio.create_task(self._ui_telemetry_loop())
        self.ui_clients.add(ws)
        if ws not in self._ui_audio_queues:
            queue: asyncio.Queue[UiAudio] = asyncio.Queue(maxsize=UI_AUDIO_QUEUE_SIZE)
            self._ui_audio_queues[ws] = queue
            self._ui_send_locks[ws] = asyncio.Lock()
            self._ui_audio_tasks[ws] = asyncio.create_task(self._ui_audio_sender(ws, queue))

    def unregister_ui(self, ws: WebSocket) -> None:
        self.ui_clients.discard(ws)
        if not self.ui_clients:
            self.telemetry.live_enabled = False
            task, self._ui_telemetry_task = self._ui_telemetry_task, None
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        self.monitor_clients.discard(ws)
        self._ui_audio_queues.pop(ws, None)
        self._ui_send_locks.pop(ws, None)
        task = self._ui_audio_tasks.pop(ws, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _ui_audio_sender(self, ws: WebSocket, queue: asyncio.Queue[UiAudio]) -> None:
        lock = self._ui_send_locks[ws]
        try:
            while True:
                item = await queue.get()
                packet, on_sent = item if isinstance(item, tuple) else (item, None)
                generation = self._pacer_gen
                async with lock:
                    if generation == self._pacer_gen and self._out_epoch == self.stream_epoch:
                        await ws.send_bytes(packet)
                        if on_sent is not None and generation == self._pacer_gen and self._out_epoch == self.stream_epoch:
                            on_sent()
        except Exception:
            self.unregister_ui(ws)

    async def _send_ordered_ui(
        self, ws: WebSocket, lock: asyncio.Lock, payload: str | bytes, segment: DtmfSegment | None = None,
    ) -> bool:
        async def send() -> bool:
            async with lock:
                if ws not in self.ui_clients or (segment is not None and self._dtmf is not segment):
                    return False
                if isinstance(payload, bytes):
                    await ws.send_bytes(payload)
                else:
                    await ws.send_text(payload)
                return True
        try:
            return await asyncio.wait_for(send(), WS_SEND_TIMEOUT)
        except Exception:
            self.unregister_ui(ws)
            return False

    async def _flush_ui_audio(self) -> tuple[bool, bool]:
        message = json.dumps({"type": "flush"})
        results = await asyncio.gather(
            *(self._send_ordered_ui(ws, lock, message) for ws, lock in self._ui_send_locks.items())
        )
        return bool(results), all(results)

    async def _send_ui_dtmf(self, packet: bytes) -> bool:
        segment = self._dtmf
        if segment is not None and segment.offset == 0:
            for queue in self._ui_audio_queues.values():
                while not queue.empty():
                    queue.get_nowait()

        results = await asyncio.gather(
            *(self._send_ordered_ui(ws, lock, packet, segment) for ws, lock in self._ui_send_locks.items())
        )
        return bool(results) and all(results)

    def _enqueue_ui_audio(self, packet: bytes, *, on_sent: Callable[[], None] | None = None) -> None:
        """UI monitoring is best effort and must never backpressure the UDP pacer."""
        def first_send() -> None:
            nonlocal on_sent
            if on_sent is not None:
                callback, on_sent = on_sent, None
                callback()

        item = (packet, first_send) if on_sent is not None else packet
        for ws in list(self.ui_clients):
            self.register_ui(ws)
            queue = self._ui_audio_queues[ws]
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(item)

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

    def _target_lead_ms(self) -> float:
        # Preserve an explicit override of the server module's pacer target.
        if TARGET_LEAD_MS is _DEFAULT_TARGET_LEAD_MS and self.active_endpoint_id in self._desktop_endpoints:
            return _DESKTOP_TARGET_LEAD_MS
        return TARGET_LEAD_MS

    async def _downlink_pacer_loop(self) -> None:
        await run_downlink_pacer(
            self,
            get_target_lead_ms=self._target_lead_ms,
            get_burst_step_s=lambda: BURST_STEP_S,
            get_tail_idle_s=lambda: TAIL_IDLE_S,
        )

    async def broadcast_audio_downlink(
        self, pcm16: bytes, *, stream_epoch: int | None = None, stream: AudioStream | None = None,
    ) -> None:
        """Enqueue 16kHz PCM16 for paced 20ms streaming to active endpoint & UI clients."""
        if (not pcm16 or self.call_state == "armed" or self._out_epoch != self.stream_epoch
                or (self._bound_endpoint_id is not None and self.active_audio_endpoint is None)
                or (stream_epoch is not None and stream_epoch != self.stream_epoch)
                or (stream is not None and stream.stream_epoch != self.stream_epoch)):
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
        self._playback.enqueue(len(accepted), stream)
        self._out_last_audio_at = asyncio.get_running_loop().time()
        self.telemetry.on_ai_audio_enqueued(accepted, len(self._out_buf))
        assert self._out_event is not None
        self._out_event.set()

    async def send_flush(self) -> None:
        stop_flush = _stop_flush.get()
        result = await flush_downlink(self, wait_for_repeat=stop_flush is not None)
        if stop_flush is not None and not stop_flush.done():
            stop_flush.set_result(result)

    def playback_progress(self, stream: AudioStream | None = None) -> PlaybackProgress | None:
        return self._playback.snapshot(stream)

    def _advance_stream_epoch(self) -> None:
        self.stream_epoch += 1
        finish_dtmf(self)

    async def send_hook(self, action: str, *, endpoint_id: str | None = None) -> str:
        ep = self.active_endpoint if endpoint_id is None else self.endpoints.get(endpoint_id)
        if not ep:
            return "no_device_connected"
        if action not in VALID_HOOK_ACTIONS:
            raise ValueError("Unsupported hook action")
        await asyncio.wait_for(ep.ws.send_text(json.dumps({"type": "hook", "action": action})), WS_SEND_TIMEOUT)
        if endpoint_id is None:
            await self.broadcast_ui({"type": "status", "message": f"Sent USB HID hook ({ep.endpoint_id}): {action}"})
        return f"hook_{action}_sent"

    def _start_dtmf(self, pcm: bytes) -> asyncio.Future[CommandStatus]:
        self._ensure_pacer()
        result = asyncio.get_running_loop().create_future()
        if (self._dtmf is not None or self._out_epoch != self.stream_epoch or self.call_state == "armed"
                or (self._bound_endpoint_id is not None and self.active_audio_endpoint is None)
                or (self.active_native_endpoint and not self.active_native_endpoint.capabilities.dtmf_inband)):
            result.set_result("accepted")
            return result
        self._dtmf = DtmfSegment(pcm, self.stream_epoch, self.active_endpoint, self.active_endpoint_id, result)
        assert self._out_event is not None
        self._out_event.set()
        return result

    async def inject_dtmf(self, digits: str, *, wait: bool = True) -> str:
        pcm = generate_dtmf(digits, sample_rate=16000)
        if not any(pcm):
            return "invalid_dtmf_digits"
        await self.broadcast_ui({"type": "status", "message": f"Injecting DTMF tones: {digits}"})
        session = self.registry.active
        if session is None:
            result = self._start_dtmf(pcm)
        elif not wait:
            asyncio.create_task(self.submit_dtmf(session.session_id, uuid4().hex, digits))
            return f"dtmf_{digits}_queued"
        else:
            receipt = await self.submit_dtmf(session.session_id, uuid4().hex, digits)
            return f"dtmf_{digits}_{'sent' if receipt.status == 'forwarded' else receipt.status}"
        if not wait:
            return f"dtmf_{digits}_queued"
        status = await asyncio.shield(result)
        return f"dtmf_{digits}_{'sent' if status == 'forwarded' else status}"

    async def inject_test_tone(self) -> str:
        ep = self.active_endpoint
        pcm = generate_test_tone_16k(freq_hz=440.0, duration_s=3.0)
        target = ep.endpoint_id if ep else "browser-only"
        await self.broadcast_ui({"type": "status", "message": f"Injecting 3s clean 440Hz test tone -> {target}"})
        await self.broadcast_audio_downlink(pcm)
        return "test_tone_sent"

    async def _submit_command(
        self, session_id: str, request_id: str, command: CommandKind, params: dict[str, Any],
        *, preempt_dtmf: bool = False,
    ) -> CommandReceipt:
        queue = self._commands[session_id]
        session = self.registry.active
        if not preempt_dtmf or session is None or session.session_id != session_id:
            return await queue.submit(request_id, command, params)
        submission = asyncio.create_task(queue.submit(request_id, command, params))
        # Admission runs before the queue awaits the receipt. Conflicts raise
        # at admission, before an unrelated request can cut the running tones.
        def preempt() -> None:
            active = self.registry.active
            if (self._dtmf is not None and not submission.done()
                    and active is not None and active.session_id == session_id):
                self._dtmf_preempted = True
                finish_dtmf(self)

        asyncio.get_running_loop().call_soon(preempt)
        return await asyncio.shield(submission)

    async def submit_nudge(
        self, session_id: str, request_id: str, text: str, *,
        timing: Literal["now", "next_turn"] = "now",
        scope: NudgeScope | None = None, ttl_ms: int = 10_000,
    ) -> CommandReceipt:
        if (not isinstance(request_id, str) or not request_id.strip()
                or not isinstance(text, str) or not text.strip()
                or timing not in ("now", "next_turn") or type(ttl_ms) is not int or ttl_ms <= 0):
            raise ValueError("Nudge requires request_id, text, valid timing, and a positive integer ttl_ms")
        session = self.registry.get(session_id)
        capabilities = registry.get_provider(session.provider).capabilities
        supported = capabilities.supported_nudge_scopes if capabilities.supports_nudge else ()
        if not supported or (scope is not None and scope not in supported):
            raise NudgeScopeError(scope or "session", supported)
        self._nudge_submitted_at[session_id].setdefault(request_id, asyncio.get_running_loop().time())
        return await self._submit_command(session_id, request_id, "nudge", {
            "request_id": request_id, "text": text, "timing": timing,
            "scope": scope, "ttl_ms": ttl_ms,
        }, preempt_dtmf=timing == "now")

    async def submit_dtmf(self, session_id: str, request_id: str, digits: str) -> CommandReceipt:
        if not isinstance(digits, str) or len(digits) > 64 or not any(c.upper() in "0123456789*#ABCD" for c in digits):
            raise ValueError("Expected at most 64 DTMF characters with at least one tone")
        return await self._submit_command(session_id, request_id, "dtmf", {"digits": digits})

    async def submit_stop(self, session_id: str, request_id: str) -> CommandReceipt:
        return await self._submit_command(session_id, request_id, "stop", {}, preempt_dtmf=True)

    async def submit_interrupt(self, session_id: str, request_id: str) -> CommandReceipt:
        return await self._submit_command(session_id, request_id, "interrupt", {}, preempt_dtmf=True)

    async def _execute_command(
        self, session_id: str, command: CommandKind, params: dict[str, Any],
    ) -> CommandStatus:
        session = self.registry.active
        if session is None or session.session_id != session_id:
            return "accepted"
        if command == "stop":
            result = asyncio.get_running_loop().create_future()
            token = _stop_flush.set(result)
            try:
                await self.stop_session(session_id=session_id)
            finally:
                _stop_flush.reset(token)
            return result.result() if result.done() else "accepted"
        if command == "dtmf":
            if self.call_state != "live":
                return "accepted"
            pcm = generate_dtmf(params["digits"], sample_rate=16000)
            return await asyncio.shield(self._start_dtmf(pcm))
        provider = self.provider
        if provider is None or session.state != "ready" or self._provider_needs_reconnect:
            return "accepted"
        if command == "interrupt":
            return await self._cut_output(provider)

        request_id = params["request_id"]
        start = self._nudge_submitted_at[session_id][request_id]
        scopes = registry.get_provider(session.provider).capabilities.supported_nudge_scopes
        nudge = Nudge(
            request_id, params["text"],
            params["scope"] or ("next_turn" if "next_turn" in scopes else "session"),
            start + params["ttl_ms"] / 1000,
        )
        if params["timing"] == "next_turn":
            return await provider.defer_nudge(nudge)
        return await self._cut_output(provider, nudge)

    async def _cut_output(self, provider: LiveProvider, nudge: Nudge | None = None) -> CommandStatus:
        self._advance_stream_epoch()
        epoch = self.stream_epoch
        audio = provider.output_audio
        provider.begin_output_cut(epoch)
        progress = self.playback_progress(audio.stream) if audio is not None else None
        flushed: FlushStatus = "outcome_unknown"
        try:
            try:
                cancelled = await provider.cancel_output()
            finally:
                if self.provider is provider and self.stream_epoch == epoch:
                    flushed = await flush_downlink(self)
            if self.provider is not provider or self.stream_epoch != epoch:
                return "outcome_unknown"
            reconciled = await provider.reconcile_output(audio, progress.estimated_played_ms if progress else None)
            if self.provider is not provider or self.stream_epoch != epoch:
                return "outcome_unknown"
            injected = nudge is None or await provider.apply_nudge(nudge)
            return flushed if cancelled and reconciled and injected else "outcome_unknown"
        finally:
            provider.end_output_cut()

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
        wait_for_answer: bool | None = None,
        ai_speak_first: bool = False,
        gate_mode: Literal["auto_smart", "manual", "auto_mic"] = "auto_smart",
        *,
        replace_active: bool = True,
        on_reserved: Callable[[SessionSnapshot], None] | None = None,
        endpoint_id: str | None = None,
    ) -> None:
        if gate_mode not in VALID_GATE_MODES:
            raise ValueError(f"Unsupported gate mode: {gate_mode}")
        if wait_for_answer is None:
            wait_for_answer = registry.get_provider(cfg.provider).kind != "desktop_bridge"
        async with self._session_start_lock(replace_active) as revision:
            if revision != self._session_revision:
                return
            if endpoint_id is not None and endpoint_id not in self._audio_endpoints:
                raise KeyError(endpoint_id)
            # A reserved non-replacing start has no previous provider to stop.
            # Admit it before waiting for any endpoint I/O.
            reserve_first = not replace_active and on_reserved is not None
            if reserve_first:
                self._advance_stream_epoch()
                self._provider_needs_reconnect = False
            else:
                await self._stop_session_locked()
            if endpoint_id is not None:
                if endpoint_id not in self._audio_endpoints:
                    raise KeyError(endpoint_id)
                self._bound_endpoint_id = endpoint_id
                self._select_endpoint(endpoint_id)
            session = self.registry.start(cfg.provider, cfg.model)
            transcripts = self.registry.transcripts(session.session_id)
            session_id = session.session_id

            async def handle_command(command: CommandKind, params: dict[str, Any]) -> CommandStatus:
                return await self._execute_command(session_id, command, params)

            self._commands[session_id] = CommandQueue(session_id, handle_command)
            self._nudge_submitted_at[session_id] = {}
            # Match SessionRegistry retention so terminal request IDs can replay.
            for previous in tuple(self._commands):
                try:
                    self.registry.get(previous)
                except KeyError:
                    del self._commands[previous]
                    del self._nudge_submitted_at[previous]
            if on_reserved is not None:
                on_reserved(session)

            async def on_audio(pcm16: bytes) -> None:
                if self.provider is prov and not self._provider_needs_reconnect and self.call_state == "live":
                    await self.broadcast_audio_downlink(pcm16)

            async def on_audio_stream(pcm16: bytes, stream: AudioStream) -> None:
                if self.provider is prov and not self._provider_needs_reconnect and self.call_state == "live":
                    await self.broadcast_audio_downlink(pcm16, stream=stream)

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
                    res = await self.inject_dtmf(str(args.get("digits", "")), wait=False)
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

            def on_nudge_status(request_id: str, status: CommandStatus, detail: str) -> None:
                self.telemetry.on_provider_event("nudge", {
                    "session_id": session_id, "request_id": request_id, "status": status, "detail": detail,
                })

            cbs = LiveCallbacks(
                on_audio_16k=on_audio,
                on_flush=on_flush,
                on_transcript=on_transcript,
                on_tool_call=on_tool,
                on_status=on_status,
                on_disconnect=on_disconnect,
                on_transcript_metadata=on_transcript_metadata,
                on_audio_stream=on_audio_stream,
                on_nudge_status=on_nudge_status,
            )

            try:
                cfg = apply_language_lock(cfg)
                self.uplink_agc.reset()
                self._reset_answer_detector()

                prov = registry.create_provider(cfg, cbs)
            except Exception:
                self.registry.finish(session.session_id, failed=True)
                self._release_endpoint_binding()
                raise

            self.provider = prov
            capabilities = getattr(prov, "CAPABILITIES", LiveProvider.CAPABILITIES)
            self.bypass_uplink_agc = capabilities.bypass_uplink_agc is True and not cfg.options.get("uplink_agc", False)
            prov.stream_epoch = self.stream_epoch
            self.active_cfg = cfg
            self.wait_for_answer = wait_for_answer
            self.ai_speak_first = ai_speak_first
            self.gate_mode = gate_mode
            try:
                if reserve_first and not wait_for_answer:
                    # Arming already flushes. A direct open needs its own flush.
                    await self.send_flush()
                await self._set_call_state("armed" if wait_for_answer else "live")
                await prov.start()
                if revision != self._session_revision:
                    await self._stop_session_locked()
                    await self.broadcast_ui({"type": "session", "active": False})
                    return
                if not wait_for_answer and ai_speak_first and capabilities.supports_nudge:
                    await prov.send_text_nudge(opening_nudge_text(capabilities))
            except BaseException as exc:
                await self._stop_session_locked(failed=not isinstance(exc, asyncio.CancelledError))
                await self.broadcast_ui({"type": "session", "active": False})
                raise
            self.registry.set_ready(session.session_id)
            await self.broadcast_ui(
                {"type": "session", "active": True, "provider": cfg.provider, "model": cfg.model, "voice": cfg.voice}
            )

    async def _stop_session_locked(self, *, failed: bool = False) -> None:
        session = self.registry.active
        if session is not None:
            self.registry.begin_stop(session.session_id)
        provider = self.provider
        self.provider = None
        self.bypass_uplink_agc = False
        self._advance_stream_epoch()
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
            self._release_endpoint_binding()

    def _release_endpoint_binding(self) -> None:
        if self._bound_endpoint_id is not None:
            self._bound_endpoint_id = None
            if self.active_endpoint_id not in self._audio_endpoints:
                self._select_endpoint(next(iter(self._audio_endpoints), None))

    async def stop_session(self, *, session_id: str | None = None) -> None:
        self._call_generation += 1
        self._session_revision += 1
        finish_dtmf(self)
        async with self._lock:
            if session_id is not None:
                active = self.registry.active
                if active is None or active.session_id != session_id:
                    return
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


def desktop_local_allowed(request: Request | None) -> bool:
    if request is None or request.client is None or request.client.host not in ("127.0.0.1", "::1"):
        return False
    hosts = request.headers.getlist("host")
    origins = request.headers.getlist("origin")
    if len(hosts) != 1 or not re.fullmatch(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?", hosts[0]):
        return False
    parsed = urlsplit(f"http://{hosts[0]}")
    try:
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            return False
    except ValueError:
        return False
    return not origins or origins == [f"{request.scope.get('scheme', 'http')}://{hosts[0]}"]


@app.middleware("http")
async def desktop_security(request: Request, call_next):
    # Check before body validation or native work, including unknown desktop routes.
    if request.scope["path"].startswith("/api/desktop/") and not desktop_local_allowed(request):
        return JSONResponse({"detail": "Desktop console requires a same-origin loopback client"}, status_code=403)
    path = request.scope["path"].rstrip("/")
    if path == "/api/console/settings" or path.startswith("/api/console/settings/"):
        if not desktop_local_allowed(request):
            return JSONResponse({"detail": "Voice settings require a same-origin loopback client"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response
    return await call_next(request)


async def _voice_settings_input(request: Request, *, probe: bool) -> dict:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(422, "Expected JSON voice settings")
    try:
        body = await request.json()
    except (ValueError, UnicodeError):
        raise HTTPException(422, "Invalid JSON voice settings") from None
    try:
        return validate_input(body, probe=probe)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@app.get("/api/console/settings")
async def console_settings() -> Dict[str, Any]:
    return public_settings()


@app.post("/api/console/settings")
async def write_console_settings(request: Request) -> Dict[str, Any]:
    body = await _voice_settings_input(request, probe=False)
    try:
        return save_settings(ENV_PATH, body)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        raise HTTPException(500, "Could not safely save voice settings") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@app.post("/api/console/settings/test")
async def probe_console_settings(request: Request) -> Dict[str, Any]:
    return await test_connection(await _voice_settings_input(request, probe=True))


@app.get("/api/providers")
async def providers() -> Dict[str, Any]:
    return {"providers": registry.list_public_providers()}


@app.get("/api/desktop/doctor")
async def desktop_health() -> Dict[str, Any]:
    return await asyncio.to_thread(desktop_doctor)


@app.get("/api/desktop/targets")
async def desktop_targets(preset: str | None = None) -> Dict[str, Any]:
    async def enumerate_targets():
        try:
            targets = await asyncio.to_thread(platform_targets, preset)
        except ValueError:
            raise HTTPException(422, "Unknown desktop target preset") from None
        enriched = await asyncio.to_thread(enrich_desktop_targets, targets)
        return {"targets": enriched, "presets": list(DESKTOP_PRESETS)}

    return await desktop_operation(enumerate_targets())


@app.post("/api/desktop/system-input")
async def desktop_system_input(body: dict[str, Any]) -> Dict[str, Any]:
    mode = body.get("mode")
    if set(body) != {"mode"} or not isinstance(mode, str):
        raise HTTPException(422, "Expected mode 'voice_mic' or 'restore'")
    return await asyncio.to_thread(system_input_manager.set_mode, mode)


@app.post("/api/desktop/start")
async def desktop_start(body: dict[str, Any]) -> Dict[str, Any]:
    if "request_id" in body:
        raise HTTPException(422, "Unexpected desktop parameters")
    _, target, playback, allow = validate_desktop_start(body)
    return await desktop_operation(start_desktop_endpoint(hub, target, playback, allow))


@app.post("/api/desktop/stop")
async def desktop_stop(body: dict[str, Any]) -> Dict[str, Any]:
    endpoint_id = body.get("endpoint_id")
    if set(body) != {"endpoint_id"} or not isinstance(endpoint_id, str) or not endpoint_id.strip():
        raise HTTPException(422, "Expected an endpoint ID")

    async def stop():
        if not await hub.unregister_native_endpoint(endpoint_id):
            raise HTTPException(404, "Native desktop endpoint not found")
        return {"endpoint_id": endpoint_id, "status": "stopped"}

    return await desktop_operation(stop())


@app.get("/api/defaults")
async def defaults(request: Request = None) -> Dict[str, Any]:
    configured = key_status()
    return {
        "providers": registry.list_public_providers(),
        "desktop_local_allowed": desktop_local_allowed(request),
        "gemini_configured": configured["gemini"],
        "openai_configured": configured["openai"],
        "any_voice_ready": any(configured.values()),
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
    kind: str = "",
) -> None:
    expected = os.getenv("GATEWAY_TOKEN", "").strip()
    if expected and token != expected:
        await ws.close(code=4401, reason="Invalid token")
        return

    await ws.accept()
    hub._ensure_pacer()
    ep_id = hub.register_endpoint(ws, id, kind)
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
                "provider": hub.active_cfg.provider if hub.active_cfg else None,
                "model": hub.active_cfg.model if hub.active_cfg else None,
                "voice": hub.active_cfg.voice if hub.active_cfg else None,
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
                if (raw[0] == WS_FRAME_UPLINK_CALLER and 1 < len(raw) <= MAX_WS_PAYLOAD and len(raw) % 2 == 1
                        and hub.active_native_endpoint is None and hub._bound_endpoint_id is None):
                    hub.telemetry.on_uplink_frame("browser", raw[1:], pcm16_rms(raw[1:]))
                    await hub.forward_uplink(raw[1:])
            elif "text" in msg and msg["text"]:
                try:
                    data = json_object(msg["text"])
                    validate_command(data)
                    cmd = data["cmd"]
                    if cmd == "start":
                        cfg = SessionConfig(
                            provider=data["provider"],
                            model=data.get("model", ""),
                            voice=data.get("voice", ""),
                            system_prompt=data.get("system_prompt", ""),
                            language=data.get("language", "zh"),
                            options=data.get("options", {}),
                        )
                        await hub.start_session(
                            cfg,
                            wait_for_answer=data.get("wait_for_answer"),
                            ai_speak_first=bool(data.get("ai_speak_first", False)),
                            gate_mode=data.get("gate_mode", "auto_smart"),
                        )
                    elif cmd == "stop":
                        session = hub.registry.active
                        if session is not None:
                            await hub.submit_stop(session.session_id, uuid4().hex)
                        else:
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
                        session = hub.registry.active
                        if session is not None:
                            await hub.submit_interrupt(session.session_id, uuid4().hex)
                        else:
                            if hub.provider:
                                await hub.provider.cancel_response()
                            await hub.send_flush()
                    elif cmd == "nudge" and hub.provider:
                        txt = str(data.get("text", "")).strip()
                        if txt:
                            session = hub.registry.active
                            if session is not None:
                                await hub.submit_nudge(
                                    session.session_id, uuid4().hex, txt,
                                    timing=data.get("timing", "now"), scope=data.get("scope", "session"),
                                )
                            else:
                                await hub.provider.send_text_nudge(txt)
                            await hub.broadcast_ui(
                                {"type": "transcript", "role": "owner", "text": txt, "final": True}
                            )
                    elif cmd == "dtmf":
                        await hub.inject_dtmf(str(data.get("digits", "")), wait=False)
                    elif cmd == "hook":
                        await hub.send_hook(str(data.get("action", "pulse")))
                except Exception as exc:
                    message = str(exc)
                    for name in {"GATEWAY_TOKEN", *(item.spec.env_key for item in registry.list_providers() if item.spec.env_key)}:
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


class _GatewayServer(uvicorn.Server):
    """Leave process signals to serve_gateway and expose lifespan startup completion."""

    def __init__(self, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.startup_finished = asyncio.Event()

    def capture_signals(self):
        return nullcontext()

    def install_signal_handlers(self) -> None:
        pass

    async def startup(self, sockets=None) -> None:
        try:
            await super().startup(sockets=sockets)
        finally:
            self.startup_finished.set()


def _listen(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    return socket.create_server((host, port), family=family, backlog=2048)


async def serve_gateway(*, shutdown_event: asyncio.Event | None = None) -> None:
    """Serve the LAN and loopback apps with one hub and one asyncio event loop."""
    from agent_api import create_agent_app, resolve_agent_token

    host = os.getenv("GATEWAY_HOST", "0.0.0.0")
    port = int(os.getenv("GATEWAY_PORT", "8765"))
    agent_host = os.getenv("AGENT_API_HOST", "127.0.0.1")
    agent_port = int(os.getenv("AGENT_API_PORT") or port + 2)
    agent_app = create_agent_app(hub, token=resolve_agent_token(), host=agent_host, port=agent_port)
    lan = _GatewayServer(uvicorn.Config(
        app, host=host, port=port, lifespan="on",
        proxy_headers=False,
        ws_ping_interval=None,
        ws_ping_timeout=None,
    ))
    agent = _GatewayServer(uvicorn.Config(
        agent_app, host=agent_host, port=agent_port, lifespan="on",
        access_log=False, proxy_headers=False, timeout_graceful_shutdown=3,
    ))
    stop = shutdown_event if shutdown_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop(signum, frame) -> None:
        loop.call_soon_threadsafe(stop.set)

    async def run(server: _GatewayServer, listener: socket.socket) -> None:
        try:
            await server.serve(sockets=[listener])
        except SystemExit:
            raise RuntimeError("Gateway listener startup failed") from None
        finally:
            # Config loading can fail before Uvicorn reaches startup().
            server.startup_finished.set()
        if not server.started:
            raise RuntimeError("Gateway listener startup failed")

    with ExitStack() as resources:
        # Claim both TCP ports before starting either lifespan.
        lan_socket = resources.enter_context(_listen(host, port))
        agent_socket = resources.enter_context(_listen(
            "127.0.0.1" if agent_host == "localhost" else agent_host, agent_port,
        ))
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(signum, request_stop)
                resources.callback(signal.signal, signum, previous)
        if stop.is_set():
            return
        stop_task = asyncio.create_task(stop.wait())
        lan_task = asyncio.create_task(run(lan, lan_socket))
        lan_startup = asyncio.create_task(lan.startup_finished.wait())
        agent_task = None
        try:
            await asyncio.wait((lan_startup, lan_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
            if lan_task.done():
                await lan_task
            if not stop.is_set():
                if not lan.started:
                    await lan_task
                    raise RuntimeError("LAN listener startup failed")
                agent_task = asyncio.create_task(run(agent, agent_socket))
                done, _ = await asyncio.wait((lan_task, agent_task, stop_task), return_when=asyncio.FIRST_COMPLETED)
                for task in (lan_task, agent_task):
                    if task in done:
                        await task
        finally:
            agent_app.state.close_event_streams()
            if agent_task is not None and not agent_task.done():
                await agent.startup_finished.wait()
                agent.should_exit = True
            try:
                if agent_task is not None:
                    await asyncio.gather(agent_task, return_exceptions=True)
            finally:
                if not lan_task.done():
                    await lan.startup_finished.wait()
                    lan.should_exit = True
                stop_task.cancel()
                lan_startup.cancel()
                await asyncio.gather(lan_task, stop_task, lan_startup, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(serve_gateway())
