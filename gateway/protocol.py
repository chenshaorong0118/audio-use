"""Wire protocol constants, command validation, language lock, and shared types."""

from __future__ import annotations

import json
import math
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from fastapi import WebSocket

from providers import SessionConfig, registry

WS_FRAME_UPLINK_CALLER = 0x01
WS_FRAME_DOWNLINK_AI = 0x02

CHUNK_FRAME_MS = 20
CHUNK_FRAME_BYTES = CHUNK_FRAME_MS * 32  # 20 ms * 16 kHz * 2 bytes = 640 B

TARGET_LEAD_MS = 650.0
BURST_STEP_S = 0.003
TAIL_IDLE_S = 0.060
UI_AUDIO_QUEUE_SIZE = 40
MAX_OUT_BYTES = 30 * 16000 * 2
WS_SEND_TIMEOUT = 1.0
MAX_WS_PAYLOAD = 64 * 1024

UDP_AUDIO_HDR = struct.Struct("<2sBBI")  # magic(2)='AU', type(1), flags(1), seq(4 LE)
UDP_MAGIC = b"AU"
UDP_TYPE_UPLINK = 0x01
UDP_TYPE_DOWNLINK = 0x02
UDP_TYPE_HELLO = 0x03
UDP_FLAG_FLUSH = 0x01

VALID_COMMANDS = (
    "start", "stop", "call_answered", "arm_call", "select_endpoint",
    "test_tone", "monitor", "interrupt", "nudge", "dtmf", "hook",
)
VALID_HOOK_ACTIONS = ("answer", "hangup", "center", "drop", "pulse", "mute")
VALID_GATE_MODES = ("auto_smart", "manual", "auto_mic")


@dataclass
class EndpointConn:
    endpoint_id: str
    ws: WebSocket
    status: Dict[str, Any] = field(default_factory=lambda: {"connected": True})
    previous_mic_active: Optional[bool] = None


def json_object(raw: str, *, max_payload: int = MAX_WS_PAYLOAD) -> Dict[str, Any]:
    if len(raw) > max_payload:
        raise ValueError("JSON frame too large")

    def invalid_constant(value: str) -> None:
        raise ValueError("Non-finite JSON number")

    def finite_float(value: str) -> float:
        result = float(value)
        if not math.isfinite(result):
            raise ValueError("Non-finite JSON number")
        return result

    data = json.loads(raw, parse_constant=invalid_constant, parse_float=finite_float)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def validate_options(options: Any) -> None:
    """Bounded, flat JSON options. Providers validate their own option semantics."""
    if not isinstance(options, dict) or len(options) > 32:
        raise ValueError("options must be a JSON object with at most 32 entries")
    for key, value in options.items():
        if not isinstance(key, str) or not key.strip() or len(key) > 64:
            raise ValueError("Invalid option name")
        if value is None or type(value) is bool:
            continue
        if isinstance(value, str) and len(value) <= 2048:
            continue
        if type(value) in (int, float) and abs(value) <= 1e15 and math.isfinite(value):
            continue
        raise ValueError("Option values must be short strings, finite numbers, booleans, or null")


def validate_command(data: Dict[str, Any]) -> None:
    cmd = data.get("cmd")
    if not isinstance(cmd, str) or cmd not in VALID_COMMANDS:
        raise ValueError("Unsupported command")
    for key in ("wait_for_answer", "ai_speak_first", "enabled"):
        if key in data and not isinstance(data[key], bool):
            raise ValueError(f"{key} must be boolean")
    for key in ("provider", "model", "voice", "system_prompt", "language",
                "gate_mode", "id", "text", "digits", "action"):
        if key in data and not isinstance(data[key], str):
            raise ValueError(f"{key} must be a string")
    if cmd == "start":
        if data.get("provider") not in registry.runnable_provider_ids():
            raise ValueError("Unsupported provider")
        desktop = registry.get_provider(data["provider"]).kind == "desktop_bridge"
        if (not desktop and not data.get("model", "").strip()) or len(data.get("model", "")) > 256:
            raise ValueError("Expected a model name of at most 256 characters")
        language = data.get("language", "zh").lower()
        # Accept common BCP-47 region/script tags while preserving our language locks.
        if language.startswith(("zh-", "en-")):
            parts = language.split("-")
            if all(part.isascii() and part.isalnum() and 1 <= len(part) <= 8 for part in parts[1:]):
                language = parts[0]
        if language not in ("zh", "en", "auto"):
            raise ValueError("Unsupported language")
        if "language" in data:
            data["language"] = language
        if data.get("gate_mode", "auto_smart") not in VALID_GATE_MODES:
            raise ValueError("Unsupported gate mode")
    if cmd == "start" and "options" in data:
        validate_options(data["options"])
    if cmd == "nudge":
        if data.get("timing", "now") not in ("now", "next_turn"):
            raise ValueError("Unsupported nudge timing")
        if data.get("scope", "session") not in ("next_turn", "session"):
            raise ValueError("Unsupported nudge scope")
    if cmd == "dtmf" and (
        len(data.get("digits", "")) > 64
        or any(ch not in "0123456789ABCDabcd*#," for ch in data.get("digits", ""))
    ):
        raise ValueError("Expected at most 64 DTMF digits")
    if cmd == "hook" and data.get("action") not in VALID_HOOK_ACTIONS:
        raise ValueError("Unsupported hook action")


def apply_language_lock(cfg: SessionConfig) -> SessionConfig:
    """Append concise language-lock guidance for noisy telephony lines."""
    if cfg.language == "zh":
        lang_guard = (
            "\n\n【严格语言与对话节奏锁定】对方全程讲中文普通话。无论电话音质有多模糊、声音多轻或带有口音/杂音，"
            "都绝对禁止切换到西班牙语、法语、英语或其他任何外语；全程严格只用自然中文普通话听懂并回复。"
            "每次回复务必简洁（1～2句、不超过5秒），说完立刻停顿等对方回应，绝不长篇大论。"
            "如果某一句话实在没听清，直接用中文自然问一句“不好意思刚才没听清，你再说一遍？”。"
        )
    elif cfg.language == "en":
        lang_guard = (
            "\n\n[Strict Language Lock] The caller is speaking English. "
            "Never switch to Spanish, French, or any other language even if the line is quiet or noisy. "
            "Always reply concisely in natural English."
        )
    else:
        return cfg

    return SessionConfig(
        provider=cfg.provider,
        model=cfg.model,
        voice=cfg.voice,
        system_prompt=cfg.system_prompt + lang_guard,
        language=cfg.language,
        options=cfg.options,
    )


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
