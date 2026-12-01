"""Audio Use Voice Gateway (FastAPI + WebSocket).

Bridges:
  - /ws/device  : Multiple audio endpoints (ESP32-S3 StickS3 / Mac & Win desktop virtual
                  audio bridges), 20ms 16kHz PCM16 binary frames, with active endpoint switching
  - /ws/ui      : Browser Control Console (endpoint switcher, live transcripts, whisper nudge,
                  DTMF, test tone, HID hook control, and browser-mic test mode)
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import struct
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Set

from dotenv import load_dotenv
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response

from audio_dsp import CallAnswerDetector, UplinkAGC, generate_dtmf, pcm16_rms
from providers import (
    GeminiLiveProvider,
    LiveCallbacks,
    LiveProvider,
    OpenAIRealtimeProvider,
    SessionConfig,
)
from telemetry import CallTelemetry

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("audiouse.gateway")

WS_FRAME_UPLINK_CALLER = 0x01
WS_FRAME_DOWNLINK_AI = 0x02
CHUNK_FRAME_MS = 20
CHUNK_FRAME_BYTES = CHUNK_FRAME_MS * 32  # 20 ms * 16 kHz * 2 bytes = 640 B (atomic UDP datagram)
TARGET_LEAD_MS = 650.0
BURST_STEP_S = 0.003
TAIL_IDLE_S = 0.060
UI_AUDIO_QUEUE_SIZE = 40
MAX_OUT_BYTES = 30 * 16000 * 2
WS_SEND_TIMEOUT = 1.0
MAX_WS_PAYLOAD = 64 * 1024


def json_object(raw: str) -> Dict[str, Any]:
    if len(raw) > MAX_WS_PAYLOAD:
        raise ValueError("JSON frame too large")
    def invalid_constant(value: str) -> None:
        raise ValueError("Non-finite JSON number")
    def finite_float(value: str) -> float:
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("Non-finite JSON number")
        return result
    data = json.loads(raw, parse_constant=invalid_constant, parse_float=finite_float)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def validate_command(data: Dict[str, Any]) -> None:
    cmd = data.get("cmd")
    if not isinstance(cmd, str) or cmd not in (
        "start", "stop", "call_answered", "arm_call", "select_endpoint",
        "test_tone", "monitor", "interrupt", "nudge", "dtmf", "hook",
    ):
        raise ValueError("Unsupported command")
    for key in ("wait_for_answer", "ai_speak_first", "enabled"):
        if key in data and not isinstance(data[key], bool):
            raise ValueError(f"{key} must be boolean")
    for key in ("provider", "model", "voice", "system_prompt", "language",
                "gate_mode", "id", "text", "digits", "action"):
        if key in data and not isinstance(data[key], str):
            raise ValueError(f"{key} must be a string")
    if cmd == "start":
        if data.get("provider") not in ("gemini", "openai"):
            raise ValueError("Unsupported provider")
        if not data.get("model", "").strip() or len(data["model"]) > 256:
            raise ValueError("Expected a model name of at most 256 characters")
        if data.get("language", "zh") not in ("zh", "en", "auto"):
            raise ValueError("Unsupported language")
        if data.get("gate_mode", "auto_smart") not in ("auto_smart", "manual", "auto_mic"):
            raise ValueError("Unsupported gate mode")
    if cmd == "dtmf" and (len(data.get("digits", "")) > 64 or any(
            ch not in "0123456789ABCDabcd*#," for ch in data.get("digits", ""))):
        raise ValueError("Expected at most 64 DTMF digits")
    if cmd == "hook" and data.get("action") not in ("answer", "hangup", "center", "drop", "pulse", "mute"):
        raise ValueError("Unsupported hook action")

UDP_AUDIO_HDR = struct.Struct("<2sBBI")  # magic(2)='AU', type(1), flags(1), seq(4 LE)
UDP_MAGIC = b"AU"
UDP_TYPE_UPLINK = 0x01
UDP_TYPE_DOWNLINK = 0x02
UDP_TYPE_HELLO = 0x03
UDP_FLAG_FLUSH = 0x01


@asynccontextmanager
async def lifespan(app: FastAPI):
    loop = asyncio.get_running_loop()
    host = os.getenv("GATEWAY_HOST", "0.0.0.0")
    udp_port = int(os.getenv("GATEWAY_PORT", "8765")) + 1
    transport, protocol = await loop.create_datagram_endpoint(
        lambda: UdpAudioProtocol(loop), local_addr=(host, udp_port))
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


def generate_test_tone_16k(freq_hz: float = 440.0, duration_s: float = 3.0, amp: float = 10000.0) -> bytes:
    """Generate a smooth 16kHz mono PCM16 sine wave for non-echo uplink verification."""
    n = int(16000 * duration_s)
    fade = min(400, n // 10)
    out = bytearray(n * 2)
    for i in range(n):
        env = 1.0
        if i < fade:
            env = i / fade
        elif i >= n - fade:
            env = (n - 1 - i) / fade
        sample = int(math.sin(2.0 * math.pi * freq_hz * i / 16000.0) * amp * env)
        struct.pack_into("<h", out, i * 2, sample)
    return bytes(out)


@dataclass
class EndpointConn:
    endpoint_id: str
    ws: WebSocket
    status: Dict[str, Any] = field(default_factory=lambda: {"connected": True})
    previous_mic_active: Optional[bool] = None


class CallHub:
    def __init__(self) -> None:
        self.endpoints: Dict[str, EndpointConn] = {}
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
        # Invalidate audio queued before activation, re-arming, or a session change.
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
        self.endpoints[ep_id] = EndpointConn(endpoint_id=ep_id, ws=ws, status={"connected": True, "board": ep_id})
        if self.preferred_endpoint_id == ep_id:
            self.active_endpoint_id = ep_id
        elif not self.active_endpoint_id or self.active_endpoint_id not in self.endpoints:
            self.active_endpoint_id = ep_id
        elif self.preferred_endpoint_id is None and ep_id == "sticks3":
            # Auto-focus hardware StickS3 when it comes online unless user explicitly pinned another endpoint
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
        """Forward live caller audio (0x01) to UI clients that enabled real-time Mac monitoring."""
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

    def _reset_answer_detector(self) -> None:
        self.answer_detector.reset()
        self._answer_pending.clear()
        self._answer_frame_time = None
        self._auto_answer_generation = None

    async def forward_uplink(
        self, pcm16: bytes, generation: Optional[int] = None,
        timestamp: Optional[float] = None,
    ) -> None:
        """Monitor all audio; detect answers before opening the AI uplink gate."""
        if not pcm16:
            return
        if generation is None:
            generation = self._call_generation
        if timestamp is None:
            timestamp = asyncio.get_running_loop().time()
        await self.broadcast_caller_monitor(pcm16)
        async with self._uplink_lock:
            if not self.provider or generation not in (self._call_generation, self._auto_answer_generation):
                return
            if self.call_state == "live":
                await self._send_live_uplink(pcm16, generation)
                return
            if self.call_state != "armed" or self.gate_mode != "auto_smart":
                return
            ep = self.active_endpoint
            if ep and ep.status.get("mic_active") is False:
                self._reset_answer_detector()
                return
            # Detect on raw audio; AGC must never lift faint noise over the
            # answer threshold. Only confirmed speech is amplified for the AI.
            self._answer_pending.extend(pcm16)
            offset = 0
            while len(self._answer_pending) >= CHUNK_FRAME_BYTES:
                frame = bytes(self._answer_pending[:CHUNK_FRAME_BYTES])
                del self._answer_pending[:CHUNK_FRAME_BYTES]
                frame_time = timestamp + offset * CHUNK_FRAME_MS / 1000
                if self._answer_frame_time is not None:
                    # UDP/WS can deliver several contiguous frames in a burst.
                    frame_time = max(frame_time, self._answer_frame_time + 0.02)
                self._answer_frame_time = frame_time
                offset += 1
                reason = self.answer_detector.process(frame, frame_time)
                if reason:
                    preroll = self.answer_detector.take_preroll()
                    activated = await self.activate_call(reason, generation=generation, preroll=preroll)
                    if activated and self.provider and self.call_state == "live":
                        # Trigger frame was included in preroll. Preserve the
                        # rest of a coalesced WS packet exactly once.
                        tail = bytes(self._answer_pending)
                        self._answer_pending.clear()
                        if tail:
                            await self._send_live_uplink(tail, generation)
                    return

    async def _send_live_uplink(self, pcm16: bytes, generation: int) -> None:
        # Lock order is always uplink -> lifecycle. Lifecycle never waits for
        # the uplink lock, including when a detector activates a sleeping AI.
        async with self._lock:
            if (self.provider and self.call_state == "live"
                    and generation in (self._call_generation, self._auto_answer_generation)):
                await self.provider.send_audio_16k(
                    self.uplink_agc.process(pcm16, ai_playing=self.is_ai_playing()))

    async def handle_heartbeat(self, ep_id: str, data: Dict[str, Any]) -> None:
        for key in ("mic_active", "spk_active", "usb_mounted"):
            if key in data and not isinstance(data[key], bool):
                return
        if any(isinstance(value, (dict, list)) or
               (isinstance(value, str) and len(value) > 1024)
               for value in data.values()):
            return
        ep = self.endpoints.get(ep_id)
        if not ep:
            return
        data = {**data, "connected": True}
        ep.status.update(data)
        previous = ep.previous_mic_active
        if "mic_active" in data:
            ep.previous_mic_active = bool(data["mic_active"])
            if ep_id == self.active_endpoint_id and previous is False and ep.previous_mic_active:
                self._reset_answer_detector()
                if self.call_state == "armed":
                    self._call_generation += 1
                if self.call_state == "armed" and self.gate_mode == "auto_mic":
                    await self.activate_call("mic_active")
        if ep_id == self.active_endpoint_id and self.wait_for_answer and self.call_state == "live":
            if data.get("spk_active") is True or data.get("mic_active") is True:
                self._hardware_was_active = True
                self._hardware_idle_since = None
            elif data.get("spk_active") is False and data.get("mic_active") is False:
                now = asyncio.get_running_loop().time()
                if self._hardware_was_active:
                    if self._hardware_idle_since is None:
                        self._hardware_idle_since = now
                    elif now - self._hardware_idle_since >= 4.0:
                        await self.arm_call()
                        await self.broadcast_ui({"type": "status", "message": "检测到通话已结束，已自动重新静音等待下一通"})
            else:
                # An incomplete heartbeat cannot prove continuous hardware idle.
                self._hardware_idle_since = None
        self.telemetry.on_heartbeat(ep_id, data)
        await self.broadcast_devices()

    async def _set_call_state(
        self, state: Literal["idle", "armed", "live"], trigger: Optional[str] = None
    ) -> None:
        self.call_state = state
        self._hardware_idle_since = None
        ep = self.active_endpoint
        self._hardware_was_active = bool(state == "live" and ep and (
            ep.status.get("mic_active") is True or ep.status.get("spk_active") is True))
        self._call_generation += 1
        if state != "live":
            # Clear queued speech before yielding to the pacer or notifying clients.
            await self.send_flush()
        payload = {"type": "call_state", "state": state}
        if trigger is not None:
            payload["trigger"] = trigger
        self.telemetry.on_provider_event("call_state", payload)
        await self.broadcast_ui(payload)

    async def activate_call(
        self, trigger: str, *, generation: Optional[int] = None, preroll: bytes = b"",
    ) -> bool:
        expected_generation = self._call_generation if generation is None else generation
        async with self._lock:
            if self.call_state != "armed" or self.provider is None:
                return False
            if expected_generation != self._call_generation:
                return False
            ep = self.active_endpoint
            if trigger.startswith("auto_") and ep and ep.status.get("mic_active") is False:
                return False
            if self._provider_needs_reconnect:
                try:
                    await self.provider.start()
                    self._provider_needs_reconnect = False
                    await self.broadcast_ui({"type": "provider_sleep", "sleeping": False})
                except BaseException:
                    await self._stop_session_locked()
                    await self.broadcast_ui({"type": "session", "active": False})
                    raise
            # Reconnection yields to hardware heartbeats. Recheck the gate
            # before releasing any buffered audio from the old detection run.
            ep = self.active_endpoint
            if expected_generation != self._call_generation:
                return False
            if trigger.startswith("auto_") and ep and ep.status.get("mic_active") is False:
                return False
            # Auto detection consumes queued audio in order; subsequent queued
            # frames belong to live speech. Manual override discards old ringing.
            self._auto_answer_generation = generation if trigger.startswith("auto_") else None
            self.uplink_agc.reset()
            await self._set_call_state("live", trigger)
            if self._call_generation != expected_generation + 1:
                return False
            if preroll:
                await self.provider.send_audio_16k(self.uplink_agc.process(preroll))
            message = f"Call answered: AI audio live (trigger={trigger})"
            logger.info(message)
            await self.broadcast_ui({"type": "status", "message": message})
            if self.ai_speak_first and trigger in ("auto_ring_stop", "manual", "mic_active"):
                await self.provider.send_text_nudge(
                    "电话刚刚接通，现在请立刻自然地开口说你的第一句开场白。"
                )
            return True

    async def arm_call(self) -> None:
        self._call_generation += 1
        self._session_revision += 1
        async with self._lock:
            if self.provider is None:
                return
            self._reset_answer_detector()
            await self._set_call_state("armed")
            if not self._provider_needs_reconnect:
                await self.provider.cancel_response()
            await self.broadcast_ui(
                {"type": "status", "message": "Call armed: waiting for answer (AI muted)"}
            )

    async def _provider_disconnected(self, provider: LiveProvider, reason: str) -> None:
        async with self._lock:
            if self.provider is not provider:
                return
            self.telemetry.on_provider_event("disconnect", {"reason": reason})
            if self.call_state == "armed" and any(word in reason.lower() for word in ("1008", "inactivity")):
                self._provider_needs_reconnect = True
                await provider.stop()
                await self.broadcast_ui({"type": "provider_sleep", "sleeping": True})
                await self.broadcast_ui({"type": "status", "message": "待机休眠中，接通后自动重连"})
            else:
                await self._stop_session_locked()
                await self.broadcast_ui({"type": "session", "active": False})
                await self.broadcast_ui({"type": "status", "message": f"AI session disconnected: {reason}"})

    def is_ai_playing(self) -> bool:
        return bool(self._out_buf) or (
            self._last_downlink_sent_at is not None
            and asyncio.get_running_loop().time() - self._last_downlink_sent_at < .7)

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
        """Build and maintain a 650ms playback cushion, with rate-limited refills."""
        assert self._out_event is not None
        loop = asyncio.get_running_loop()
        utterance_t0: Optional[float] = None
        sent_ms = 0.0
        next_send_at = 0.0
        last_gen = self._pacer_gen

        async def wait_for_audio_or_flush(delay: Optional[float] = None) -> None:
            if delay is None:
                await self._out_event.wait()
            elif delay > 0:
                try:
                    await asyncio.wait_for(self._out_event.wait(), delay)
                except asyncio.TimeoutError:
                    pass

        while True:
            self._out_event.clear()
            if self._pacer_gen != last_gen:
                last_gen = self._pacer_gen
                utterance_t0 = None
                sent_ms = 0.0
                next_send_at = 0.0

            now = loop.time()
            est_lead_ms = sent_ms - (now - utterance_t0) * 1000.0 if utterance_t0 is not None else 0.0
            if utterance_t0 is not None and est_lead_ms <= 0:
                if len(self._out_buf) < CHUNK_FRAME_BYTES:
                    utterance_t0 = None
                    sent_ms = 0.0
                else:
                    # Playback cannot accumulate negative lead during a long loop stall.
                    utterance_t0 = now - sent_ms / 1000.0
                est_lead_ms = 0.0

            # Hold new speech until the redundant flush has also been sent. Otherwise
            # that second flush could discard the first frames of the next utterance.
            if self._udp_flush_handle is not None:
                await wait_for_audio_or_flush()
                continue

            if len(self._out_buf) < CHUNK_FRAME_BYTES:
                delay = None
                if self._out_buf:
                    assert self._out_last_audio_at is not None
                    delay = self._out_last_audio_at + TAIL_IDLE_S - now
                    if delay <= 0:
                        self._out_buf.extend(b"\x00" * (CHUNK_FRAME_BYTES - len(self._out_buf)))
                        continue
                if utterance_t0 is not None:
                    drained_in = est_lead_ms / 1000.0
                    delay = min(delay, drained_in) if delay is not None else drained_in
                await wait_for_audio_or_flush(delay)
                continue

            delay = next_send_at - now
            if utterance_t0 is not None and est_lead_ms >= TARGET_LEAD_MS:
                delay = max(delay, utterance_t0 + (sent_ms - TARGET_LEAD_MS) / 1000.0 - now)
            if delay > 0:
                await wait_for_audio_or_flush(delay)
                continue

            if utterance_t0 is None:
                utterance_t0 = now
            frame = bytes(self._out_buf[:CHUNK_FRAME_BYTES])
            del self._out_buf[:CHUNK_FRAME_BYTES]
            sent_ms += CHUNK_FRAME_MS
            next_send_at = now + BURST_STEP_S

            packet = bytes([WS_FRAME_DOWNLINK_AI]) + frame
            ep = self.active_endpoint
            ep_id = ep.endpoint_id if ep else self.active_endpoint_id
            udp_peer = self.udp_peers.get(ep_id) if ep_id else None
            if udp_peer and self.udp_transport:
                t0 = loop.time()
                ok = True
                try:
                    self._udp_tx_seq = (self._udp_tx_seq + 1) & 0xFFFFFFFF
                    dgram = UDP_AUDIO_HDR.pack(UDP_MAGIC, UDP_TYPE_DOWNLINK, 0, self._udp_tx_seq) + frame
                    self.udp_transport.sendto(dgram, udp_peer)
                except Exception:
                    ok = False
                self.telemetry.on_downlink_frame_sent(
                    ep_id or "udp", frame, (loop.time() - t0) * 1000.0, len(self._out_buf), ok
                )
            elif ep:
                t0 = loop.time()
                ok = True
                try:
                    await asyncio.wait_for(ep.ws.send_bytes(packet), WS_SEND_TIMEOUT)
                except Exception:
                    ok = False
                self.telemetry.on_downlink_frame_sent(
                    ep.endpoint_id, frame, (loop.time() - t0) * 1000.0, len(self._out_buf), ok
                )
            if self._pacer_gen == last_gen:
                self._last_downlink_sent_at = loop.time()
                self._enqueue_ui_audio(packet)

    async def broadcast_audio_downlink(self, pcm16: bytes) -> None:
        """Enqueue 16kHz PCM16 for paced 20ms streaming to active endpoint & UI clients."""
        if not pcm16 or self.call_state == "armed":
            return
        self._ensure_pacer()
        # Ensure 2-byte PCM16 sample alignment
        aligned = len(pcm16) & ~1
        if aligned <= 0:
            return
        chunk = pcm16[:aligned]
        # Preserve the head of the current utterance, dropping overflow rather
        # than retaining arbitrary amounts of stale speech behind a slow peer.
        accepted = chunk[:max(0, MAX_OUT_BYTES - len(self._out_buf))]
        if not accepted:
            return
        self._out_buf.extend(accepted)
        self._out_last_audio_at = asyncio.get_running_loop().time()
        self.telemetry.on_ai_audio_enqueued(accepted, len(self._out_buf))
        assert self._out_event is not None
        self._out_event.set()

    async def send_flush(self) -> None:
        dropped = len(self._out_buf)
        self._out_buf.clear()
        self._out_last_audio_at = None
        self._last_downlink_sent_at = None
        self._pacer_gen += 1
        if self._out_event is not None:
            self._out_event.set()
        for queue in self._ui_audio_queues.values():
            while not queue.empty():
                queue.get_nowait()
        self.telemetry.on_flush(dropped)
        ep = self.active_endpoint
        ep_id = ep.endpoint_id if ep else self.active_endpoint_id
        udp_peer = self.udp_peers.get(ep_id) if ep_id else None
        if self._udp_flush_handle is not None:
            self._udp_flush_handle.cancel()
            self._udp_flush_handle = None
        if udp_peer and self.udp_transport:
            transport = self.udp_transport

            def send_udp_flush() -> None:
                try:
                    self._udp_tx_seq = (self._udp_tx_seq + 1) & 0xFFFFFFFF
                    transport.sendto(
                        UDP_AUDIO_HDR.pack(UDP_MAGIC, UDP_TYPE_DOWNLINK, UDP_FLAG_FLUSH, self._udp_tx_seq),
                        udp_peer,
                    )
                except Exception:
                    pass

            def repeat_udp_flush() -> None:
                send_udp_flush()
                self._udp_flush_handle = None
                if self._out_event is not None:
                    self._out_event.set()

            send_udp_flush()
            self._udp_flush_handle = asyncio.get_running_loop().call_later(0.005, repeat_udp_flush)
        if ep:
            try:
                await asyncio.wait_for(ep.ws.send_text(json.dumps({"type": "flush"})), WS_SEND_TIMEOUT)
            except Exception:
                pass
        await self.broadcast_ui({"type": "flush"})

    async def send_hook(self, action: str) -> str:
        ep = self.active_endpoint
        if not ep:
            return "no_device_connected"
        if action not in ("answer", "hangup", "center", "drop", "pulse", "mute"):
            raise ValueError("Unsupported hook action")
        await asyncio.wait_for(ep.ws.send_text(json.dumps({"type": "hook", "action": action})), WS_SEND_TIMEOUT)
        await self.broadcast_ui(
            {"type": "status", "message": f"Sent USB HID hook ({ep.endpoint_id}): {action}"}
        )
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
        await self.broadcast_ui(
            {"type": "status", "message": f"Injecting 3s clean 440Hz test tone -> {target}"}
        )
        await self.broadcast_audio_downlink(pcm)
        return "test_tone_sent"

    async def start_session(
        self,
        cfg: SessionConfig,
        wait_for_answer: bool = True,
        ai_speak_first: bool = False,
        gate_mode: Literal["auto_smart", "manual", "auto_mic"] = "auto_smart",
    ) -> None:
        if gate_mode not in ("auto_smart", "manual", "auto_mic"):
            raise ValueError(f"Unsupported gate mode: {gate_mode}")
        self._call_generation += 1
        self._session_revision += 1
        revision = self._session_revision
        async with self._lock:
            if revision != self._session_revision:
                return
            await self._stop_session_locked()

            async def on_audio(pcm16: bytes) -> None:
                if self.provider is prov and not self._provider_needs_reconnect and self.call_state == "live":
                    await self.broadcast_audio_downlink(pcm16)

            async def on_flush() -> None:
                if self.provider is prov:
                    await self.send_flush()

            async def on_transcript(role: str, text: str, is_final: bool) -> None:
                if self.provider is not prov or self.call_state != "live":
                    return
                self.telemetry.on_transcript(role, text, is_final)
                await self.broadcast_ui(
                    {"type": "transcript", "role": role, "text": text, "final": is_final}
                )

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
            )

            if cfg.language == "zh":
                lang_guard = (
                    "\n\n【严格语言与对话节奏锁定】对方全程讲中文普通话。无论电话音质有多模糊、声音多轻或带有口音/杂音，"
                    "都绝对禁止切换到西班牙语、法语、英语或其他任何外语；全程严格只用自然中文普通话听懂并回复。"
                    "每次回复务必简洁（1～2句、不超过5秒），说完立刻停顿等对方回应，绝不长篇大论。"
                    "如果某一句话实在没听清，直接用中文自然问一句“不好意思刚才没听清，你再说一遍？”。"
                )
                cfg = SessionConfig(
                    provider=cfg.provider,
                    model=cfg.model,
                    voice=cfg.voice,
                    system_prompt=cfg.system_prompt + lang_guard,
                    language=cfg.language,
                )
            elif cfg.language == "en":
                lang_guard = (
                    "\n\n[Strict Language Lock] The caller is speaking English. "
                    "Never switch to Spanish, French, or any other language even if the line is quiet or noisy. "
                    "Always reply concisely in natural English."
                )
                cfg = SessionConfig(
                    provider=cfg.provider,
                    model=cfg.model,
                    voice=cfg.voice,
                    system_prompt=cfg.system_prompt + lang_guard,
                    language=cfg.language,
                )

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
                    await prov.send_text_nudge(
                        "电话刚刚接通，现在请立刻自然地开口说你的第一句开场白。"
                    )
            except BaseException:
                await self._stop_session_locked()
                await self.broadcast_ui({"type": "session", "active": False})
                raise
            await self.broadcast_ui(
                {
                    "type": "session",
                    "active": True,
                    "provider": cfg.provider,
                    "model": cfg.model,
                }
            )

    async def _stop_session_locked(self) -> None:
        provider = self.provider
        self.provider = None
        self.active_cfg = None
        self._provider_needs_reconnect = False
        self._reset_answer_detector()
        await self._set_call_state("idle")
        if provider:
            await provider.stop()

    async def stop_session(self) -> None:
        # Invalidate activation *before* waiting for an in-progress connect.
        self._call_generation += 1
        self._session_revision += 1
        async with self._lock:
            await self._stop_session_locked()
            await self.broadcast_ui({"type": "session", "active": False})
            await self.broadcast_ui({"type": "status", "message": "AI session stopped"})


hub = CallHub()


class UdpAudioProtocol(asyncio.DatagramProtocol):
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self._uplink_q: asyncio.Queue[tuple[bytes, int, float]] = asyncio.Queue(maxsize=100)
        self._consumer = loop.create_task(self._uplink_loop())

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        hub.udp_transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) < UDP_AUDIO_HDR.size:
            return
        magic, ptype, _flags, seq = UDP_AUDIO_HDR.unpack_from(data, 0)
        if magic != UDP_MAGIC:
            return
        if not ((ptype == UDP_TYPE_UPLINK and len(data) == UDP_AUDIO_HDR.size + CHUNK_FRAME_BYTES)
                or (ptype == UDP_TYPE_HELLO and len(data) == UDP_AUDIO_HDR.size)):
            return

        ip = addr[0]
        ep_id = None
        for cid, ep in hub.endpoints.items():
            if ep.ws.client and ep.ws.client.host == ip:
                ep_id = cid
                break
        if ep_id is None:
            return
        if hub.udp_peers.get(ep_id) != addr:
            hub.udp_peers[ep_id] = addr
            logger.info("UDP audio peer bound: %s <-> %s:%d", ep_id, addr[0], addr[1])
            hub._ensure_pacer()

        if ptype == UDP_TYPE_UPLINK and len(data) == UDP_AUDIO_HDR.size + CHUNK_FRAME_BYTES:
            prev = hub._udp_rx_last_seq.get(ep_id)
            if prev is not None and seq > prev + 1 and (seq - prev - 1) < 1000:
                hub.udp_rx_lost += seq - prev - 1
            hub._udp_rx_last_seq[ep_id] = seq

            pcm = data[UDP_AUDIO_HDR.size :]
            hub.telemetry.on_uplink_frame(ep_id, pcm, pcm16_rms(pcm))
            if ep_id == hub.active_endpoint_id or hub.active_endpoint_id is None:
                try:
                    self._uplink_q.put_nowait((pcm, hub._call_generation, self.loop.time()))
                except asyncio.QueueFull:
                    pass

    async def _uplink_loop(self) -> None:
        while True:
            pcm, generation, timestamp = await self._uplink_q.get()
            try:
                await hub.forward_uplink(pcm, generation, timestamp)
            except Exception:
                logger.exception("Uplink frame failed; keeping UDP consumer alive")
            finally:
                self._uplink_q.task_done()


@app.get("/favicon.ico")
async def favicon() -> Response:
    return Response(status_code=204)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(
        BASE_DIR / "static" / "index.html",
        headers={"Cache-Control": "no-store"},
    )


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
    # Disable Uvicorn's 20s ws_ping_interval so busy ESP32 audio streaming isn't killed at ~40s;
    # ESP32's 2s status heartbeat + TCP keepalive handle liveness cleanly.
    uvicorn.run(
        "server:app",
        host=host,
        port=port,
        reload=False,
        ws_ping_interval=None,
        ws_ping_timeout=None,
    )
