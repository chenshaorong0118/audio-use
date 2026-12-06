"""Optional Call Answer Gate & uplink lifecycle mixin for telephony calls.

Separates outgoing-ringtone filtering, answer detection, auto-rearm on idle
heartbeats, and armed-sleep provider reconnection from the core Audio Use hub.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Literal, Optional

from protocol import CHUNK_FRAME_BYTES, CHUNK_FRAME_MS
from providers import LiveProvider

logger = logging.getLogger("audiouse.gate")

OPENING_NUDGE = "电话刚刚接通，现在请立刻自然地开口说你的第一句开场白。"
DESKTOP_OPENING_NUDGE = "电话已接通，请开口。"


def opening_nudge_text(capabilities: Any) -> str:
    if getattr(capabilities, "transport", None) == "desktop_audio":
        return DESKTOP_OPENING_NUDGE
    return OPENING_NUDGE


class CallGateMixin:
    """Provides armed/live call gating and uplink audio routing for CallHub."""

    def _reset_answer_detector(self: Any) -> None:
        self.answer_detector.reset()
        self._answer_pending.clear()
        self._answer_frame_time = None
        self._auto_answer_generation = None

    async def forward_uplink(
        self: Any,
        pcm16: bytes,
        generation: Optional[int] = None,
        timestamp: Optional[float] = None,
    ) -> None:
        """Monitor all audio; detect answers before opening the AI uplink gate."""
        if not pcm16:
            return
        if generation is None:
            generation = self._call_generation
        if timestamp is None:
            timestamp = asyncio.get_running_loop().time()
        await self.broadcast_caller_monitor(pcm16)
        async with self._uplink_lock:
            if not self.provider or generation not in (self._call_generation, self._auto_answer_generation):
                return
            if self.call_state == "live":
                await self._send_live_uplink(pcm16, generation)
                return
            if self.call_state != "armed" or self.gate_mode != "auto_smart":
                return
            ep = self.active_endpoint
            if ep and ep.status.get("mic_active") is False:
                self._reset_answer_detector()
                return
            # Detect on raw audio; AGC must never lift faint noise over the
            # answer threshold. Only confirmed speech is amplified for the AI.
            self._answer_pending.extend(pcm16)
            offset = 0
            while len(self._answer_pending) >= CHUNK_FRAME_BYTES:
                frame = bytes(self._answer_pending[:CHUNK_FRAME_BYTES])
                del self._answer_pending[:CHUNK_FRAME_BYTES]
                frame_time = timestamp + offset * CHUNK_FRAME_MS / 1000
                if self._answer_frame_time is not None:
                    # UDP/WS can deliver several contiguous frames in a burst.
                    frame_time = max(frame_time, self._answer_frame_time + 0.02)
                self._answer_frame_time = frame_time
                offset += 1
                reason = self.answer_detector.process(frame, frame_time)
                if reason:
                    preroll = self.answer_detector.take_preroll()
                    activated = await self.activate_call(reason, generation=generation, preroll=preroll)
                    if activated and self.provider and self.call_state == "live":
                        # Trigger frame was included in preroll. Preserve the
                        # rest of a coalesced WS packet exactly once.
                        tail = bytes(self._answer_pending)
                        self._answer_pending.clear()
                        if tail:
                            await self._send_live_uplink(tail, generation)
                    return

    async def _send_live_uplink(self: Any, pcm16: bytes, generation: int) -> None:
        # Lock order is always uplink -> lifecycle. Lifecycle never waits for
        # the uplink lock, including when a detector activates a sleeping AI.
        async with self._lock:
            if (
                self.provider
                and self.call_state == "live"
                and generation in (self._call_generation, self._auto_answer_generation)
            ):
                await self.provider.send_audio_16k(
                    pcm16 if self.bypass_uplink_agc else self.uplink_agc.process(pcm16, ai_playing=self.is_ai_playing())
                )

    async def handle_heartbeat(self: Any, ep_id: str, data: Dict[str, Any]) -> None:
        for key in ("mic_active", "spk_active", "usb_mounted"):
            if key in data and not isinstance(data[key], bool):
                return
        if any(
            isinstance(value, (dict, list)) or (isinstance(value, str) and len(value) > 1024)
            for value in data.values()
        ):
            return
        ep = self.endpoints.get(ep_id)
        if not ep:
            return
        data = {**data, "connected": True}
        ep.status.update(data)
        previous = ep.previous_mic_active
        if "mic_active" in data:
            ep.previous_mic_active = bool(data["mic_active"])
            if ep_id == self.active_endpoint_id and previous is False and ep.previous_mic_active:
                self._reset_answer_detector()
                if self.call_state == "armed":
                    self._call_generation += 1
                if self.call_state == "armed" and self.gate_mode == "auto_mic":
                    await self.activate_call("mic_active")
        if ep_id == self.active_endpoint_id and self.wait_for_answer and self.call_state == "live":
            if data.get("spk_active") is True or data.get("mic_active") is True:
                self._hardware_was_active = True
                self._hardware_idle_since = None
            elif data.get("spk_active") is False and data.get("mic_active") is False:
                now = asyncio.get_running_loop().time()
                if self._hardware_was_active:
                    if self._hardware_idle_since is None:
                        self._hardware_idle_since = now
                    elif now - self._hardware_idle_since >= 4.0:
                        await self.arm_call()
                        await self.broadcast_ui(
                            {"type": "status", "message": "检测到通话已结束，已自动重新静音等待下一通"}
                        )
            else:
                # An incomplete heartbeat cannot prove continuous hardware idle.
                self._hardware_idle_since = None
        self.telemetry.on_heartbeat(ep_id, data)
        await self.broadcast_devices()

    async def _set_call_state(
        self: Any,
        state: Literal["idle", "armed", "live"],
        trigger: Optional[str] = None,
    ) -> None:
        self.call_state = state
        self.registry.set_gate({"idle": "closed", "armed": "armed", "live": "open"}[state])
        self._hardware_idle_since = None
        ep = self.active_endpoint
        self._hardware_was_active = bool(
            state == "live"
            and ep
            and (ep.status.get("mic_active") is True or ep.status.get("spk_active") is True)
        )
        self._call_generation += 1
        if state != "live":
            # Clear queued speech before yielding to the pacer or notifying clients.
            await self.send_flush()
        payload = {"type": "call_state", "state": state}
        if trigger is not None:
            payload["trigger"] = trigger
        self.telemetry.on_provider_event("call_state", payload)
        await self.broadcast_ui(payload)

    async def activate_call(
        self: Any,
        trigger: str,
        *,
        generation: Optional[int] = None,
        preroll: bytes = b"",
    ) -> bool:
        expected_generation = self._call_generation if generation is None else generation
        async with self._lock:
            if self.call_state != "armed" or self.provider is None:
                return False
            if expected_generation != self._call_generation:
                return False
            ep = self.active_endpoint
            if trigger.startswith("auto_") and ep and ep.status.get("mic_active") is False:
                return False
            if self._provider_needs_reconnect:
                try:
                    await self.provider.start()
                    self._provider_needs_reconnect = False
                    session = self.registry.active
                    if session is not None:
                        self.registry.set_ready(session.session_id)
                    await self.broadcast_ui({"type": "provider_sleep", "sleeping": False})
                except BaseException as exc:
                    await self._stop_session_locked(failed=not isinstance(exc, asyncio.CancelledError))
                    await self.broadcast_ui({"type": "session", "active": False})
                    raise
            ep = self.active_endpoint
            if expected_generation != self._call_generation:
                return False
            if trigger.startswith("auto_") and ep and ep.status.get("mic_active") is False:
                return False
            self._auto_answer_generation = generation if trigger.startswith("auto_") else None
            self.uplink_agc.reset()
            await self._set_call_state("live", trigger)
            if self._call_generation != expected_generation + 1:
                return False
            if preroll:
                await self.provider.send_audio_16k(preroll if self.bypass_uplink_agc else self.uplink_agc.process(preroll))
            message = f"Call answered: AI audio live (trigger={trigger})"
            logger.info(message)
            await self.broadcast_ui({"type": "status", "message": message})
            capabilities = getattr(self.provider, "CAPABILITIES", LiveProvider.CAPABILITIES)
            if self.ai_speak_first and capabilities.supports_nudge and trigger in ("auto_ring_stop", "manual", "mic_active"):
                await self.provider.send_text_nudge(opening_nudge_text(capabilities))
            return True

    async def arm_call(self: Any) -> None:
        self._call_generation += 1
        self._session_revision += 1
        async with self._lock:
            if self.provider is None:
                return
            self._reset_answer_detector()
            await self._set_call_state("armed")
            if not self._provider_needs_reconnect:
                await self.provider.cancel_response()
            await self.broadcast_ui(
                {"type": "status", "message": "Call armed: waiting for answer (AI muted)"}
            )

    async def _provider_disconnected(self: Any, provider: LiveProvider, reason: str) -> None:
        async with self._lock:
            if self.provider is not provider:
                return
            self.telemetry.on_provider_event("disconnect", {"reason": reason})
            if self.call_state == "armed" and any(word in reason.lower() for word in ("1008", "inactivity")):
                self._provider_needs_reconnect = True
                session = self.registry.active
                if session is not None:
                    self.registry.set_sleeping(session.session_id)
                await provider.stop()
                await self.broadcast_ui({"type": "provider_sleep", "sleeping": True})
                await self.broadcast_ui({"type": "status", "message": "待机休眠中，接通后自动重连"})
            else:
                await self._stop_session_locked(failed=True)
                await self.broadcast_ui({"type": "session", "active": False})
                await self.broadcast_ui({"type": "status", "message": f"AI session disconnected: {reason}"})
