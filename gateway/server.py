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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from dotenv import load_dotenv
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from audio_dsp import UplinkAGC, generate_dtmf, pcm16_rms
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

UDP_AUDIO_HDR = struct.Struct("<2sBBI")  # magic(2)='AU', type(1), flags(1), seq(4 LE)
UDP_MAGIC = b"AU"
UDP_TYPE_UPLINK = 0x01
UDP_TYPE_DOWNLINK = 0x02
UDP_TYPE_HELLO = 0x03
UDP_FLAG_FLUSH = 0x01

app = FastAPI(title="Audio Use Voice Gateway")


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


class CallHub:
    def __init__(self) -> None:
        self.endpoints: Dict[str, EndpointConn] = {}
        self.active_endpoint_id: Optional[str] = None
        self.preferred_endpoint_id: Optional[str] = None
        self.ui_clients: Set[WebSocket] = set()
        self.monitor_clients: Set[WebSocket] = set()
        self.provider: Optional[LiveProvider] = None
        self.active_cfg: Optional[SessionConfig] = None
        self._out_buf = bytearray()
        self._out_event: Optional[asyncio.Event] = None
        self._pacer_task: Optional[asyncio.Task[None]] = None
        self._metrics_task: Optional[asyncio.Task[None]] = None
        self._pacer_gen = 0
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
        ep_id = requested_id.strip() or "device"
        self.endpoints[ep_id] = EndpointConn(endpoint_id=ep_id, ws=ws, status={"connected": True, "board": ep_id})
        if self.preferred_endpoint_id == ep_id:
            self.active_endpoint_id = ep_id
        elif not self.active_endpoint_id or self.active_endpoint_id not in self.endpoints:
            self.active_endpoint_id = ep_id
        elif self.preferred_endpoint_id is None and ep_id == "sticks3":
            # Auto-focus hardware StickS3 when it comes online unless user explicitly pinned another endpoint
            self.active_endpoint_id = ep_id
        return ep_id

    def unregister_endpoint(self, ep_id: str, ws: WebSocket) -> None:
        ep = self.endpoints.get(ep_id)
        if ep and ep.ws is ws:
            del self.endpoints[ep_id]
        if self.active_endpoint_id == ep_id:
            self.active_endpoint_id = next(iter(self.endpoints), None)

    async def set_active_endpoint(self, ep_id: str) -> bool:
        if ep_id not in self.endpoints:
            return False
        self.preferred_endpoint_id = ep_id
        if self.active_endpoint_id != ep_id:
            await self.send_flush()
            self.active_endpoint_id = ep_id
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
                await ws.send_bytes(packet)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.monitor_clients.discard(ws)

    async def broadcast_ui(self, payload: Dict[str, Any]) -> None:
        if not self.ui_clients:
            return
        text = json.dumps(payload, ensure_ascii=False)
        stale = []
        for ws in list(self.ui_clients):
            try:
                await ws.send_text(text)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.ui_clients.discard(ws)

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
        """Stream queued 16kHz PCM16 to active endpoint at steady 20ms (1.0x realtime) pace.

        Prevents 3-5x realtime LLM audio bursts from flooding ESP32 Wi-Fi/TCP buffers
        while keeping barge-in latency under ~100ms via immediate queue clear on flush.
        """
        assert self._out_event is not None
        loop = asyncio.get_running_loop()
        next_tick: Optional[float] = None
        burst_lead = 0
        last_gen = self._pacer_gen

        while True:
            if len(self._out_buf) < CHUNK_FRAME_BYTES:
                next_tick = None
                burst_lead = 0
                self._out_event.clear()
                await self._out_event.wait()
                continue

            if self._pacer_gen != last_gen:
                last_gen = self._pacer_gen
                next_tick = None
                burst_lead = 0

            now = loop.time()
            if next_tick is None:
                # Send initial 5 frames (~100ms) quickly to prime ESP32 jitter buffer, then pace 20ms
                next_tick = now
                burst_lead = 5
            elif burst_lead > 0:
                burst_lead -= 1
            else:
                delay = next_tick - now
                if delay > 0.001:
                    await asyncio.sleep(delay)
                elif delay < -0.25:
                    # Resync clock if loop stalled
                    next_tick = loop.time()

            if len(self._out_buf) < CHUNK_FRAME_BYTES:
                continue
            frame = bytes(self._out_buf[:CHUNK_FRAME_BYTES])
            del self._out_buf[:CHUNK_FRAME_BYTES]
            next_tick = (next_tick if next_tick is not None else loop.time()) + (CHUNK_FRAME_MS / 1000.0)

            packet = bytes([WS_FRAME_DOWNLINK_AI]) + frame
            ep = self.active_endpoint
            ep_id = ep.endpoint_id if ep else self.active_endpoint_id
            udp_peer = self.udp_peers.get(ep_id) if ep_id else None
            if udp_peer and self.udp_transport:
                t0 = loop.time()
                ok = True
                try:
                    self._udp_tx_seq += 1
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
                    await ep.ws.send_bytes(packet)
                except Exception:
                    ok = False
                self.telemetry.on_downlink_frame_sent(
                    ep.endpoint_id, frame, (loop.time() - t0) * 1000.0, len(self._out_buf), ok
                )
            for ws in list(self.ui_clients):
                try:
                    await ws.send_bytes(packet)
                except Exception:
                    pass

    async def broadcast_audio_downlink(self, pcm16: bytes) -> None:
        """Enqueue 16kHz PCM16 for paced 20ms streaming to active endpoint & UI clients."""
        if not pcm16:
            return
        self._ensure_pacer()
        # Ensure 2-byte PCM16 sample alignment
        aligned = len(pcm16) & ~1
        if aligned <= 0:
            return
        chunk = pcm16[:aligned]
        self._out_buf.extend(chunk)
        self.telemetry.on_ai_audio_enqueued(chunk, len(self._out_buf))
        assert self._out_event is not None
        self._out_event.set()

    async def send_flush(self) -> None:
        dropped = len(self._out_buf)
        self._out_buf.clear()
        self._pacer_gen += 1
        self.telemetry.on_flush(dropped)
        ep = self.active_endpoint
        ep_id = ep.endpoint_id if ep else self.active_endpoint_id
        udp_peer = self.udp_peers.get(ep_id) if ep_id else None
        if udp_peer and self.udp_transport:
            try:
                self._udp_tx_seq += 1
                self.udp_transport.sendto(
                    UDP_AUDIO_HDR.pack(UDP_MAGIC, UDP_TYPE_DOWNLINK, UDP_FLAG_FLUSH, self._udp_tx_seq),
                    udp_peer,
                )
            except Exception:
                pass
        if ep:
            try:
                await ep.ws.send_text(json.dumps({"type": "flush"}))
            except Exception:
                pass
        await self.broadcast_ui({"type": "flush"})

    async def send_hook(self, action: str) -> str:
        ep = self.active_endpoint
        if not ep:
            return "no_device_connected"
        await ep.ws.send_text(json.dumps({"type": "hook", "action": action}))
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

    async def start_session(self, cfg: SessionConfig) -> None:
        async with self._lock:
            await self._stop_session_locked()

            async def on_audio(pcm16: bytes) -> None:
                await self.broadcast_audio_downlink(pcm16)

            async def on_flush() -> None:
                await self.send_flush()

            async def on_transcript(role: str, text: str, is_final: bool) -> None:
                self.telemetry.on_transcript(role, text, is_final)
                await self.broadcast_ui(
                    {"type": "transcript", "role": role, "text": text, "final": is_final}
                )

            async def on_tool(name: str, args: Dict[str, Any]) -> str:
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
                logger.info("Provider status: %s", msg)
                self.telemetry.on_provider_event("status", {"message": msg})
                await self.broadcast_ui({"type": "status", "message": msg})

            cbs = LiveCallbacks(
                on_audio_16k=on_audio,
                on_flush=on_flush,
                on_transcript=on_transcript,
                on_tool_call=on_tool,
                on_status=on_status,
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
            await prov.start()
            await self.broadcast_ui(
                {
                    "type": "session",
                    "active": True,
                    "provider": cfg.provider,
                    "model": cfg.model,
                }
            )

    async def _stop_session_locked(self) -> None:
        if self.provider:
            await self.provider.stop()
            self.provider = None
        self.active_cfg = None
        await self.send_flush()

    async def stop_session(self) -> None:
        async with self._lock:
            await self._stop_session_locked()
            await self.broadcast_ui({"type": "session", "active": False})
            await self.broadcast_ui({"type": "status", "message": "AI session stopped"})


hub = CallHub()


class UdpAudioProtocol(asyncio.DatagramProtocol):
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self._uplink_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)
        self._consumer = loop.create_task(self._uplink_loop())

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        hub.udp_transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) < UDP_AUDIO_HDR.size:
            return
        magic, ptype, _flags, seq = UDP_AUDIO_HDR.unpack_from(data, 0)
        if magic != UDP_MAGIC:
            return

        ip = addr[0]
        ep_id = "sticks3"
        for cid, ep in hub.endpoints.items():
            if ep.ws.client and ep.ws.client.host == ip:
                ep_id = cid
                break
        if hub.udp_peers.get(ep_id) != addr:
            hub.udp_peers[ep_id] = addr
            logger.info("UDP audio peer bound: %s <-> %s:%d", ep_id, addr[0], addr[1])
            hub._ensure_pacer()

        if ptype == UDP_TYPE_UPLINK and len(data) > UDP_AUDIO_HDR.size:
            prev = hub._udp_rx_last_seq.get(ep_id)
            if prev is not None and seq > prev + 1 and (seq - prev - 1) < 1000:
                hub.udp_rx_lost += seq - prev - 1
            hub._udp_rx_last_seq[ep_id] = seq

            pcm = hub.uplink_agc.process(data[UDP_AUDIO_HDR.size :])
            hub.telemetry.on_uplink_frame(ep_id, pcm, pcm16_rms(pcm))
            if ep_id == hub.active_endpoint_id or hub.active_endpoint_id is None:
                try:
                    self._uplink_q.put_nowait(pcm)
                except asyncio.QueueFull:
                    pass

    async def _uplink_loop(self) -> None:
        while True:
            pcm = await self._uplink_q.get()
            await hub.broadcast_caller_monitor(pcm)
            if hub.provider:
                await hub.provider.send_audio_16k(pcm)


@app.on_event("startup")
async def on_startup() -> None:
    loop = asyncio.get_running_loop()
    host = os.getenv("GATEWAY_HOST", "0.0.0.0")
    udp_port = int(os.getenv("GATEWAY_PORT", "8765")) + 1
    await loop.create_datagram_endpoint(lambda: UdpAudioProtocol(loop), local_addr=(host, udp_port))
    logger.info("UDP 20ms audio transport listening on %s:%d", host, udp_port)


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
    }


@app.get("/api/metrics")
async def metrics() -> Dict[str, Any]:
    return {
        "run_id": hub.telemetry.run_id,
        "log_file": str(hub.telemetry.jsonl_path),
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
            if "bytes" in msg and msg["bytes"]:
                raw = msg["bytes"]
                if raw[0] == WS_FRAME_UPLINK_CALLER and len(raw) > 1:
                    pcm = hub.uplink_agc.process(raw[1:])
                    hub.telemetry.on_uplink_frame(ep_id, pcm, pcm16_rms(pcm))
                    if ep_id == hub.active_endpoint_id:
                        await hub.broadcast_caller_monitor(pcm)
                        if hub.provider:
                            await hub.provider.send_audio_16k(pcm)
            elif "text" in msg and msg["text"]:
                try:
                    data = json.loads(msg["text"])
                except json.JSONDecodeError:
                    continue
                if data.get("type") == "status":
                    data["connected"] = True
                    ep = hub.endpoints.get(ep_id)
                    if ep:
                        ep.status = data
                    hub.telemetry.on_heartbeat(ep_id, data)
                    await hub.broadcast_devices()
    except WebSocketDisconnect as exc:
        close_code = exc.code
        close_reason = str(getattr(exc, "reason", "") or "")
    except Exception as exc:
        close_reason = f"exception:{exc}"
    finally:
        hub.unregister_endpoint(ep_id, ws)
        hub.telemetry.on_endpoint_disconnect(ep_id, close_code, close_reason)
        logger.info("Audio endpoint disconnected: %s (active=%s)", ep_id, hub.active_endpoint_id)
        await hub.broadcast_devices()


@app.websocket("/ws/ui")
async def ws_ui(ws: WebSocket) -> None:
    await ws.accept()
    hub.ui_clients.add(ws)
    await ws.send_text(
        json.dumps(
            {
                "type": "init",
                "device": hub.active_device_status(),
                "active_id": hub.active_endpoint_id,
                "endpoints": hub.endpoints_snapshot(),
                "session_active": hub.provider is not None,
            }
        )
    )
    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if "bytes" in msg and msg["bytes"]:
                raw = msg["bytes"]
                if raw[0] == WS_FRAME_UPLINK_CALLER and len(raw) > 1 and hub.provider:
                    pcm = raw[1:]
                    await hub.provider.send_audio_16k(pcm)
                    if pcm16_rms(pcm) > 500:
                        pass
            elif "text" in msg and msg["text"]:
                data = json.loads(msg["text"])
                cmd = data.get("cmd")
                try:
                    if cmd == "start":
                        cfg = SessionConfig(
                            provider=data["provider"],
                            model=data["model"],
                            voice=data.get("voice", ""),
                            system_prompt=data.get("system_prompt", ""),
                            language=data.get("language", "zh"),
                        )
                        await hub.start_session(cfg)
                    elif cmd == "stop":
                        await hub.stop_session()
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
                    await ws.send_text(json.dumps({"type": "status", "message": f"Error: {exc}"}))
    except WebSocketDisconnect:
        pass
    finally:
        hub.ui_clients.discard(ws)
        hub.monitor_clients.discard(ws)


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
