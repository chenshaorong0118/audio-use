"""Validate call targets and hand them to native handlers without UI automation."""

from __future__ import annotations

import os
import platform
import re
import subprocess
import threading
import time
import unicodedata
from typing import get_args
from urllib.parse import urlparse

from .client import AgentError
from .schemas import DialChannel, JsonObject

LAUNCH_COOLDOWN_SECONDS = 60.0
_launch_lock = threading.Lock()
_launch_times: dict[tuple[str, str], float] = {}


def reset_launch_cooldown() -> None:
    """Clear this process's native-handler launch history (primarily for tests)."""
    with _launch_lock:
        _launch_times.clear()


def _launch_uri(channel: DialChannel, uri: str, system: str) -> bool:
    # Hold the lock through launch so concurrent callers cannot open two prompts.
    with _launch_lock:
        now = time.monotonic()
        expired = [key for key, launched_at in _launch_times.items()
                   if now - launched_at >= LAUNCH_COOLDOWN_SECONDS]
        for key in expired:
            del _launch_times[key]
        key = (channel, uri)
        if key in _launch_times:
            return False
        try:
            if system == "Darwin":
                subprocess.run(["open", uri], check=True)
            elif system == "Windows":
                os.startfile(uri)
            elif system == "Linux":
                subprocess.run(["xdg-open", uri], check=True)
            else:
                raise AgentError("dial", "No native URL handler is supported on this platform")
        except (OSError, subprocess.SubprocessError, AttributeError) as exc:
            raise AgentError("dial", f"Could not open the native URL handler: {exc}") from None
        _launch_times[key] = time.monotonic()
        return True


def _clean_target(target: str, limit: int) -> str:
    if (not isinstance(target, str) or not target.strip() or len(target) > limit
            or any(unicodedata.category(char).startswith("C") for char in target)):
        raise AgentError("dial", f"Target must be non-empty, contain no control characters, and be at most {limit} characters")
    return target.strip()


def _call_handle(target: str, *, email_allowed: bool) -> str:
    if email_allowed and "@" in target:
        # Deliberately restrict handles to URI-safe ASCII; no query or shell syntax.
        local, _, domain = target.partition("@")
        if (not re.fullmatch(r"[A-Za-z0-9_+.-]+", local) or local.startswith(".")
                or local.endswith(".") or ".." in local or len(local) > 64
                or not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", domain)
                or any(label.startswith("-") or label.endswith("-") or len(label) > 63
                       for label in domain.split("."))):
            raise AgentError("dial", "Invalid FaceTime email handle")
        return target
    if not re.fullmatch(r"\+?[0-9 ()-]+", target):
        raise AgentError("dial", "Use a phone number containing only digits, a leading +, spaces, hyphens, or parentheses")
    cleaned = re.sub(r"[ ()-]", "", target)
    if not 3 <= len(cleaned.lstrip("+")) <= 15:
        raise AgentError("dial", "Phone number must contain 3 to 15 digits")
    return cleaned


def prepare_dial(
    channel: DialChannel, target: str, *, launch: bool = False, platform_name: str | None = None,
) -> JsonObject:
    """Preview safe call setup, optionally opening a native URL handler (never WeChat)."""
    if channel not in get_args(DialChannel):
        raise AgentError("dial", "Unsupported dial channel")
    if type(launch) is not bool:
        raise AgentError("dial", "launch must be a boolean")
    target = _clean_target(target, 1024 if channel == "meeting" else 128)
    system = platform.system() if platform_name is None else platform_name
    playback = "AudioUse Virtual Sink" if system == "Darwin" else "CABLE Input" if system == "Windows" else None
    preset = "wechat" if channel == "wechat" else "meeting" if channel == "meeting" else "phone"
    result: JsonObject = {
        "channel": channel, "target": target, "launched": False,
        "recommended_playback_device": playback, "recommended_preset": preset,
        "automation_mode": "human_in_the_loop" if channel == "wechat" else "url_scheme_handover",
        "anti_bot_risk": channel == "wechat",
    }
    if channel == "wechat":
        human_action = (
            f"Manually click Voice Call / Accept for {target} in WeChat with the microphone set to "
            "AudioUse Virtual Mic (CABLE Output on Windows). WeChat enforces anti-automation risk controls; "
            "Audio Use never launches or clicks its UI, even with launch=True."
        )
        result.update({
            "human_action_required": human_action,
            "steps": [
                'Pre-bind audio_desktop_start with preset="wechat" and '
                f"playback_device={playback!r}; retain its endpoint_id.",
                'Start the AI session on that endpoint with wait_for_answer=True and gate_mode="auto_smart".',
                human_action,
            ],
        })
        return result

    if channel == "meeting":
        try:
            parsed = urlparse(target)
            valid = parsed.scheme == "https" and bool(parsed.netloc) and bool(parsed.hostname)
            parsed.port  # Reject malformed ports as well as malformed IPv6 addresses.
        except ValueError:
            valid = False
        if not valid or any(char.isspace() for char in target) or "\\" in target:
            raise AgentError("dial", "Meeting target must be a valid https:// URL with a host")
        uri = target
    else:
        handle = _call_handle(target, email_allowed=channel != "phone")
        scheme = {"phone": "tel", "facetime": "facetime", "facetime_audio": "facetime-audio"}[channel]
        uri = f"{scheme}:{handle}"
    result.update({
        "uri": uri,
        "human_action_required": (
            "Pass launch=True to safely open the OS native URL handler, or open the URI directly; "
            "confirm the call/join button once in the native app."
        ),
    })
    if system == "Darwin" and channel in ("phone", "facetime", "facetime_audio"):
        guidance = (
            "Pick ONLY ONE dial path: launch=True spawns a system-level confirmation banner outside "
            "the Phone.app (com.apple.mobilephone) accessibility tree; confirm that system banner. "
            "OR use launch=False and click Call in the native app UI. Never do both. "
            "Do not re-dial once audio_read shows gate_state=='open' or live audio."
        )
        result.update({
            "human_action_required": guidance,
            "dial_guidance": (
                "ONLY ONE path: launch=True confirms a system-level banner outside Phone.app "
                "(com.apple.mobilephone)'s accessibility tree; OR launch=False clicks Call in the native app UI. Never both."
            ),
        })
    if launch:
        if not _launch_uri(channel, uri, system):
            result.update({
                "already_launched": True, "duplicate_launch_suppressed": True,
                "human_action_required": (
                    "Duplicate launch suppressed during the cooldown. Confirm the existing system banner/native "
                    "handler prompt or inspect the current call; do not dial again or switch dial paths. "
                    + str(result["human_action_required"])
                ),
            })
            return result
        result["launched"] = True
        if "dial_guidance" not in result:
            result["human_action_required"] = "Confirm the call/join button once in the native app; handler launch does not verify call state."
    return result
