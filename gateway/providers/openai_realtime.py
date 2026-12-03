"""OpenAI Realtime API WebSocket provider adapter (gpt-realtime-2.1 / mini)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from typing import Any, Dict, Optional
from uuid import uuid4

import websockets

from audio_dsp import StreamingResampler
from .base import ProviderCapabilities, AudioStream, LiveCallbacks, LiveProvider, Nudge, OutputAudio, SessionConfig, TranscriptUpdate
from .realtime_url import CONNECT_OPTIONS, ProbeError, resolve_realtime_url, with_query_parameter

logger = logging.getLogger("callstick.openai")

OPENAI_REALTIME_URL = "wss://api.openai.com/v1/realtime"


def resolve_openai_realtime_url(override: str | None = None) -> str:
    return resolve_realtime_url(override, "OPENAI_REALTIME_URL", "OPENAI_BASE_URL",
                                OPENAI_REALTIME_URL, "/v1/realtime")


class OpenAIRealtimeProvider(LiveProvider):
    """Bridges 16kHz PCM16 audio <-> OpenAI Realtime API (24kHz PCM16 both ways)."""

    CAPABILITIES: ProviderCapabilities = ProviderCapabilities()
    PROVIDES_TRANSCRIPT_METADATA = True

    def __init__(self, api_key: str, cfg: SessionConfig, cbs: LiveCallbacks) -> None:
        super().__init__(api_key, cfg, cbs)
        # Keep the endpoint paired with this session's key on dormant reconnects.
        self._endpoint = os.getenv("OPENAI_REALTIME_URL") or os.getenv("OPENAI_BASE_URL") or ""
        self._ws: Optional[Any] = None
        self._rx_task: Optional[asyncio.Task[None]] = None
        self._running = False
        self._ready = False
        self._response_active = False
        self._response_id: str | None = None
        self._response_epoch = self.stream_epoch
        self._waiting_for_response = False
        self._expected_nudge_epoch: int | None = None
        self._caller_speaking = False
        self._next_context: list[str] = []
        self._response_context: list[str] = []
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

    def _connect(self, endpoint: str, timeout: float):
        return websockets.connect(
            with_query_parameter(endpoint, "model", self.cfg.model),
            additional_headers={"Authorization": f"Bearer {self.api_key}"},
            max_size=8 * 1024 * 1024,
            ping_interval=None,
            open_timeout=timeout, close_timeout=2.0, **CONNECT_OPTIONS,
        )

    async def probe_connection(self, timeout: float = 8.0, *, endpoint: str | None = None) -> None:
        async def handshake():
            ws = await self._connect(resolve_openai_realtime_url(self._endpoint if endpoint is None else endpoint), timeout)
            try:
                while True:
                    msg = json.loads(await ws.recv())
                    if msg.get("type") == "error":
                        raise ProbeError(msg.get("error"))
                    if msg.get("type") in ("session.created", "session.updated"):
                        return
            finally:
                await ws.close()

        await asyncio.wait_for(handshake(), timeout)

    async def _connect_once(self) -> None:
        await self.cbs.on_status(f"Connecting OpenAI Realtime ({self.cfg.model})...")
        self._ws = await self._connect(resolve_openai_realtime_url(self._endpoint), self.CONNECT_TIMEOUT)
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
                    response = msg.get("response") or {}
                    self._response_id = response.get("id")
                    self._waiting_for_response = False
                    if (self._expected_nudge_epoch is not None
                            and (response.get("metadata") or {}).get("audio_use_epoch") == str(self._expected_nudge_epoch)):
                        self._expected_nudge_epoch = None
                        self._response_epoch = self.stream_epoch
                    elif not self._cutting_output and self._expected_nudge_epoch is None:
                        self._response_epoch = self.stream_epoch
                    else:
                        self._response_epoch = -1
                    self._response_context, self._next_context = self._next_context, []
                elif etype == "response.done":
                    response_id = (msg.get("response") or {}).get("id")
                    if not response_id or response_id == self._response_id:
                        self._response_active = False
                        context, self._response_context = self._response_context, []
                        for item_id in context:
                            await self._send_json({"type": "conversation.item.delete", "item_id": item_id})
                        await self._drain_nudges()
                elif etype == "input_audio_buffer.speech_started":
                    # Barge-in detected: cancel active response + immediately clear playback queue
                    self._caller_speaking = True
                    self._resampler_24_to_16.reset()
                    if not self._cutting_output:
                        await self.cancel_response()
                        await self.cbs.on_flush()
                elif etype in ("input_audio_buffer.speech_stopped", "input_audio_buffer.committed"):
                    self._caller_speaking = False
                elif etype in ("response.audio.delta", "response.output_audio.delta"):
                    b64 = msg.get("delta", "")
                    response_id = msg.get("response_id") or self._response_id
                    if (b64 and not self._cutting_output and self._response_epoch == self.stream_epoch
                            and self._expected_nudge_epoch is None
                            and (self._response_id is None or response_id == self._response_id)):
                        pcm24 = base64.b64decode(b64)
                        index = msg.get("content_index", 0)
                        item_id = msg.get("item_id")
                        stream = AudioStream(
                            self.stream_epoch, response_id,
                            item_id if isinstance(item_id, str) and item_id.strip() else None,
                            index if type(index) is int and index >= 0 else None,
                        )
                        previous = self.output_audio
                        if previous is not None and previous.stream == stream:
                            generated = previous.pcm24_bytes
                        else:
                            self._resampler_24_to_16.reset()
                            generated = 0
                        self.output_audio = OutputAudio(stream, generated + len(pcm24))
                        pcm16 = self._resampler_24_to_16.process(pcm24)
                        if pcm16:
                            await self._emit_audio(pcm16, stream)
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
                    if not self._cutting_output and self._response_epoch == self.stream_epoch:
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
        epoch = self.stream_epoch
        result_text = await self.cbs.on_tool_call(name, args)
        if epoch != self.stream_epoch or self._cutting_output:
            return

        if await self._send_json({
            "type": "conversation.item.create",
            "item": {
                "type": "function_call_output",
                "call_id": call_id,
                "output": result_text,
            },
        }):
            await self._create_response()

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
        await self.cancel_output()

    async def cancel_output(self) -> bool:
        if not self._ws or not self._running or not self._response_active:
            return True
        self._response_active = False
        self._response_epoch = -1
        payload = {"type": "response.cancel"}
        if self._response_id:
            payload["response_id"] = self._response_id
        return await self._send_json(payload)

    def begin_output_cut(self, stream_epoch: int) -> None:
        super().begin_output_cut(stream_epoch)
        self._expected_nudge_epoch = None
        self._resampler_24_to_16.reset()

    async def reconcile_output(self, audio: OutputAudio | None, estimated_played_ms: int | None) -> bool:
        if self.output_audio is audio:
            self.output_audio = None
        if audio is None or not audio.stream.item_id or audio.stream.content_index is None:
            return True
        return await self._send_json({
            "type": "conversation.item.truncate",
            "item_id": audio.stream.item_id,
            "content_index": audio.stream.content_index,
            "audio_end_ms": min(audio.generated_audio_ms, max(0, estimated_played_ms or 0)),
        })

    async def _create_response(self, response: Dict[str, Any] | None = None) -> bool:
        payload: Dict[str, Any] = {"type": "response.create"}
        if response is not None:
            payload["response"] = response
        self._waiting_for_response = True
        sent = await self._send_json(payload)
        if not sent:
            self._waiting_for_response = False
        return sent

    async def _insert_nudge(self, text: str, *, item_id: str | None = None) -> bool:
        item: Dict[str, Any] = {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        }
        if item_id is not None:
            item["id"] = item_id
        return await self._send_json({"type": "conversation.item.create", "item": item})

    async def apply_nudge(self, nudge: Nudge) -> bool:
        self.validate_nudge_scope(nudge.scope)
        if not self._ready:
            return False
        response: Dict[str, Any] = {"metadata": {"audio_use_epoch": str(self.stream_epoch)}}
        item_id = None
        if nudge.scope == "next_turn":
            response["instructions"] = f"{self.cfg.system_prompt}\n\n{nudge.instruction}"
            item_id = f"item_{uuid4().hex}"
            self._next_context.append(item_id)
        elif not await self._insert_nudge(nudge.instruction):
            return False
        sent = False
        try:
            if item_id is not None and not await self._insert_nudge(
                f"For the next reply only: {nudge.instruction}", item_id=item_id,
            ):
                return False
            self._expected_nudge_epoch = self.stream_epoch
            self.end_output_cut()
            sent = await self._create_response(response)
            return sent
        finally:
            if not sent:
                self._expected_nudge_epoch = None
                self._waiting_for_response = False
                if item_id is not None:
                    for context in (self._next_context, self._response_context):
                        if item_id in context:
                            context.remove(item_id)
                    await self._send_json({"type": "conversation.item.delete", "item_id": item_id})

    def _nudge_safe(self) -> bool:
        return (super()._nudge_safe() and not self._response_active
                and not self._waiting_for_response and not self._caller_speaking)

    async def _apply_deferred_nudge(self, nudge: Nudge) -> bool:
        if nudge.scope == "session":
            return await self._insert_nudge(nudge.instruction)
        # Semantic VAD still owns the next response. Remove this context item
        # after the one response that could use it.
        item_id = f"item_{uuid4().hex}"
        self._next_context.append(item_id)
        sent = await self._insert_nudge(f"For the next reply only: {nudge.instruction}", item_id=item_id)
        if not sent and item_id in self._next_context:
            self._next_context.remove(item_id)
        return sent

    async def send_text_nudge(self, text: str) -> None:
        if not self._ws or not self._running or not self._ready or not text.strip():
            return
        if self._response_active:
            await self.cancel_response()
        if await self._insert_nudge(f"[Whisper instruction from owner, speak naturally to the caller]: {text}"):
            await self._create_response()

    async def stop(self) -> None:
        self._running = False
        self._ready = False
        self.end_output_cut()
        self._response_active = False
        self._response_id = None
        self._response_epoch = self.stream_epoch
        self.output_audio = None
        self._waiting_for_response = False
        self._expected_nudge_epoch = None
        self._caller_speaking = False
        self._next_context.clear()
        self._response_context.clear()
        self._discard_pending_nudges()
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
