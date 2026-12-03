"""Provider metadata and factories; discovery never returns credentials or factories."""

from __future__ import annotations

import os
import re
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Literal

from .base import LiveCallbacks, LiveProvider, ProviderCapabilities, ProviderKind, SessionConfig
from .gemini_live import GeminiLiveProvider
from .openai_realtime import OpenAIRealtimeProvider
from .desktop_voice_bridge import DesktopVoiceBridgeProvider

ProviderFactory = Callable[[str, SessionConfig, LiveCallbacks], LiveProvider]


@dataclass(frozen=True)
class ProviderSpec:
    provider_id: str
    name: str
    kind: ProviderKind = "realtime_api"
    factory: ProviderFactory | None = field(default=None, repr=False)
    env_key: str | None = None
    models: tuple[str, ...] = ()
    voices: tuple[str, ...] = ()
    default_model: str = ""
    default_voice: str = ""
    capabilities: ProviderCapabilities = field(default_factory=ProviderCapabilities)
    option_schema: dict[str, Any] = field(default_factory=dict)
    available: bool = True
    status: Literal["ready", "unconfigured", "planned"] = "ready"


@dataclass(frozen=True)
class ProviderDescriptor:
    spec: ProviderSpec
    configured: bool

    def to_public_dict(self) -> dict[str, Any]:
        spec = self.spec
        available = spec.available and spec.factory is not None and spec.status != "planned"
        return {
            "id": spec.provider_id, "name": spec.name, "kind": spec.kind,
            "models": list(spec.models), "voices": list(spec.voices),
            "default_model": spec.default_model, "default_voice": spec.default_voice,
            "capabilities": {**asdict(spec.capabilities),
                             "supported_nudge_scopes": list(spec.capabilities.supported_nudge_scopes)},
            "transport": spec.capabilities.transport, "option_schema": deepcopy(spec.option_schema),
            "configured": self.configured, "available": available,
            "status": "planned" if not available else "ready" if self.configured else "unconfigured",
        }


class ProviderRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, ProviderSpec] = {}

    def register_provider(self, spec: ProviderSpec, *, replace: bool = False) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", spec.provider_id):
            raise ValueError("Invalid provider ID")
        if spec.kind not in ("realtime_api", "tts_pipeline", "web_bridge", "desktop_bridge"):
            raise ValueError("Invalid provider kind")
        previous = self._specs.get(spec.provider_id)
        if previous is not None and previous.status != "planned" and not replace:
            raise ValueError("Provider already registered")
        if spec.factory is not None and not callable(spec.factory):
            raise ValueError("Provider factory must be callable")
        self._specs[spec.provider_id] = spec

    def get_provider(self, provider_id: str) -> ProviderSpec:
        try:
            return self._specs[provider_id]
        except KeyError:
            raise ValueError(f"Unknown provider: {provider_id}") from None

    def list_providers(self, include_planned: bool = True) -> list[ProviderDescriptor]:
        return [ProviderDescriptor(spec, not spec.capabilities.requires_api_key or bool(
            os.getenv(spec.env_key, "").strip() if spec.env_key else ""
        )) for spec in self._specs.values() if include_planned or (
            spec.available and spec.factory is not None and spec.status != "planned"
        )]

    def list_public_providers(self, include_planned: bool = True) -> list[dict[str, Any]]:
        return [item.to_public_dict() for item in self.list_providers(include_planned)]

    def runnable_provider_ids(self) -> tuple[str, ...]:
        # Missing credentials do not remove a supported engine from command validation.
        return tuple(spec.provider_id for spec in self._specs.values()
                     if spec.available and spec.factory is not None and spec.status != "planned")

    def create_provider(self, cfg: SessionConfig, cbs: LiveCallbacks) -> LiveProvider:
        spec = self.get_provider(cfg.provider)
        if cfg.provider not in self.runnable_provider_ids():
            raise ValueError(f"Provider is planned or unavailable: {cfg.provider}")
        assert spec.factory is not None
        key = os.getenv(spec.env_key, "").strip() if spec.env_key else ""
        return spec.factory(key, cfg, cbs)


def builtin_registry() -> ProviderRegistry:
    result = ProviderRegistry()
    for provider_id, name, factory, env_key, models, voices, model_env, voice_env, voice in (
        ("gemini", "Google Gemini Live API", GeminiLiveProvider, "GEMINI_API_KEY",
         ("gemini-3.8-live", "gemini-3.1-flash-live-preview", "gemini-2.5-flash-native-audio-latest"),
         ("Aoede", "Puck", "Kore", "Leda", "Zephyr", "Charon", "Fenrir", "Orus"),
         "GEMINI_LIVE_MODEL", "GEMINI_VOICE", "Puck"),
        ("openai", "OpenAI Realtime API", OpenAIRealtimeProvider, "OPENAI_API_KEY",
         ("gpt-realtime-2.1", "gpt-realtime-2.1-mini", "gpt-realtime"),
         ("marin", "cedar", "coral", "sage", "shimmer", "ballad", "ash", "verse", "alloy", "echo"),
         "OPENAI_REALTIME_MODEL", "OPENAI_VOICE", "marin"),
    ):
        result.register_provider(ProviderSpec(
            provider_id, name, factory=factory, env_key=env_key, models=models, voices=voices,
            default_model=os.getenv(model_env, models[0]), default_voice=os.getenv(voice_env, voice),
            capabilities=factory.CAPABILITIES,
        ))
    result.register_provider(ProviderSpec(
        "tts_pipeline", "Custom TTS / STT+LLM+TTS Pipeline", kind="tts_pipeline", available=False, status="planned",
        capabilities=ProviderCapabilities(supports_speak_text=True, requires_api_key=False, transport="tts_pipeline"),
        option_schema={"type": "object", "properties": {
            key: {"type": "string", "maxLength": 2048} for key in
            ("tts_backend", "tts_endpoint", "tts_voice_id", "llm_model")
        }, "additionalProperties": False},
    ))
    for provider_id, name in (("web_chatgpt", "Web ChatGPT Voice Bridge"), ("web_gemini", "Web Gemini Live Bridge")):
        result.register_provider(ProviderSpec(
            provider_id, name, kind="web_bridge", available=False, status="planned",
            capabilities=ProviderCapabilities(requires_api_key=False, supports_dtmf_tool=False,
                                              transport="browser_bridge"),
            option_schema={"type": "object", "properties": {
                "bridge_channel": {"type": "string", "maxLength": 2048},
                "browser_origin": {"type": "string", "maxLength": 2048},
                "dom_transcript_sync": {"type": "boolean"},
            }, "additionalProperties": False},
        ))
    result.register_provider(ProviderSpec(
        "desktop_voice", "Desktop Voice Bridge", kind="desktop_bridge",
        factory=DesktopVoiceBridgeProvider, capabilities=DesktopVoiceBridgeProvider.CAPABILITIES,
        option_schema=DesktopVoiceBridgeProvider.OPTION_SCHEMA,
    ))
    return result


registry = builtin_registry()
