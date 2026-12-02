"""Shared native desktop request validation, lifecycle, and safe local inspection."""

from __future__ import annotations

import logging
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
    recommended = next((device["id"] for match in (
        "audiouse virtual sink", "cable input", "blackhole"
    ) for device in playback if match in device["name"].casefold()), None)
    return {
        "os": os_status, "desktop": desktop, "audiouse_pair_ready": pair,
        "fallback_drivers": sorted({device["driver"] for device in virtual if device["driver"] != "audiouse"}),
        "playback_devices": playback, "recommended_playback_device": recommended,
        "native_capture_ready": desktop.get("native_capture_dependency", {}).get("status") == "installed",
        "playback_ready": audio_ready,
        "install_hint": {
            "Darwin": "在仓库根目录执行：\ncd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh",
            "Windows": "安装 VB-CABLE：https://vb-audio.com/Cable/\n安装后重启音频 App。",
        }.get(system, "原生进程捕获需要 macOS 14.2+ 或 Windows build 20348+。"),
    }
