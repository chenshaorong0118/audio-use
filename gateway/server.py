"""CallStick AI Voice Gateway (FastAPI + WebSocket).

Bridges:
  - /ws/device  : ESP32-S3 StickS3 USB-C UAC Headset (20ms 16kHz PCM16 binary frames)
  - /ws/ui      : Browser Control Console (status, live transcripts, whisper nudge, DTMF,
                  HID hook control, and optional zero-hardware browser-mic test mode)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional, Set

from dotenv import load_dotenv
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from audio_dsp import generate_dtmf, pcm16_rms
from providers import (
    GeminiLiveProvider,
    LiveCallbacks,
    LiveProvider,
    OpenAIRealtimeProvider,
    SessionConfig,
)

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("callstick.gateway")

WS_FRAME_UPLINK_CALLER = 0x01
WS_FRAME_DOWNLINK_AI = 0x02
CHUNK_20MS_BYTES = 640  # 20 ms * 16 kHz * 2 bytes

app = FastAPI(title="CallStick AI Voice Gateway")


class CallHub:
    def __init__(self) -> None:
        self.device_ws: Optional[WebSocket] = None
        self.ui_clients: Set[WebSocket] = set()
        self.provider: Optional[LiveProvider] = None
        self.active_cfg: Optional[SessionConfig] = None
        self.device_status: Dict[str, Any] = {"connected": False}
        self._out_buf = bytearray()
        self._lock = asyncio.Lock()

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

    async def broadcast_audio_downlink(self, pcm16: bytes) -> None:
        """Forward 16kHz PCM16 to ESP32-S3 in 20ms frames and to UI browser test clients."""
        if not pcm16:
            return
        self._out_buf.extend(pcm16)
        while len(self._out_buf) >= CHUNK_20MS_BYTES:
            frame = bytes(self._out_buf[:CHUNK_20MS_BYTES])
            del self._out_buf[:CHUNK_20MS_BYTES]
            packet = bytes([WS_FRAME_DOWNLINK_AI]) + frame
            if self.device_ws:
                try:
                    await self.device_ws.send_bytes(packet)
                except Exception:
                    pass
            for ws in list(self.ui_clients):
                try:
                    await ws.send_bytes(packet)
                except Exception:
                    pass

    async def send_flush(self) -> None:
        self._out_buf.clear()
        if self.device_ws:
            try:
                await self.device_ws.send_text(json.dumps({"type": "flush"}))
            except Exception:
                pass
        await self.broadcast_ui({"type": "flush"})

    async def send_hook(self, action: str) -> str:
        if not self.device_ws:
            return "no_device_connected"
        await self.device_ws.send_text(json.dumps({"type": "hook", "action": action}))
        await self.broadcast_ui({"type": "status", "message": f"Sent USB HID hook: {action}"})
        return f"hook_{action}_sent"

    async def inject_dtmf(self, digits: str) -> str:
        pcm = generate_dtmf(digits, sample_rate=16000)
        if not pcm:
            return "invalid_dtmf_digits"
        await self.broadcast_ui({"type": "status", "message": f"Injecting DTMF tones: {digits}"})
        await self.broadcast_audio_downlink(pcm)
        return f"dtmf_{digits}_sent"

    async def start_session(self, cfg: SessionConfig) -> None:
        async with self._lock:
            await self._stop_session_locked()

            async def on_audio(pcm16: bytes) -> None:
                await self.broadcast_audio_downlink(pcm16)

            async def on_flush() -> None:
                await self.send_flush()

            async def on_transcript(role: str, text: str, is_final: bool) -> None:
                await self.broadcast_ui(
                    {"type": "transcript", "role": role, "text": text, "final": is_final}
                )

            async def on_tool(name: str, args: Dict[str, Any]) -> str:
                logger.info("AI tool call: %s(%s)", name, args)
                await self.broadcast_ui({"type": "tool", "name": name, "args": args})
                if name == "press_dtmf":
                    return await self.inject_dtmf(str(args.get("digits", "")))
                if name == "hang_up":
                    return await self.send_hook("hangup")
                return f"unknown_tool:{name}"

            async def on_status(msg: str) -> None:
                logger.info("Provider status: %s", msg)
                await self.broadcast_ui({"type": "status", "message": msg})

            cbs = LiveCallbacks(
                on_audio_16k=on_audio,
                on_flush=on_flush,
                on_transcript=on_transcript,
                on_tool_call=on_tool,
                on_status=on_status,
            )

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


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/api/defaults")
async def defaults() -> Dict[str, Any]:
    return {
        "gemini_configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
        "openai_configured": bool(os.getenv("OPENAI_API_KEY", "").strip()),
        "gemini_model": os.getenv("GEMINI_LIVE_MODEL", "gemini-3.8-live"),
        "gemini_voice": os.getenv("GEMINI_VOICE", "Puck"),
        "openai_model": os.getenv("OPENAI_REALTIME_MODEL", "gpt-realtime-2.1-mini"),
        "openai_voice": os.getenv("OPENAI_VOICE", "alloy"),
        "device": hub.device_status,
        "session_active": hub.provider is not None,
    }


@app.websocket("/ws/device")
async def ws_device(ws: WebSocket, token: str = Query(default="")) -> None:
    expected = os.getenv("GATEWAY_TOKEN", "").strip()
    if expected and token != expected:
        await ws.close(code=4401, reason="Invalid token")
        return

    await ws.accept()
    hub.device_ws = ws
    hub.device_status = {"connected": True}
    logger.info("ESP32-S3 device connected")
    await hub.broadcast_ui({"type": "device", "status": hub.device_status})

    try:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if "bytes" in msg and msg["bytes"]:
                raw = msg["bytes"]
                if raw[0] == WS_FRAME_UPLINK_CALLER and len(raw) > 1 and hub.provider:
                    await hub.provider.send_audio_16k(raw[1:])
            elif "text" in msg and msg["text"]:
                try:
                    data = json.loads(msg["text"])
                except json.JSONDecodeError:
                    continue
                if data.get("type") == "status":
                    data["connected"] = True
                    hub.device_status = data
                    await hub.broadcast_ui({"type": "device", "status": data})
    except WebSocketDisconnect:
        pass
    finally:
        if hub.device_ws is ws:
            hub.device_ws = None
            hub.device_status = {"connected": False}
            logger.info("ESP32-S3 device disconnected")
            await hub.broadcast_ui({"type": "device", "status": hub.device_status})


@app.websocket("/ws/ui")
async def ws_ui(ws: WebSocket) -> None:
    await ws.accept()
    hub.ui_clients.add(ws)
    await ws.send_text(
        json.dumps(
            {
                "type": "init",
                "device": hub.device_status,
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
                # Optional zero-hardware browser microphone test mode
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
                        )
                        await hub.start_session(cfg)
                    elif cmd == "stop":
                        await hub.stop_session()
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


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("GATEWAY_HOST", "0.0.0.0")
    port = int(os.getenv("GATEWAY_PORT", "8765"))
    uvicorn.run("server:app", host=host, port=port, reload=False)
