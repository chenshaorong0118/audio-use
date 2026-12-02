"""OpenAI Realtime API WebSocket provider adapter (gpt-realtime-2.1 / mini)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any, Dict, Optional

import websockets

from audio_dsp import StreamingResampler
from .base import LiveCallbacks, LiveProvider, SessionConfig, TranscriptUpdate

logger = logging.getLogger("callstick.openai")

OPENAI_REALTIME_URL = "wss://api.openai.com/v1/realtime"


class OpenAIRealtimeProvider(LiveProvider):
    """Bridges 16kHz PCM16 audio <-> OpenAI Realtime API (24kHz PCM16 both ways)."""

    PROVIDES_TRANSCRIPT_METADATA = True

    def __init__(self, api_key: str, cfg: SessionConfig, cbs: LiveCallbacks) -> None:
        super().__init__(api_key, cfg, cbs)
        self._ws: Optional[Any] = None
        self._rx_task: Optional[asyncio.Task[None]] = None
        self._running = False
        self._ready = False
        self._response_active = False
        self._resampler_16_to_24 = StreamingResampler(16000, 24000)
        self._resampler_24_to_16 = StreamingResampler(24000, 16000)

    def _build_session_update(self) -> Dict[str, Any]:
        return {
            "type": "session.update",
            "session": {
                "type": "realtime",
                "output_modalities": ["audio"],
                "instructions": self.cfg.system_prompt,
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "transcription": (
                            {"model": "gpt-4o-mini-transcribe", "language": self.cfg.language}
                            if self.cfg.language in ("zh", "en")
                            else {"model": "gpt-4o-mini-transcribe"}
                        ),
                        "turn_detection": {
                            "type": "semantic_vad",
                            "eagerness": "medium",
                            "create_response": True,
                            "interrupt_response": True,
                        },
                    },
                    "output": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "voice": self.cfg.voice or "alloy",
                    },
                },
                "tools": [
                    {
                        "type": "function",
                        "name": "press_dtmf",
                        "description": (
                            "Send DTMF keypad tones into the phone call to navigate "
                            "IVR voice menus (e.g. '0' for human operator)."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "digits": {
                                    "type": "string",
                                    "description": "Digits 0-9, *, #, or comma for 500ms pause",
                                }
                            },
                            "required": ["digits"],
                        },
                    },
                    {
                        "type": "function",
                        "name": "hang_up",
                        "description": "End the phone call via USB headset hook switch after saying goodbye.",
                        "parameters": {"type": "object", "properties": {}},
                    },
                ],
                "tool_choice": "auto",
            },
        }

    async def start(self) -> None:
        if not self.api_key:
            raise RuntimeError("OPENAI_API_KEY is not configured")
        await self.stop()
        self._running = True
        try:
            await asyncio.wait_for(self._connect_once(), self.CONNECT_TIMEOUT)
        except BaseException:
            await self.stop()
            raise

    async def _connect_once(self) -> None:
        url = f"{OPENAI_REALTIME_URL}?model={self.cfg.model}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
        }
        await self.cbs.on_status(f"Connecting OpenAI Realtime ({self.cfg.model})...")
        self._ws = await websockets.connect(
            url,
            additional_headers=headers,
            max_size=8 * 1024 * 1024,
            ping_interval=None,
            open_timeout=self.CONNECT_TIMEOUT, close_timeout=2.0,
        )
        self._response_active = False
        self._resampler_16_to_24.reset()
        self._resampler_24_to_16.reset()
        await self._ws.send(json.dumps(self._build_session_update()))
        while True:
            msg = json.loads(await self._ws.recv())
            if msg.get("type") == "error":
                raise RuntimeError(f"OpenAI setup error: {msg.get('error')}")
            if msg.get("type") == "session.updated":
                break
        self._ready = True
        await self.cbs.on_status(f"OpenAI Realtime ready ({self.cfg.model})")
        self._rx_task = asyncio.create_task(self._recv_loop())

    async def _recv_loop(self) -> None:
        assert self._ws is not None
        reason = "remote connection closed"
        on_metadata = getattr(self.cbs, "on_transcript_metadata", None)
        try:
            async for raw in self._ws:
                if not self._running:
                    break
                msg = json.loads(raw)
                etype = msg.get("type", "")

                if etype in ("session.created", "session.updated"):
                    await self.cbs.on_status(f"OpenAI Realtime ready ({self.cfg.model})")
                elif etype == "response.created":
                    self._response_active = True
                elif etype == "response.done":
                    self._response_active = False
                elif etype == "input_audio_buffer.speech_started":
                    # Barge-in detected: cancel active response + immediately clear playback queue
                    self._resampler_24_to_16.reset()
                    await self.cancel_response()
                    await self.cbs.on_flush()
                elif etype in ("response.audio.delta", "response.output_audio.delta"):
                    b64 = msg.get("delta", "")
                    if b64:
                        pcm24 = base64.b64decode(b64)
                        pcm16 = self._resampler_24_to_16.process(pcm24)
                        if pcm16:
                            await self.cbs.on_audio_16k(pcm16)
                elif etype in ("response.audio_transcript.delta", "response.output_audio_transcript.delta"):
                    delta = msg.get("delta", "")
                    if delta:
                        if on_metadata is not None:
                            await on_metadata(TranscriptUpdate("assistant", delta, key=self._transcript_key(msg)))
                        await self.cbs.on_transcript("ai", delta, False)
                elif etype in ("response.audio_transcript.done", "response.output_audio_transcript.done"):
                    if on_metadata is not None:
                        await on_metadata(TranscriptUpdate(
                            "assistant", msg.get("transcript") or "", final=True,
                            key=self._transcript_key(msg), mode="snapshot",
                        ))
                    await self.cbs.on_transcript("ai", "", True)
                elif etype == "conversation.item.input_audio_transcription.delta":
                    if on_metadata is not None and msg.get("delta"):
                        await on_metadata(TranscriptUpdate("caller", msg["delta"], key=self._transcript_key(msg)))
                elif etype == "conversation.item.input_audio_transcription.completed":
                    transcript = msg.get("transcript") or ""
                    if on_metadata is not None:
                        await on_metadata(TranscriptUpdate(
                            "caller", transcript, final=True, key=self._transcript_key(msg), mode="snapshot",
                        ))
                    tr = transcript.strip()
                    if tr:
                        await self.cbs.on_transcript("caller", tr, True)
                elif etype == "response.function_call_arguments.done":
                    await self._handle_tool_call(msg)
                elif etype == "error":
                    err = msg.get("error", {})
                    # An invalid cancel can race with response.done; it does
                    # not invalidate the session. Other API errors are fatal.
                    if err.get("code") != "response_cancel_not_active":
                        raise RuntimeError(f"OpenAI error: {err.get('message', err)}")

        except asyncio.CancelledError:
            self._running = False
            raise
        except Exception as exc:
            reason = str(exc).replace(self.api_key, "[redacted]")
            logger.warning("OpenAI Realtime receive error: %s", reason)
        finally:
            if self._running:
                self._running = False
                if reason == "remote connection closed":
                    reason = f"remote connection closed: {self._ws.close_code} {self._ws.close_reason}"
                await self.cbs.on_disconnect(reason)

    @staticmethod
    def _transcript_key(msg: Dict[str, Any]) -> tuple | None:
        content_index = msg.get("content_index", 0)
        if msg.get("item_id"):
            return ("item", msg["item_id"], content_index)
        if msg.get("response_id"):
            return ("response", msg["response_id"], msg.get("output_index", 0), content_index)
        return None

    async def _handle_tool_call(self, msg: Dict[str, Any]) -> None:
        if not self._ws:
            return
        call_id = msg.get("call_id", "")
        name = msg.get("name", "")
        try:
            args = json.loads(msg.get("arguments") or "{}")
        except (json.JSONDecodeError, TypeError):
            args = {}
        if not isinstance(args, dict):
            args = {}
        result_text = await self.cbs.on_tool_call(name, args)

        if await self._send_json({
            "type": "conversation.item.create",
            "item": {
                "type": "function_call_output",
                "call_id": call_id,
                "output": result_text,
            },
        }):
            await self._send_json({"type": "response.create"})

    async def send_audio_16k(self, pcm16: bytes) -> None:
        if not self._ws or not self._running or not self._ready or not pcm16:
            return
        pcm24 = self._resampler_16_to_24.process(pcm16)
        if not pcm24:
            return
        await self._send_json({
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(pcm24).decode("ascii"),
        })

    async def cancel_response(self) -> None:
        if not self._ws or not self._running or not self._response_active:
            return
        self._response_active = False
        await self._send_json({"type": "response.cancel"})

    async def send_text_nudge(self, text: str) -> None:
        if not self._ws or not self._running or not self._ready or not text.strip():
            return
        if self._response_active:
            await self.cancel_response()
        if await self._send_json({
            "type": "conversation.item.create",
            "item": {
                "type": "message",
                "role": "user",
                "content": [{
                    "type": "input_text",
                    "text": f"[Whisper instruction from owner, speak naturally to the caller]: {text}",
                }],
            },
        }):
            await self._send_json({"type": "response.create"})

    async def stop(self) -> None:
        self._running = False
        self._ready = False
        self._response_active = False
        task, self._rx_task = self._rx_task, None
        if task and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self._ws:
            try:
                await asyncio.wait_for(self._ws.close(), 3.0)
            except Exception:
                pass
            self._ws = None
