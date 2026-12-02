from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import json
from websockets.exceptions import ConnectionClosed
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict

if __package__ == "gateway.providers":
    from ..events import TranscriptUpdate
else:
    from events import TranscriptUpdate


@dataclass
class SessionConfig:
    provider: str  # "gemini" | "openai"
    model: str
    voice: str
    system_prompt: str
    language: str = "zh"  # "zh" | "en" | "auto"


@dataclass
class LiveCallbacks:
    on_audio_16k: Callable[[bytes], Awaitable[None]]
    on_flush: Callable[[], Awaitable[None]]
    on_transcript: Callable[[str, str, bool], Awaitable[None]]  # role, text, is_final
    on_tool_call: Callable[[str, Dict[str, Any]], Awaitable[str]]
    on_status: Callable[[str], Awaitable[None]]
    on_disconnect: Callable[[str], Awaitable[None]]
    on_transcript_metadata: Callable[[TranscriptUpdate], Awaitable[None]] | None = None


class LiveProvider(ABC):
    CONNECT_TIMEOUT = 15.0
    SEND_TIMEOUT = 5.0
    PROVIDES_TRANSCRIPT_METADATA = False

    def __init__(self, api_key: str, cfg: SessionConfig, cbs: LiveCallbacks) -> None:
        self.api_key = api_key
        self.cfg = cfg
        self.cbs = cbs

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
