"""A private desktop audio adapter on the provider side of a call."""

from __future__ import annotations

import asyncio
import platform
from contextlib import suppress

from .base import AudioStream, LiveProvider, ProviderCapabilities


class DesktopVoiceBridgeProvider(LiveProvider):
    CAPABILITIES = ProviderCapabilities(
        duplex_audio=True, supports_barge_in=False, supports_nudge=False,
        supported_nudge_scopes=(), supports_speak_text=False, supports_dtmf_tool=False,
        supports_system_prompt=False, requires_api_key=False, transport="desktop_audio",
        bypass_uplink_agc=True,
    )
    POLL_SECONDS = 0.1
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
        },
        "required": ["playback_device"],
        "oneOf": [{"required": ["target"]}, {"required": ["pid"]}],
        "additionalProperties": False,
    }

    def __init__(self, api_key, cfg, cbs, *, endpoint_factory=None):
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
        for key in ("mute_capture", "allow_system_loopback", "uplink_agc"):
            if key in options and type(options[key]) is not bool:
                raise ValueError(f"{key} must be boolean")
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
        all_targets = [
            item for item in macos_capture.list_targets()
            if not (item.bundle_id or "").casefold().endswith("-settings.extension")
        ]
        if len(trees) > 1:
            audio_pids = {item.pid for item in all_targets}
            narrowed = [tree for tree in trees if audio_pids & {process["pid"] for process in tree["processes"]}]
            if len(narrowed) == 1:
                trees = narrowed
        if len(trees) != 1:
            raise ValueError("Expected one matching application process tree; specify an unambiguous target or root pid")
        pids = {process["pid"] for process in trees[0]["processes"]}
        targets = [item for item in all_targets if item.pid in pids]
        if not targets:
            raise ValueError("No macOS audio process in the selected application tree")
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
            finally:
                if not started:
                    self._running = False
                    self._endpoint = None
                    if endpoint is not None:
                        await endpoint.stop()

    async def _on_pcm(self, frame):
        if self._running:
            await self._emit_audio(frame, AudioStream(self.stream_epoch))

    async def send_audio_16k(self, pcm16):
        if self._running and self._endpoint is not None:
            self._endpoint.enqueue_playback(pcm16, epoch=self.stream_epoch)

    async def send_text_nudge(self, text):
        raise NotImplementedError("desktop_voice does not support text nudges")

    async def _watch_capture(self, endpoint):
        while self._running and self._endpoint is endpoint:
            await asyncio.sleep(self.POLL_SECONDS)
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
