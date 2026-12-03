"""Google Gemini Live API (BidiGenerateContent WebSocket) provider adapter."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from typing import Any, Dict, Optional

import websockets

from audio_dsp import StreamingResampler
from .base import ProviderCapabilities, AudioStream, LiveCallbacks, LiveProvider, Nudge, NudgeScope, SessionConfig, TranscriptUpdate

from .realtime_url import CONNECT_OPTIONS, ProbeError, resolve_realtime_url, with_query_parameter

logger = logging.getLogger("callstick.gemini")

GEMINI_WS_PATH = (
    "/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
GEMINI_WS_ENDPOINT = f"wss://generativelanguage.googleapis.com{GEMINI_WS_PATH}"


def resolve_gemini_live_url(override: str | None = None) -> str:
    return resolve_realtime_url(override, "GEMINI_LIVE_URL", "GEMINI_BASE_URL",
                                GEMINI_WS_ENDPOINT, GEMINI_WS_PATH)


def _env_choice(name: str, default: str, allowed: set[str]) -> str:
    value = os.getenv(name, default).strip()
    return value if value in allowed else default


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


class GeminiLiveProvider(LiveProvider):
    """Bridges 16kHz PCM16 audio <-> Gemini Live API (16kHz in / 24kHz out)."""

    CAPABILITIES: ProviderCapabilities = ProviderCapabilities(supported_nudge_scopes=("session",))
    PROVIDES_TRANSCRIPT_METADATA = True
    SUPPORTED_NUDGE_SCOPES: tuple[NudgeScope, ...] = ("session",)

    def __init__(self, api_key: str, cfg: SessionConfig, cbs: LiveCallbacks) -> None:
        super().__init__(api_key, cfg, cbs)
        # Keep the endpoint paired with this session's key on dormant reconnects.
        self._endpoint = os.getenv("GEMINI_LIVE_URL") or os.getenv("GEMINI_BASE_URL") or ""
        self._ws: Optional[Any] = None
        self._rx_task: Optional[asyncio.Task[None]] = None
        self._running = False
        self._ready = False
        self._resampler_24_to_16 = StreamingResampler(24000, 16000)
        self._resumption_handle: Optional[str] = None
        self._turn_active = False
        self._turn_number = 0
        self._blocked_turn = False
        self._replacement_pending = False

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
            "realtimeInputConfig": {
                "automaticActivityDetection": {
                    "startOfSpeechSensitivity": _env_choice(
                        "GEMINI_VAD_START_SENSITIVITY", "START_SENSITIVITY_LOW",
                        {"START_SENSITIVITY_LOW", "START_SENSITIVITY_HIGH", "START_SENSITIVITY_UNSPECIFIED"},
                    ),
                    "endOfSpeechSensitivity": _env_choice(
                        "GEMINI_VAD_END_SENSITIVITY", "END_SENSITIVITY_HIGH",
                        {"END_SENSITIVITY_LOW", "END_SENSITIVITY_HIGH", "END_SENSITIVITY_UNSPECIFIED"},
                    ),
                    "prefixPaddingMs": _env_int("GEMINI_VAD_PREFIX_PADDING_MS", 200, 0, 1000),
                    "silenceDurationMs": _env_int("GEMINI_VAD_SILENCE_MS", 500, 200, 3000),
                },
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
        await self.stop()
        # A dormant session may no longer have a valid resumption handle.
        self._resumption_handle = None
        self._ready = False
        self._running = True
        try:
            await asyncio.wait_for(self._connect_once(), self.CONNECT_TIMEOUT)
        except BaseException:
            await self.stop()
            raise

    def _connect(self, endpoint: str, timeout: float):
        return websockets.connect(
            with_query_parameter(endpoint, "key", self.api_key),
            max_size=8 * 1024 * 1024, ping_interval=None,
            open_timeout=timeout, close_timeout=2.0, **CONNECT_OPTIONS,
        )

    async def _wait_for_setup(self, ws, *, probe: bool = False) -> None:
        # Gemini rejects realtimeInput/clientContent before setupComplete.
        while True:
            msg = json.loads(await ws.recv())
            if not isinstance(msg, dict):
                if probe:
                    raise ProbeError(None)
                raise RuntimeError("Gemini setup returned an invalid message")
            if "error" in msg:
                if probe:
                    raise ProbeError(msg["error"])
                raise RuntimeError(f"Gemini setup error: {msg['error']}")
            if "setupComplete" in msg:
                return

    async def probe_connection(self, timeout: float = 8.0, *, endpoint: str | None = None) -> None:
        async def handshake():
            ws = await self._connect(resolve_gemini_live_url(self._endpoint if endpoint is None else endpoint), timeout)
            try:
                await ws.send(json.dumps({"setup": {
                    "model": self._model_resource(), "generationConfig": {"responseModalities": ["AUDIO"]},
                }}))
                await self._wait_for_setup(ws, probe=True)
            finally:
                await ws.close()

        await asyncio.wait_for(handshake(), timeout)

    async def _connect_once(self) -> None:
        await self.cbs.on_status(f"Connecting Gemini Live ({self.cfg.model})...")
        self._ws = await self._connect(resolve_gemini_live_url(self._endpoint), self.CONNECT_TIMEOUT)
        self._resampler_24_to_16.reset()
        await self._ws.send(json.dumps(self._build_setup_msg()))
        await self._wait_for_setup(self._ws)
        self._ready = True
        await self.cbs.on_status(f"Gemini Live ready ({self.cfg.model})")
        self._rx_task = asyncio.create_task(self._recv_loop())

    async def _recv_loop(self) -> None:
        assert self._ws is not None
        reason = "remote connection closed"
        on_metadata = getattr(self.cbs, "on_transcript_metadata", None)
        caller_interim = False
        output_transcription_seen = False
        try:
            async for raw in self._ws:
                if not self._running:
                    break
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="ignore")
                msg = json.loads(raw)

                if "error" in msg:
                    raise RuntimeError(f"Gemini error: {msg['error']}")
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
                    self._turn_active = True
                    if not self._blocked_turn and not self._cutting_output:
                        await self._handle_tool_calls(msg["toolCall"])
                    continue

                sc = msg.get("serverContent")
                if not sc:
                    continue

                if sc.get("modelTurn") or sc.get("outputTranscription"):
                    self._turn_active = True
                    if self._cutting_output:
                        self._blocked_turn = True
                interrupted = bool(sc.get("interrupted"))
                if interrupted:
                    self._resampler_24_to_16.reset()
                    # Explicit cuts must discard the old turn through turnComplete.
                    # Caller barge-in only discards output from this packet.
                    self._blocked_turn = self._blocked_turn or self._cutting_output or self._replacement_pending
                    if not self._blocked_turn:
                        await self.cbs.on_flush()

                interim = sc.get("interimInputTranscription")
                if on_metadata is not None and interim and interim.get("text"):
                    caller_interim = True
                    await on_metadata(TranscriptUpdate("caller", interim["text"], mode="snapshot"))

                in_tr = sc.get("inputTranscription")
                if on_metadata is not None and in_tr:
                    final = in_tr.get("final", in_tr.get("finished", caller_interim)) is True
                    await on_metadata(TranscriptUpdate(
                        "caller", in_tr.get("text") or "", final=final,
                        mode="snapshot" if caller_interim or "final" in in_tr else "auto",
                    ))
                    caller_interim = not final and (caller_interim or "final" in in_tr)
                if in_tr and in_tr.get("text"):
                    await self.cbs.on_transcript("caller", in_tr["text"], False)

                out_tr = None if self._blocked_turn or interrupted else sc.get("outputTranscription")
                if out_tr:
                    text = out_tr.get("text") or ""
                    final = bool(out_tr.get("finished") or out_tr.get("final"))
                    if on_metadata is not None:
                        await on_metadata(TranscriptUpdate(
                            "assistant", text, final=final,
                            mode="auto" if output_transcription_seen and "final" not in out_tr else "snapshot",
                        ))
                    output_transcription_seen = output_transcription_seen or bool(text) or final
                if out_tr and out_tr.get("text"):
                    await self.cbs.on_transcript("ai", out_tr["text"], False)

                mt = None if self._blocked_turn or interrupted else sc.get("modelTurn")
                if mt:
                    stream = AudioStream(self.stream_epoch, response_id=f"gemini-{self._turn_number}")
                    for part in mt.get("parts", []):
                        inline = part.get("inlineData")
                        if inline and inline.get("data"):
                            mime = inline.get("mimeType", "")
                            if mime.startswith("audio/pcm"):
                                pcm24 = base64.b64decode(inline["data"])
                                pcm16 = self._resampler_24_to_16.process(pcm24)
                                if pcm16:
                                    await self._emit_audio(pcm16, stream)
                        elif part.get("text"):
                            if on_metadata is not None and not output_transcription_seen:
                                await on_metadata(TranscriptUpdate("assistant", part["text"]))
                            await self.cbs.on_transcript("ai", part["text"], False)

                if sc.get("turnComplete"):
                    self._turn_active = self._replacement_pending
                    self._replacement_pending = False
                    self._blocked_turn = False
                    self._turn_number += 1
                    self._resampler_24_to_16.reset()
                    if on_metadata is not None:
                        # Explicit input interim updates can outlast an output turn.
                        if not caller_interim:
                            await on_metadata(TranscriptUpdate("caller", "", final=True))
                        await on_metadata(TranscriptUpdate("assistant", "", final=True))
                    output_transcription_seen = False
                    await self.cbs.on_transcript("ai", "", True)
                    await self._drain_nudges()
                elif interrupted and not self._blocked_turn:
                    # Gemini may use interrupted as the sole terminal marker.
                    if output_transcription_seen:
                        if on_metadata is not None:
                            await on_metadata(TranscriptUpdate("assistant", "", final=True))
                        await self.cbs.on_transcript("ai", "", True)
                    output_transcription_seen = False
                    self._turn_number += 1
                    self._turn_active = False
                    await self._drain_nudges()

        except asyncio.CancelledError:
            self._running = False
            raise
        except Exception as exc:
            reason = str(exc).replace(self.api_key, "[redacted]")
            logger.warning("Gemini Live receive error: %s", reason)
        finally:
            if self._running:
                self._running = False
                if reason == "remote connection closed":
                    reason = f"remote connection closed: {self._ws.close_code} {self._ws.close_reason}"
                await self.cbs.on_disconnect(reason)

    async def _handle_tool_calls(self, tool_call: Dict[str, Any]) -> None:
        if not self._ws:
            return
        responses = []
        epoch = self.stream_epoch
        for fc in tool_call.get("functionCalls", []):
            call_id = fc.get("id", "")
            name = fc.get("name", "")
            args = fc.get("args") or {}
            if not isinstance(args, dict):
                args = {}
            result_text = await self.cbs.on_tool_call(name, args)
            if epoch != self.stream_epoch or self._cutting_output:
                return
            responses.append(
                {
                    "id": call_id,
                    "name": name,
                    "response": {"result": result_text},
                }
            )
        if responses:
            await self._send_json({"toolResponse": {"functionResponses": responses}})

    async def send_audio_16k(self, pcm16: bytes) -> None:
        if not self._ws or not self._running or not self._ready or not pcm16:
            return
        payload = {
            "realtimeInput": {
                "audio": {
                    "mimeType": "audio/pcm;rate=16000",
                    "data": base64.b64encode(pcm16).decode("ascii"),
                }
            }
        }
        await self._send_json(payload)

    async def send_text_nudge(self, text: str) -> None:
        if not self._ws or not self._running or not self._ready or not text.strip():
            return
        await self._send_nudge_text(f"[Whisper instruction from owner, speak naturally to the caller]: {text}")

    def begin_output_cut(self, stream_epoch: int) -> None:
        super().begin_output_cut(stream_epoch)
        self._blocked_turn = self._turn_active or self._blocked_turn
        self._resampler_24_to_16.reset()

    async def apply_nudge(self, nudge: Nudge) -> bool:
        self.validate_nudge_scope(nudge.scope)
        if not self._ready:
            return False
        self.end_output_cut()
        return await self._send_nudge_text(nudge.instruction)

    def _nudge_safe(self) -> bool:
        return super()._nudge_safe() and not self._turn_active and not self._blocked_turn

    async def _apply_deferred_nudge(self, nudge: Nudge) -> bool:
        return await self._send_nudge_text(nudge.instruction)

    async def _send_nudge_text(self, text: str) -> bool:
        payload = {
            "clientContent": {
                "turns": [
                    {
                        "role": "user",
                        "parts": [
                            {
                                "text": text,
                            }
                        ],
                    }
                ],
                "turnComplete": True,
            }
        }
        # ClientContent interrupts conversational generation. Keep the old
        # turn blocked through its terminal marker, including after interrupted.
        was_active = self._turn_active
        self._replacement_pending = self._blocked_turn
        self._turn_active = True
        sent = await self._send_json(payload)
        if not sent:
            self._replacement_pending = False
            self._turn_active = was_active
        return sent

    async def stop(self) -> None:
        self._running = False
        self._ready = False
        self.end_output_cut()
        self._turn_active = False
        self._blocked_turn = False
        self._replacement_pending = False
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
