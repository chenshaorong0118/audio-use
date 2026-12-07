"""A private desktop audio adapter on the provider side of a call."""

from __future__ import annotations

import asyncio
import inspect
import logging
import platform
from contextlib import suppress
from typing import Any

from .base import AudioStream, LiveProvider, Nudge, ProviderCapabilities
from .local_tts import synthesize_local_speech_16k

if __package__ == "gateway.providers":
    from ..endpoints.native_desktop import is_ignored_settings_bundle
else:
    from endpoints.native_desktop import is_ignored_settings_bundle

logger = logging.getLogger(__name__)


def _bundle_scoped_pids(tree):
    root = next((p for p in tree["processes"] if p["pid"] == tree["root_pid"]), {})
    app_path = (root.get("app_path") or "").casefold()
    return {p["pid"] for p in tree["processes"]
            if not app_path or (p.get("app_path") or "").casefold() == app_path}


def _resolve_macos_capture_targets(target, *, trees=None):
    """Resolve audio processes owned by one application's outer app bundle."""
    from agent.desktop_inspect import macos_processes, process_trees

    if __package__ == "gateway.providers":
        from ..endpoints import macos_capture
    else:
        from endpoints import macos_capture
    if trees is None:
        trees = process_trees(macos_processes(), target=target if isinstance(target, str) else None,
                              pid=target if type(target) is int else None)
    all_targets = [item for item in macos_capture.list_targets()
                   if not is_ignored_settings_bundle(item.bundle_id)]
    if len(trees) > 1:
        audio_pids = {item.pid for item in all_targets}
        narrowed = [tree for tree in trees if audio_pids & _bundle_scoped_pids(tree)]
        if len(narrowed) == 1:
            trees = narrowed
    if len(trees) != 1:
        raise ValueError("Expected one matching application process tree; specify an unambiguous target or root pid")
    pids = _bundle_scoped_pids(trees[0])
    targets = [item for item in all_targets if item.pid in pids]
    if not targets:
        raise ValueError("No macOS audio process in the selected application tree")
    return targets


class DesktopVoiceBridgeProvider(LiveProvider):
    CAPABILITIES = ProviderCapabilities(
        duplex_audio=True, supports_barge_in=False, supports_nudge=True,
        supported_nudge_scopes=("next_turn",), supports_speak_text=True, supports_dtmf_tool=False,
        supports_system_prompt=True, requires_api_key=False, transport="desktop_audio",
        bypass_uplink_agc=True,
    )
    POLL_SECONDS = 0.1
    REBIND_SECONDS = 1.0
    FAST_REBIND_SECONDS = 0.25
    FAST_REBIND_WINDOW_SECONDS = 5.0
    DEFAULT_TTS_RATE_WPM = 240
    _PREWARM_TEXT = "电话已接通，请开口。"
    _TTS_CACHE: dict[tuple[str, str | None, int | None], bytes] = {}
    _TTS_CACHE_MAX = 16
    SPEECH_FRAME_BYTES = 640  # 20 ms of mono PCM16 at 16 kHz
    SPEECH_FRAME_INTERVAL = 0.02  # Overridable for deterministic, fast tests.
    SPEECH_TRAILING_FRAMES = 10  # 200 ms for the voice app's end-of-speech VAD.
    OPTION_SCHEMA = {
        "type": "object",
        "properties": {
            "target": {"type": "string", "minLength": 1, "description": "Application name or bundle ID; selects its process tree."},
            "pid": {"type": "integer", "minimum": 1},
            "playback_device": {"oneOf": [{"type": "string", "minLength": 1}, {"type": "integer", "minimum": 0}],
                                "description": "Required explicit output device feeding the application's microphone."},
            "mute_capture": {"type": "boolean", "default": False, "description": "macOS CATapMuted only."},
            "allow_system_loopback": {"type": "boolean", "default": False, "description": "Windows only; explicitly permit system-wide capture fallback."},
            "uplink_agc": {"type": "boolean", "default": False, "description": "Enable gateway AGC instead of PCM passthrough."},
            "wait_for_target_s": {"type": "number", "minimum": 0, "maximum": 15, "default": 0,
                                  "description": "Wait for an audio process to become active in the selected application tree."},
            "tts_voice": {"type": "string", "minLength": 1, "maxLength": 128},
            "tts_rate": {"type": "integer", "minimum": 80, "maximum": 400},
            "speak_prompt": {"type": "boolean", "default": False,
                             "description": "Speak system_prompt into the desktop voice app using local TTS."},
        },
        "required": ["playback_device"],
        "oneOf": [{"required": ["target"]}, {"required": ["pid"]}],
        "additionalProperties": False,
    }

    def __init__(self, api_key, cfg, cbs, *, endpoint_factory=None, tts_synthesizer=None):
        super().__init__(api_key, cfg, cbs)
        options = cfg.options
        if not isinstance(options, dict) or options.keys() - self.OPTION_SCHEMA["properties"].keys():
            raise ValueError("Unsupported desktop_voice options")
        if ("target" in options) == ("pid" in options):
            raise ValueError("Provide exactly one of target or pid")
        if "target" in options and (not isinstance(options["target"], str) or not options["target"].strip()):
            raise ValueError("target must be a non-empty string")
        if "pid" in options and (type(options["pid"]) is not int or options["pid"] <= 0):
            raise ValueError("pid must be a positive integer")
        playback = options.get("playback_device")
        if not ((isinstance(playback, str) and playback.strip()) or (type(playback) is int and playback >= 0)):
            raise ValueError("Duplex desktop_voice requires an explicit playback_device")
        for key in ("mute_capture", "allow_system_loopback", "uplink_agc", "speak_prompt"):
            if key in options and type(options[key]) is not bool:
                raise ValueError(f"{key} must be boolean")
        if "tts_voice" in options and (not isinstance(options["tts_voice"], str)
                                      or not options["tts_voice"].strip() or len(options["tts_voice"]) > 128):
            raise ValueError("tts_voice must contain 1 to 128 characters")
        if "tts_rate" in options and (type(options["tts_rate"]) is not int or not 80 <= options["tts_rate"] <= 400):
            raise ValueError("tts_rate must be an integer from 80 to 400")
        wait = options.get("wait_for_target_s", 0)
        if type(wait) not in (int, float) or not 0 <= wait <= 15:
            raise ValueError("wait_for_target_s must be a number from 0 to 15")
        self._system = platform.system()
        if options.get("mute_capture", False) and self._system != "Darwin":
            raise ValueError("mute_capture=True requires macOS; on Windows route app output to a separate virtual output device")
        if options.get("allow_system_loopback", False) and self._system != "Windows":
            raise ValueError("allow_system_loopback=True is supported only on Windows")
        self._endpoint_factory = endpoint_factory or self._native_endpoint
        self._endpoint = None
        self._monitor = None
        self._running = False
        self._lifecycle = asyncio.Lock()
        self._synthesizer = tts_synthesizer if tts_synthesizer is not None else synthesize_local_speech_16k
        self._inject_lock = asyncio.Lock()
        self._inject_gen = 0
        self._inject_task = None
        self._inject_ready = None
        self._injecting_speech = False
        self._briefing_task = None
        self._waiting_for_audio = False

    def _native_endpoint(self, target, **kwargs):
        # Inspection is read-only. Never alter audio defaults or register this
        # adapter as a CallHub call-side endpoint.
        from agent.desktop_inspect import macos_processes, process_trees, windows_audio_sessions, windows_processes

        if self._system not in ("Windows", "Darwin"):
            raise ValueError("desktop_voice requires Windows or macOS")
        processes = windows_processes() if self._system == "Windows" else macos_processes()
        trees = process_trees(processes, target=target if isinstance(target, str) else None,
                              pid=target if type(target) is int else None)
        if not trees:
            raise ValueError("Expected one matching application process tree; specify an unambiguous target or root pid")
        if __package__ == "gateway.providers":
            from ..endpoints import macos_capture, windows_capture
        else:
            from endpoints import macos_capture, windows_capture
        if self._system == "Windows":
            if len(trees) > 1:
                pids = {process["pid"] for tree in trees for process in tree["processes"]}
                active = {s["pid"] for s in windows_audio_sessions(pids, []) if s.get("session_state") == "active"}
                narrowed = [tree for tree in trees if active & {process["pid"] for process in tree["processes"]}]
                if len(narrowed) == 1:
                    trees = narrowed
            if len(trees) != 1:
                raise ValueError("Expected one matching application process tree; specify an unambiguous target or root pid")
            return windows_capture.WindowsCaptureEndpoint(trees[0]["root_pid"], **kwargs)
        targets = _resolve_macos_capture_targets(target, trees=trees)
        return macos_capture.MacOSCaptureEndpoint(targets[0], targets=targets, **kwargs)

    async def start(self):
        async with self._lifecycle:
            if self._running:
                return
            options = self.cfg.options
            kwargs = {"on_pcm": self._on_pcm, "playback": options["playback_device"]}
            if self._system == "Darwin":
                kwargs["mute"] = options.get("mute_capture", False)
            elif self._system == "Windows":
                kwargs["allow_system_loopback"] = options.get("allow_system_loopback", False)
            endpoint = None
            started = False
            self._waiting_for_audio = True
            try:
                # Enumeration may block; shield construction so a late result is
                # still owned and closed if the start request is cancelled.
                loop = asyncio.get_running_loop()
                deadline = loop.time() + options.get("wait_for_target_s", 0)
                while True:
                    task = asyncio.create_task(asyncio.to_thread(
                        self._endpoint_factory, options.get("target", options.get("pid")), **kwargs,
                    ))
                    try:
                        endpoint = await asyncio.shield(task)
                        break
                    except asyncio.CancelledError:
                        result, = await asyncio.gather(task, return_exceptions=True)
                        if not isinstance(result, BaseException):
                            endpoint = result
                        raise
                    except ValueError as exc:
                        remaining = deadline - loop.time()
                        if str(exc) != "No macOS audio process in the selected application tree" or remaining <= 0:
                            raise
                        await asyncio.sleep(min(0.25, remaining))
                self._endpoint = endpoint
                await endpoint.start()
                self._running = started = True
                self._monitor = asyncio.create_task(self._watch_capture(endpoint))
                # Synthesis can take seconds. Own the kickoff task so start()
                # stays fast and stop() can cancel it even during synthesis.
                self._briefing_task = asyncio.create_task(self._start_briefing())
            finally:
                self._waiting_for_audio = False
                if not started:
                    self._running = False
                    self._endpoint = None
                    if endpoint is not None:
                        await endpoint.stop()

    async def _on_pcm(self, frame):
        if self._running:
            await self._emit_audio(frame, AudioStream(self.stream_epoch))

    async def send_audio_16k(self, pcm16):
        if self._running and self._endpoint is not None and not self._injecting_speech:
            self._endpoint.enqueue_playback(pcm16, epoch=self.stream_epoch)

    async def send_text_nudge(self, text):
        await self.speak_text(text)

    async def speak_text(self, text: str) -> bool:
        """Start local speech; return on synthesis/start, never on completion."""
        async with self._inject_lock:
            if not self._running or self._endpoint is None:
                return False
            self._inject_gen += 1
            generation = self._inject_gen
            await self._cancel_injection()
            self._injecting_speech = True
            try:
                # NativeDesktopEndpoint exposes flush(epoch); some adapters
                # expose a synchronous flush_playback() instead.
                flush = getattr(self._endpoint, "flush_playback", None)
                if flush is not None:
                    result = flush()
                else:
                    flush = getattr(self._endpoint, "flush", None)
                    result = flush(self.stream_epoch) if flush is not None else None
                if inspect.isawaitable(result):
                    await result
                ready = asyncio.get_running_loop().create_future()
                self._inject_ready = ready
                self._inject_task = asyncio.create_task(self._inject_speech(
                    text, self._endpoint, generation, ready,
                ))
            except asyncio.CancelledError:
                self._injecting_speech = False
                raise
            except Exception:
                self._injecting_speech = False
                logger.warning("Desktop voice playback flush failed", exc_info=True)
                return False
        # A cancelled API waiter must not strand speech or cancel the ready
        # future; preemption/stop still own and cancel the injection itself.
        return await asyncio.shield(ready)

    async def apply_nudge(self, nudge: Nudge) -> bool:
        self.validate_nudge_scope(nudge.scope)
        return await self.speak_text(nudge.text)

    async def _apply_deferred_nudge(self, nudge: Nudge) -> bool:
        return await self.apply_nudge(nudge)

    def _nudge_safe(self) -> bool:
        # Desktop voice has no provider turn events. Deferred next-turn nudges
        # are delivered as the next microphone utterance once capture is live.
        return self._running and self._endpoint is not None

    def _synthesize_pcm(self, text: str) -> bytes:
        voice = self.cfg.options.get("tts_voice")
        if self._synthesizer is synthesize_local_speech_16k:
            rate = self.cfg.options.get("tts_rate")
            if rate is None:
                rate = self.DEFAULT_TTS_RATE_WPM
            key = (text, voice, rate)
            cached = self._TTS_CACHE.get(key)
            if cached is not None:
                return cached
            pcm = self._synthesizer(text, voice=voice, rate_wpm=rate)
            if isinstance(pcm, bytes) and pcm and len(pcm) % 2 == 0 and len(text) <= 40:
                if len(self._TTS_CACHE) >= self._TTS_CACHE_MAX:
                    self._TTS_CACHE.pop(next(iter(self._TTS_CACHE)))
                self._TTS_CACHE[key] = pcm
            return pcm
        return self._synthesizer(text, voice=voice, rate_wpm=self.cfg.options.get("tts_rate"))

    async def _start_briefing(self):
        if self.cfg.options.get("speak_prompt", False) and self.cfg.system_prompt.strip():
            await self.speak_text(self.cfg.system_prompt)
        await self._drain_nudges()
        if self._synthesizer is synthesize_local_speech_16k:
            voice = self.cfg.options.get("tts_voice")
            rate = self.cfg.options.get("tts_rate")
            if rate is None:
                rate = self.DEFAULT_TTS_RATE_WPM
            if (self._PREWARM_TEXT, voice, rate) not in self._TTS_CACHE:
                with suppress(Exception):
                    await asyncio.to_thread(self._synthesize_pcm, self._PREWARM_TEXT)

    async def _cancel_injection(self):
        task, self._inject_task = self._inject_task, None
        ready, self._inject_ready = self._inject_ready, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        # A task cancelled before its first step does not execute its finally.
        if ready is not None and not ready.done():
            ready.set_result(False)

    async def _inject_speech(self, text, endpoint, generation, ready):
        try:
            pcm = await asyncio.to_thread(self._synthesize_pcm, text)
            if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
                raise ValueError("Local TTS returned empty or unaligned PCM16")
            size = self.SPEECH_FRAME_BYTES
            loop = asyncio.get_running_loop()
            deadline = loop.time()
            for offset in range(0, len(pcm) + self.SPEECH_TRAILING_FRAMES * size, size):
                if not self._running or self._endpoint is not endpoint or generation != self._inject_gen:
                    return
                frame = pcm[offset:offset + size].ljust(size, b"\0")
                sent_at = loop.time()
                if endpoint.enqueue_playback(frame, epoch=self.stream_epoch) is False:
                    raise RuntimeError("Desktop voice playback rejected speech frame")
                if not ready.done():
                    ready.set_result(True)
                # Schedule from a monotonic deadline, but never burst frames
                # to catch up after an event-loop stall (the queue is bounded).
                deadline = max(deadline + self.SPEECH_FRAME_INTERVAL, sent_at + self.SPEECH_FRAME_INTERVAL)
                await asyncio.sleep(max(0, deadline - loop.time()))
        except Exception:
            logger.warning("Desktop voice local speech injection failed", exc_info=True)
        finally:
            if not ready.done():
                ready.set_result(False)
            if generation == self._inject_gen:
                self._injecting_speech = False
            if self._inject_task is asyncio.current_task():
                self._inject_task = None
                self._inject_ready = None

    def bridge_diagnostics(self) -> dict[str, Any]:
        endpoint = self._endpoint
        targets = getattr(endpoint, "capture_targets", ())
        try:
            snapshots = [target.snapshot() for target in targets]
        except (TypeError, AttributeError):
            snapshots = []
        rms = getattr(endpoint, "capture_rms", 0)
        warning = getattr(endpoint, "silence_warning", False)
        return {"targets": snapshots, "capture_rms": rms if type(rms) is int else 0,
                "silence_warning": warning if type(warning) is bool else False,
                "waiting_for_audio": self._waiting_for_audio}

    async def _watch_capture(self, endpoint):
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        fast_until = started_at + self.FAST_REBIND_WINDOW_SECONDS
        rebind_step = min(self.FAST_REBIND_SECONDS, self.REBIND_SECONDS)
        next_refresh = started_at + rebind_step
        can_rebind = (self._system == "Darwin" and callable(getattr(endpoint, "update_targets", None))
                      and hasattr(endpoint, "capture_targets"))
        while self._running and self._endpoint is endpoint:
            await asyncio.sleep(self.POLL_SECONDS)
            now = loop.time()
            if can_rebind and (now >= next_refresh or endpoint.capture_failed):
                step = rebind_step if now < fast_until else self.REBIND_SECONDS
                next_refresh = now + step
                try:
                    targets = await asyncio.to_thread(
                        _resolve_macos_capture_targets, self.cfg.options.get("target", self.cfg.options.get("pid")),
                    )
                    old = tuple(endpoint.capture_targets)
                    if targets and {(t.pid, t.instance) for t in targets} != {(t.pid, t.instance) for t in old}:
                        if await endpoint.update_targets(targets):
                            logger.info("Desktop voice capture rebound: %s -> %s",
                                        [(t.pid, t.name) for t in old], [(t.pid, t.name) for t in targets])
                except Exception:
                    logger.debug("Desktop voice target refresh skipped", exc_info=True)
            if endpoint.capture_failed:
                # This task is independent of the endpoint's capture reader.
                # stop() excludes its current task when the callback stops us.
                try:
                    await self.stop()
                finally:
                    await self.cbs.on_disconnect("Desktop voice capture failed")
                return

    async def stop(self):
        async with self._lifecycle:
            self._running = False
            self._discard_pending_nudges()
            briefing, self._briefing_task = self._briefing_task, None
            if briefing is not None:
                briefing.cancel()
                with suppress(asyncio.CancelledError):
                    await briefing
            async with self._inject_lock:
                self._inject_gen += 1
                await self._cancel_injection()
                self._injecting_speech = False
            monitor, self._monitor = self._monitor, None
            if monitor is not None and monitor is not asyncio.current_task():
                monitor.cancel()
                with suppress(asyncio.CancelledError):
                    await monitor
            endpoint, self._endpoint = self._endpoint, None
            try:
                if endpoint is not None:
                    await endpoint.stop()
            finally:
                # Optional in provider-only installs and safe on non-macOS hosts.
                with suppress(Exception):
                    if __package__ == "gateway.providers":
                        from ..desktop_control import system_input_manager
                    else:
                        from desktop_control import system_input_manager
                    await asyncio.to_thread(system_input_manager.restore_if_borrowed)
