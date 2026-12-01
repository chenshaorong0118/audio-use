"""Google Gemini Live API (BidiGenerateContent WebSocket) provider adapter."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any, Dict, Optional

import websockets

from audio_dsp import StreamingResampler
from .base import LiveCallbacks, LiveProvider, SessionConfig

logger = logging.getLogger("callstick.gemini")

GEMINI_WS_ENDPOINT = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)


class GeminiLiveProvider(LiveProvider):
    """Bridges 16kHz PCM16 audio <-> Gemini Live API (16kHz in / 24kHz out)."""

    def __init__(self, api_key: str, cfg: SessionConfig, cbs: LiveCallbacks) -> None:
        super().__init__(api_key, cfg, cbs)
        self._ws: Optional[Any] = None
        self._rx_task: Optional[asyncio.Task[None]] = None
        self._running = False
        self._resampler_24_to_16 = StreamingResampler(24000, 16000)
        self._resumption_handle: Optional[str] = None

    def _model_resource(self) -> str:
        m = self.cfg.model.strip()
        return m if m.startswith("models/") else f"models/{m}"

    def _build_setup_msg(self) -> Dict[str, Any]:
        setup: Dict[str, Any] = {
            "model": self._model_resource(),
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {
                        "prebuiltVoiceConfig": {
                            "voiceName": self.cfg.voice or "Puck",
                        }
                    }
                },
            },
            "systemInstruction": {
                "parts": [{"text": self.cfg.system_prompt}],
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "contextWindowCompression": {
                "slidingWindow": {},
            },
            "sessionResumption": (
                {"handle": self._resumption_handle} if self._resumption_handle else {}
            ),
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": "press_dtmf",
                            "description": (
                                "Send DTMF keypad tones into the phone call to navigate "
                                "IVR voice menus (e.g. press '0' for human agent, '1#' to confirm)."
                            ),
                            "parameters": {
                                "type": "OBJECT",
                                "properties": {
                                    "digits": {
                                        "type": "STRING",
                                        "description": "Digits 0-9, *, #, or comma for 500ms pause",
                                    }
                                },
                                "required": ["digits"],
                            },
                        },
                        {
                            "name": "hang_up",
                            "description": "End the phone call via USB headset hook switch after saying goodbye.",
                            "parameters": {"type": "OBJECT", "properties": {}},
                        },
                    ]
                }
            ],
        }
        return {"setup": setup}

    async def start(self) -> None:
        if not self.api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")
        self._running = True
        await self._connect_once()

    async def _connect_once(self) -> None:
        url = f"{GEMINI_WS_ENDPOINT}?key={self.api_key}"
        await self.cbs.on_status(f"Connecting Gemini Live ({self.cfg.model})...")
        self._ws = await websockets.connect(
            url, max_size=8 * 1024 * 1024, ping_interval=30, ping_timeout=30
        )
        self._resampler_24_to_16.reset()
        await self._ws.send(json.dumps(self._build_setup_msg()))
        self._rx_task = asyncio.create_task(self._recv_loop())

    async def _recv_loop(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if not self._running:
                    break
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="ignore")
                msg = json.loads(raw)

                if "setupComplete" in msg:
                    await self.cbs.on_status(f"Gemini Live ready ({self.cfg.model})")
                    continue

                if "sessionResumptionUpdate" in msg:
                    upd = msg["sessionResumptionUpdate"]
                    if upd.get("resumable") and upd.get("newHandle"):
                        self._resumption_handle = upd["newHandle"]
                    continue

                if "goAway" in msg:
                    await self.cbs.on_status("Gemini Live GoAway received, preparing reconnect...")
                    continue

                if "toolCall" in msg:
                    await self._handle_tool_calls(msg["toolCall"])
                    continue

                sc = msg.get("serverContent")
                if not sc:
                    continue

                if sc.get("interrupted"):
                    self._resampler_24_to_16.reset()
                    await self.cbs.on_flush()

                in_tr = sc.get("inputTranscription")
                if in_tr and in_tr.get("text"):
                    await self.cbs.on_transcript("caller", in_tr["text"], False)

                out_tr = sc.get("outputTranscription")
                if out_tr and out_tr.get("text"):
                    await self.cbs.on_transcript("ai", out_tr["text"], False)

                mt = sc.get("modelTurn")
                if mt:
                    for part in mt.get("parts", []):
                        inline = part.get("inlineData")
                        if inline and inline.get("data"):
                            mime = inline.get("mimeType", "")
                            if mime.startswith("audio/pcm"):
                                pcm24 = base64.b64decode(inline["data"])
                                pcm16 = self._resampler_24_to_16.process(pcm24)
                                if pcm16:
                                    await self.cbs.on_audio_16k(pcm16)
                        elif part.get("text"):
                            await self.cbs.on_transcript("ai", part["text"], False)

                if sc.get("turnComplete"):
                    await self.cbs.on_transcript("ai", "", True)

        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("Gemini Live receive error")
            await self.cbs.on_status(f"Gemini Live disconnected: {exc}")

    async def _handle_tool_calls(self, tool_call: Dict[str, Any]) -> None:
        if not self._ws:
            return
        responses = []
        for fc in tool_call.get("functionCalls", []):
            call_id = fc.get("id", "")
            name = fc.get("name", "")
            args = fc.get("args") or {}
            result_text = await self.cbs.on_tool_call(name, args)
            responses.append(
                {
                    "id": call_id,
                    "name": name,
                    "response": {"result": result_text},
                }
            )
        if responses:
            await self._ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))

    async def send_audio_16k(self, pcm16: bytes) -> None:
        if not self._ws or not self._running or not pcm16:
            return
        payload = {
            "realtimeInput": {
                "audio": {
                    "mimeType": "audio/pcm;rate=16000",
                    "data": base64.b64encode(pcm16).decode("ascii"),
                }
            }
        }
        try:
            await self._ws.send(json.dumps(payload))
        except Exception:
            pass

    async def send_text_nudge(self, text: str) -> None:
        if not self._ws or not self._running or not text.strip():
            return
        payload = {
            "clientContent": {
                "turns": [
                    {
                        "role": "user",
                        "parts": [
                            {
                                "text": f"[Whisper instruction from owner, speak naturally to the caller]: {text}"
                            }
                        ],
                    }
                ],
                "turnComplete": True,
            }
        }
        await self._ws.send(json.dumps(payload))

    async def stop(self) -> None:
        self._running = False
        if self._rx_task:
            self._rx_task.cancel()
            try:
                await self._rx_task
            except asyncio.CancelledError:
                pass
            self._rx_task = None
        if self._ws:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
