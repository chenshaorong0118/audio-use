from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import json
from websockets.exceptions import ConnectionClosed
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Literal

if __package__ == "gateway.providers":
    from ..events import CommandStatus, TranscriptUpdate
else:
    from events import CommandStatus, TranscriptUpdate


@dataclass
class SessionConfig:
    provider: str  # Registered provider ID
    model: str
    voice: str
    system_prompt: str
    language: str = "zh"  # "zh" | "en" | "auto"
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class LiveCallbacks:
    on_audio_16k: Callable[[bytes], Awaitable[None]]
    on_flush: Callable[[], Awaitable[None]]
    on_transcript: Callable[[str, str, bool], Awaitable[None]]  # role, text, is_final
    on_tool_call: Callable[[str, Dict[str, Any]], Awaitable[str]]
    on_status: Callable[[str], Awaitable[None]]
    on_disconnect: Callable[[str], Awaitable[None]]
    on_transcript_metadata: Callable[[TranscriptUpdate], Awaitable[None]] | None = None
    on_audio_stream: Callable[[bytes, AudioStream], Awaitable[None]] | None = None
    on_nudge_status: Callable[[str, CommandStatus, str], None] | None = None


@dataclass(frozen=True)
class AudioStream:
    stream_epoch: int
    response_id: str | None = None
    item_id: str | None = None
    content_index: int | None = None


@dataclass(frozen=True)
class OutputAudio:
    stream: AudioStream
    pcm24_bytes: int

    @property
    def generated_audio_ms(self) -> int:
        return self.pcm24_bytes // 48


NudgeScope = Literal["next_turn", "session"]


ProviderKind = Literal["realtime_api", "tts_pipeline", "web_bridge", "desktop_bridge"]


@dataclass(frozen=True)
class ProviderCapabilities:
    duplex_audio: bool = True
    supports_barge_in: bool = True
    supports_nudge: bool = True
    supported_nudge_scopes: tuple[NudgeScope, ...] = ("next_turn", "session")
    supports_speak_text: bool = False
    supports_dtmf_tool: bool = True
    supports_system_prompt: bool = True
    requires_api_key: bool = True
    transport: str = "websocket"
    bypass_uplink_agc: bool = False


class NudgeScopeError(ValueError):
    def __init__(self, scope: str, supported_scopes: tuple[NudgeScope, ...]) -> None:
        self.scope = scope
        self.supported_scopes = list(supported_scopes)
        super().__init__(f"Unsupported nudge scope {scope!r}; supported_scopes={self.supported_scopes!r}")


@dataclass(frozen=True)
class Nudge:
    request_id: str
    text: str
    scope: NudgeScope
    deadline: float

    @property
    def instruction(self) -> str:
        return f"[Whisper instruction from owner, speak naturally to the caller]: {self.text}"


class LiveProvider(ABC):
    CAPABILITIES: ProviderCapabilities = ProviderCapabilities()
    CONNECT_TIMEOUT = 15.0
    SEND_TIMEOUT = 5.0
    PROVIDES_TRANSCRIPT_METADATA = False
    SUPPORTED_NUDGE_SCOPES: tuple[NudgeScope, ...] = ("next_turn", "session")

    def __init__(self, api_key: str, cfg: SessionConfig, cbs: LiveCallbacks) -> None:
        self.api_key = api_key
        self.cfg = cfg
        self.cbs = cbs
        self.stream_epoch = 0
        self.output_audio: OutputAudio | None = None
        self._cutting_output = False
        self._pending_nudges: dict[str, tuple[Nudge, asyncio.TimerHandle]] = {}
        self._nudge_lock = asyncio.Lock()

    def validate_nudge_scope(self, scope: NudgeScope) -> None:
        supported = self.CAPABILITIES.supported_nudge_scopes if self.CAPABILITIES.supports_nudge else ()
        if scope not in supported:
            raise NudgeScopeError(scope, supported)

    def begin_output_cut(self, stream_epoch: int) -> None:
        self.stream_epoch = stream_epoch
        self._cutting_output = True

    def end_output_cut(self) -> None:
        self._cutting_output = False

    async def cancel_output(self) -> bool:
        await self.cancel_response()
        return True

    async def reconcile_output(self, audio: OutputAudio | None, estimated_played_ms: int | None) -> bool:
        return True

    async def speak_text(self, text: str) -> bool:
        """Optional direct speech hook for TTS-capable engines."""
        raise NotImplementedError

    async def apply_nudge(self, nudge: Nudge) -> bool:
        raise NotImplementedError

    async def _emit_audio(self, pcm16: bytes, stream: AudioStream) -> None:
        if self._cutting_output or stream.stream_epoch != self.stream_epoch:
            return
        if self.cbs.on_audio_stream is not None:
            await self.cbs.on_audio_stream(pcm16, stream)
        else:
            await self.cbs.on_audio_16k(pcm16)

    def _nudge_safe(self) -> bool:
        return self._ready and self._running and not self._cutting_output

    async def _apply_deferred_nudge(self, nudge: Nudge) -> bool:
        raise NotImplementedError

    def _record_nudge(self, request_id: str, status: CommandStatus, detail: str) -> None:
        if self.cbs.on_nudge_status is not None:
            self.cbs.on_nudge_status(request_id, status, detail)

    def _discard_nudge(self, request_id: str, detail: str) -> None:
        pending = self._pending_nudges.pop(request_id, None)
        if pending is not None:
            pending[1].cancel()
            self._record_nudge(request_id, "accepted", detail)

    def _discard_pending_nudges(self) -> None:
        for request_id in tuple(self._pending_nudges):
            self._discard_nudge(request_id, "provider_stopped")

    async def defer_nudge(self, nudge: Nudge) -> CommandStatus:
        self.validate_nudge_scope(nudge.scope)
        loop = asyncio.get_running_loop()
        if loop.time() >= nudge.deadline:
            self._record_nudge(nudge.request_id, "accepted", "expired")
            return "accepted"
        timer = loop.call_at(nudge.deadline, self._discard_nudge, nudge.request_id, "expired")
        self._pending_nudges[nudge.request_id] = (nudge, timer)
        return (await self._drain_nudges(nudge.request_id)) or "accepted"

    async def _drain_nudges(self, request_id: str | None = None) -> CommandStatus | None:
        result = None
        async with self._nudge_lock:
            while self._pending_nudges and self._nudge_safe():
                key = next(iter(self._pending_nudges))
                nudge, timer = self._pending_nudges[key]
                if asyncio.get_running_loop().time() >= nudge.deadline:
                    self._discard_nudge(key, "expired")
                    continue
                del self._pending_nudges[key]
                timer.cancel()
                try:
                    sent = await self._apply_deferred_nudge(nudge)
                except asyncio.CancelledError:
                    self._record_nudge(key, "outcome_unknown", "send_cancelled")
                    raise
                status = "forwarded" if sent else "outcome_unknown"
                self._record_nudge(key, status, "context_sent" if sent else "send_failed")
                if key == request_id:
                    result = status
        return result

    async def _send_json(self, payload: Dict[str, Any]) -> bool:
        """A socket can close between the running check and the actual send."""
        ws = self._ws
        if ws is None or not self._running:
            return False
        try:
            await asyncio.wait_for(ws.send(json.dumps(payload)), self.SEND_TIMEOUT)
            return True
        except (ConnectionClosed, OSError, asyncio.TimeoutError):
            return False

    @abstractmethod
    async def start(self) -> None:
        ...

    @abstractmethod
    async def send_audio_16k(self, pcm16: bytes) -> None:
        ...

    @abstractmethod
    async def send_text_nudge(self, text: str) -> None:
        ...

    async def cancel_response(self) -> None:
        """Optional hook to cancel an in-flight model response on barge-in."""
        return None

    @abstractmethod
    async def stop(self) -> None:
        ...
