"""Shared native desktop request validation, lifecycle, and safe local inspection."""

from __future__ import annotations

import ctypes as C
import logging
import platform
import sys
import threading
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from audio_dsp import pcm16_rms
from endpoints.native_desktop import (
    DESKTOP_PRESETS, AmbiguousTarget, CaptureUnavailable, TargetNotFound,
    NativeDesktopEndpoint, create_windows_endpoint, windows_capture_platform,
)
from endpoints.windows_capture import ProcessCaptureUnavailable

if TYPE_CHECKING:
    from server import CallHub

logger = logging.getLogger("audiouse.desktop")

_CALL_MIC_UID = "AudioUseVirtualMic_UID"
_VOICE_MIC_UID = "AudioUseVoiceMic_UID"
_IGNORED_SETTINGS_BUNDLES = frozenset({
    "com.apple.sound-settings.extension",
    "com.apple.accessibility-settings.extension",
    "com.apple.siri-settings.extension",
    "com.apple.systempreferences",
    "com.apple.controlcenter",
})


class _AudioProp(C.Structure):
    _fields_ = [("selector", C.c_uint32), ("scope", C.c_uint32), ("element", C.c_uint32)]


def _ca_prop(selector: bytes, scope: bytes = b"glob") -> _AudioProp:
    return _AudioProp(int.from_bytes(selector, "big"), int.from_bytes(scope, "big"), 0)


class _MacSystemInput:
    """Safe, loopback-only macOS default input borrow & automatic restore."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._saved_uid: str | None = None
        self._saved_name: str | None = None
        self._borrowed = False

    @staticmethod
    def _hal():
        if sys.platform != "darwin":
            return None, None
        ca = C.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        cf = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        args = [C.c_uint32, C.POINTER(_AudioProp), C.c_uint32, C.c_void_p, C.POINTER(C.c_uint32)]
        ca.AudioObjectGetPropertyDataSize.argtypes = args
        ca.AudioObjectGetPropertyData.argtypes = [*args, C.c_void_p]
        ca.AudioObjectSetPropertyData.argtypes = [
            C.c_uint32, C.POINTER(_AudioProp), C.c_uint32, C.c_void_p, C.c_uint32, C.c_void_p,
        ]
        ca.AudioObjectSetPropertyData.restype = C.c_int32
        cf.CFStringGetLength.argtypes, cf.CFStringGetLength.restype = [C.c_void_p], C.c_long
        cf.CFStringGetCString.argtypes, cf.CFStringGetCString.restype = [C.c_void_p, C.c_void_p, C.c_long, C.c_uint32], C.c_bool
        cf.CFRelease.argtypes, cf.CFRelease.restype = [C.c_void_p], None
        return ca, cf

    @classmethod
    def _read_u32_list(cls, ca, obj: int, sel: bytes, scope: bytes = b"glob") -> list[int]:
        prop = _ca_prop(sel, scope)
        size = C.c_uint32()
        if ca.AudioObjectGetPropertyDataSize(obj, C.byref(prop), 0, None, C.byref(size)) or size.value < 4:
            return []
        buf = (C.c_uint32 * (size.value // 4))()
        if ca.AudioObjectGetPropertyData(obj, C.byref(prop), 0, None, C.byref(size), C.byref(buf)):
            return []
        return list(buf)[:size.value // 4]

    @classmethod
    def _read_str(cls, ca, cf, obj: int, sel: bytes) -> str:
        prop = _ca_prop(sel)
        val = C.c_void_p()
        size = C.c_uint32(C.sizeof(val))
        if ca.AudioObjectGetPropertyData(obj, C.byref(prop), 0, None, C.byref(size), C.byref(val)) or not val:
            return ""
        try:
            buf = C.create_string_buffer(max(cf.CFStringGetLength(val) * 4 + 1, 16))
            return buf.value.decode("utf-8", "replace") if cf.CFStringGetCString(val, buf, len(buf), 0x08000100) else ""
        finally:
            cf.CFRelease(val)

    def _current(self) -> tuple[int, str, str]:
        ca, cf = self._hal()
        if ca is None:
            return 0, "", ""
        ids = self._read_u32_list(ca, 1, b"dIn ")
        if not ids:
            return 0, "", ""
        dev_id = ids[0]
        return dev_id, self._read_str(ca, cf, dev_id, b"uid "), self._read_str(ca, cf, dev_id, b"lnam")

    def status(self) -> dict[str, Any]:
        with self._lock:
            _, uid, name = self._current()
            return {
                "supported": sys.platform == "darwin",
                "uid": uid,
                "name": name,
                "on_voice_mic": uid == _VOICE_MIC_UID,
                "borrowed": self._borrowed,
                "saved_name": self._saved_name,
            }

    def set_mode(self, mode: str) -> dict[str, Any]:
        if sys.platform != "darwin":
            raise HTTPException(422, "System input switching is only supported on macOS")
        if mode not in ("voice_mic", "restore"):
            raise HTTPException(422, "Expected mode 'voice_mic' or 'restore'")
        ca, cf = self._hal()
        if ca is None:
            raise HTTPException(503, "CoreAudio unavailable")
        with self._lock:
            _, cur_uid, cur_name = self._current()
            devs = [
                (dev_id, self._read_str(ca, cf, dev_id, b"uid "), self._read_str(ca, cf, dev_id, b"lnam"))
                for dev_id in self._read_u32_list(ca, 1, b"dev#")
                if self._read_u32_list(ca, dev_id, b"stm#", b"inpt")
            ]
            if mode == "voice_mic":
                if cur_uid and cur_uid not in (_CALL_MIC_UID, _VOICE_MIC_UID):
                    self._saved_uid, self._saved_name = cur_uid, cur_name
                target = next((d for d in devs if d[1] == _VOICE_MIC_UID), None)
                if target is None:
                    raise HTTPException(404, "AudioUse Voice Mic not found; install the 4-device HAL driver first.")
                prop = _ca_prop(b"dIn ")
                val = C.c_uint32(target[0])
                if ca.AudioObjectSetPropertyData(1, C.byref(prop), 0, None, C.sizeof(val), C.byref(val)) != 0:
                    raise HTTPException(503, "Failed to switch macOS default input device")
                self._borrowed = True
            else:
                target_uid = self._saved_uid
                target = next((d for d in devs if d[1] == target_uid), None) if target_uid else None
                if target is None:
                    target = next((d for d in devs if d[1] not in (_CALL_MIC_UID, _VOICE_MIC_UID)), None)
                if target is None:
                    raise HTTPException(404, "No physical microphone available to restore")
                prop = _ca_prop(b"dIn ")
                val = C.c_uint32(target[0])
                if ca.AudioObjectSetPropertyData(1, C.byref(prop), 0, None, C.sizeof(val), C.byref(val)) != 0:
                    raise HTTPException(503, "Failed to restore macOS default input device")
                self._borrowed = False
            _, uid, name = self._current()
            return {
                "supported": True,
                "uid": uid,
                "name": name,
                "on_voice_mic": uid == _VOICE_MIC_UID,
                "borrowed": self._borrowed,
                "saved_name": self._saved_name,
            }

    def restore_if_borrowed(self) -> None:
        if self._borrowed:
            try:
                self.set_mode("restore")
            except Exception:
                logger.debug("Failed restoring borrowed macOS default input", exc_info=True)


system_input_manager = _MacSystemInput()


def _macos_audio_activity(target, ca=None) -> dict[str, bool]:
    activity = {}
    for name, selector in (("is_running", b"prun"), ("is_inputting", b"piri"), ("is_outputting", b"piro")):
        value = None
        try:
            value = getattr(target.handle, name, None)
        except Exception:
            pass
        if value is None and ca is not None and target.instance:
            try:
                values = _MacSystemInput._read_u32_list(ca, target.instance, selector)
                value = values[0] if values else None
            except Exception:
                pass
        if value is not None:
            activity[name] = bool(value)
    return activity


def enrich_desktop_targets(targets) -> list[dict[str, Any]]:
    """Serialize desktop targets and attach macOS virtual-mic activity hints when available."""
    targets = list(targets)
    snapshots = [target.snapshot() for target in targets]
    if sys.platform != "darwin":
        return snapshots
    ca = cf = None
    try:
        ca, cf = _MacSystemInput._hal()
    except Exception:
        logger.debug("CoreAudio activity fallback unavailable", exc_info=True)
    for target, snap in zip(targets, snapshots):
        snap.update(_macos_audio_activity(target, ca))
    try:
        if ca is None:
            return snapshots
        uid_by_dev = {
            dev_id: _MacSystemInput._read_str(ca, cf, dev_id, b"uid ")
            for dev_id in _MacSystemInput._read_u32_list(ca, 1, b"dev#")
        }
        for target, snap in zip(targets, snapshots):
            bundle = (target.bundle_id or "").casefold()
            if bundle in _IGNORED_SETTINGS_BUNDLES or bundle.endswith("-settings.extension"):
                continue
            obj = getattr(target, "instance", None)
            if not obj:
                continue
            is_in = snap.get("is_inputting", False)
            if not is_in:
                continue
            in_uids = {uid_by_dev.get(d, "") for d in _MacSystemInput._read_u32_list(ca, obj, b"pdv#", b"inpt")}
            if _CALL_MIC_UID in in_uids:
                snap["active_virtual_mic"] = "call"
            elif _VOICE_MIC_UID in in_uids:
                snap["active_virtual_mic"] = "voice"
    except Exception:
        logger.debug("CoreAudio virtual-mic target enrichment skipped", exc_info=True)
    return snapshots


def probe_macos_call_processes() -> dict[str, Any]:
    """Read telephony audio activity without opening streams or changing routing."""
    if sys.platform != "darwin":
        return {}
    try:
        from endpoints.macos_capture import list_targets

        targets = [t for t in list_targets() if t.name.casefold() in (
            "avconferenced", "callservicesd", "incallservice", "macincallservice",
        ) or (t.bundle_id or "").casefold().rsplit(".", 1)[-1] in (
            "avconferenced", "callservicesd", "incallservice", "macincallservice",
        )]
        try:
            ca, _ = _MacSystemInput._hal()
        except Exception:
            ca = None
        return {"telephony_processes": [t.snapshot() | _macos_audio_activity(t, ca) for t in targets]}
    except Exception:
        logger.debug("CoreAudio call activity probe skipped", exc_info=True)
        return {}


def validate_desktop_start(body: dict[str, Any]) -> tuple[str, str | int, str | int | None, bool]:
    if body.keys() - {"request_id", "pid", "target", "preset", "playback_device", "allow_system_loopback"}:
        raise HTTPException(422, "Unexpected desktop parameters")
    selectors = body.keys() & {"pid", "target", "preset"}
    if len(selectors) != 1:
        raise HTTPException(422, "Specify exactly one of pid, target, or preset")
    selector = next(iter(selectors))
    target = body[selector]
    if selector == "pid":
        if type(target) is not int or target <= 0:
            raise HTTPException(422, "Expected a positive PID")
    elif not isinstance(target, str) or not target.strip() or len(target) > 256:
        raise HTTPException(422, "Expected a target name or preset")
    else:
        target = target.strip()
        if selector == "preset" and target.casefold() not in DESKTOP_PRESETS:
            raise HTTPException(422, "Unknown desktop target preset")
    playback = body.get("playback_device")
    if playback is not None and not (
        (type(playback) is int and playback >= 0)
        or (isinstance(playback, str) and playback.strip() and len(playback) <= 256)
    ):
        raise HTTPException(422, "Expected a playback device name or nonnegative index")
    allow = body.get("allow_system_loopback", False)
    if type(allow) is not bool:
        raise HTTPException(422, "allow_system_loopback must be a JSON boolean")
    return selector, target, playback, allow


async def start_desktop_endpoint(
    hub: CallHub, target: str | int, playback: str | int | None, allow_system_loopback: bool, *,
    is_windows: Callable[[], bool] | None = None,
    windows_factory: Callable[..., NativeDesktopEndpoint] | None = None,
) -> dict[str, Any]:
    is_windows = is_windows or windows_capture_platform
    windows_factory = windows_factory or create_windows_endpoint
    if is_windows():
        async def on_pcm(pcm: bytes) -> None:
            if hub.active_native_endpoint is endpoint:
                hub.telemetry.on_uplink_frame(endpoint.endpoint_id, pcm, pcm16_rms(pcm))
                await hub.forward_uplink(pcm)

        endpoint = windows_factory(
            target, on_pcm=on_pcm, playback=playback, allow_system_loopback=allow_system_loopback,
        )
        await hub.register_native_endpoint(endpoint)
    else:
        if allow_system_loopback:
            raise HTTPException(422, "allow_system_loopback is only available on Windows")
        endpoint = await hub.start_native_endpoint(target, playback=playback)
    return {**endpoint.snapshot(), "endpoint_id": endpoint.endpoint_id, "capabilities": asdict(endpoint.capabilities)}


async def process_capture_error(request: Request, exc: ProcessCaptureUnavailable) -> JSONResponse:
    return JSONResponse({"code": exc.code, "detail": str(exc)}, status_code=503)


async def desktop_operation(operation: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    try:
        return await operation
    except TargetNotFound as exc:
        raise HTTPException(404, str(exc)) from None
    except AmbiguousTarget as exc:
        raise HTTPException(409, str(exc)) from None
    except ProcessCaptureUnavailable:
        raise
    except CaptureUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    except HTTPException:
        raise
    except Exception:
        logger.exception("Native desktop operation failed")
        raise HTTPException(503, "Native desktop audio unavailable") from None


def desktop_doctor() -> dict[str, Any]:
    """Read metadata only; never open capture, request permissions, or read tokens."""
    import os
    import platform

    secrets = tuple(value for key, value in os.environ.items() if value and (
        "KEY" in key or "TOKEN" in key or "SECRET" in key
    ))
    system = platform.system()
    os_status: dict[str, Any] = {"platform": system, "native_process_capture_supported": False}
    desktop: dict[str, Any] = {}
    try:
        from agent.doctor import _desktop_status, _os_status
        os_status = _os_status()
        desktop = _desktop_status(os_status, secrets)
    except Exception:
        logger.debug("Local metadata inspection unavailable", exc_info=True)
    playback = []
    audio_ready = False
    try:
        import sounddevice as sd
        for index, device in enumerate(sd.query_devices()):
            if device["max_output_channels"] > 0:
                name = str(device["name"])
                playback.append({"id": index, "name": "unknown" if any(key in name for key in secrets) else name})
        audio_ready = True
    except Exception:
        pass
    virtual = desktop.get("virtual_devices", [])
    virtual = virtual if isinstance(virtual, list) else []
    pair = {device["direction"] for device in virtual if device["driver"] == "audiouse"} == {"input", "output"}
    voice_pair = {
        device["id"] for device in virtual if device["driver"] == "audiouse"
    } >= {"AudioUseVoiceMic_UID", "AudioUseVoiceSink_UID"}
    recommended = next((device["id"] for match in (
        "audiouse virtual sink", "cable input", "blackhole"
    ) for device in playback if match in device["name"].casefold()), None)
    recommended_voice = next((device["name"] for match in (
        "audiouse voice sink", "cable-b input", "cable input"
    ) for device in playback if match in device["name"].casefold()), None)
    sys_input = system_input_manager.status() if system == "Darwin" else {"supported": False}
    return {
        "os": os_status, "desktop": desktop, "audiouse_pair_ready": pair,
        "audiouse_voice_pair_ready": voice_pair,
        "fallback_drivers": sorted({device["driver"] for device in virtual if device["driver"] != "audiouse"}),
        "playback_devices": playback, "recommended_playback_device": recommended,
        "recommended_voice_playback_device": recommended_voice,
        "system_input": sys_input,
        "native_capture_ready": desktop.get("native_capture_dependency", {}).get("status") == "installed",
        "playback_ready": audio_ready,
        "install_hint": {
            "Darwin": "在仓库根目录执行：\ncd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh",
            "Windows": "安装 VB-CABLE：https://vb-audio.com/Cable/\n安装后重启音频 App。",
        }.get(system, "原生进程捕获需要 macOS 14.2+ 或 Windows build 20348+。"),
    }
