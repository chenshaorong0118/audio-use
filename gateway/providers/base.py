from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict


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


class LiveProvider(ABC):
    def __init__(self, api_key: str, cfg: SessionConfig, cbs: LiveCallbacks) -> None:
        self.api_key = api_key
        self.cfg = cfg
        self.cbs = cbs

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
