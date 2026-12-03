"""Read-only, credential-safe local setup diagnostics."""

from __future__ import annotations

import asyncio
import ctypes as C
import os
import platform
import re
import shutil
import sys
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
from typing import Literal

from .client import (
    AgentClient, AgentError, connection_options, diagnostic_get, resolve_agent_token,
    unknown_models, validate_loopback,
)
from .schemas import (
    AgentExecutableAction, DoctorDesktop, DoctorGateway, DoctorOS, DoctorReport,
    HumanRequiredAction, NativeCaptureDependency, Unknown, VirtualDevice,
)

_WIN_ROUTING = (
    "For AI output, the gateway (via the desktop bridge) writes to CABLE Input (playback). "
    "Choose CABLE Output (recording) as the call app microphone. "
    "Use a separate path for the other party's audio."
)
_MAC_ROUTING = (
    "Route AI output to a BlackHole device and select that same device as the call app microphone. "
    "Use a separate device or capture path for the other party's audio."
)
_AUDIOUSE_ROUTING = (
    "Send gateway playback to 'AudioUse Virtual Sink' and select 'AudioUse Virtual Mic' "
    "as the call app microphone. Use a separate device or capture path for the other party's audio."
)
_AUDIOUSE_VOICE_ROUTING = (
    "Send gateway playback to 'AudioUse Voice Sink' and select 'AudioUse Voice Mic' "
    "as the desktop Voice app microphone. Capture each app separately; keep the two sink routes independent."
)


@dataclass(frozen=True)
class _AudioDevice:
    name: str
    id: str
    direction: Literal["playback", "recording", "duplex"]


def _os_status() -> DoctorOS:
    system, release, os_version = platform.system(), platform.release(), platform.version()
    supported: bool | Unknown = False
    if system == "Darwin":
        mac_version = platform.mac_ver()[0]
        match = re.match(r"^(\d+)\.(\d+)(?:\.|$)", mac_version)
        supported = (int(match[1]), int(match[2])) >= (14, 2) if match else "unknown"
        os_version = mac_version or "unknown"
    elif system == "Windows":
        match = re.fullmatch(r"\d+\.\d+\.(\d+)(?:\.\d+)?", os_version)
        supported = int(match[1]) >= 20348 if match else "unknown"
    elif not system:
        supported = "unknown"
    return {
        "platform": system or "unknown", "release": release or "unknown",
        "version": os_version or "unknown", "native_process_capture_supported": supported,
    }


def _windows_devices() -> list[_AudioDevice]:
    """Read the active render/capture endpoint records from the local MMDevices store."""
    import winreg

    root = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio"
    access = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
    devices = []
    for flow, direction, prefix in (("Render", "playback", "00000000"), ("Capture", "recording", "00000001")):
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root + "\\" + flow, 0, access) as endpoints:
            for index in range(winreg.QueryInfoKey(endpoints)[0]):
                guid = winreg.EnumKey(endpoints, index)
                try:
                    with winreg.OpenKey(endpoints, guid, 0, access) as endpoint:
                        state, _ = winreg.QueryValueEx(endpoint, "DeviceState")
                        if state != 1:  # DEVICE_STATE_ACTIVE
                            continue
                        with winreg.OpenKey(endpoint, "Properties", 0, access) as properties:
                            name = _windows_name(properties)
                except FileNotFoundError:
                    continue  # An endpoint can disappear during enumeration.
                devices.append(_AudioDevice(name, f"{{0.0.{prefix}}}.{guid}", direction))
    return devices


def _windows_name(properties) -> str:
    import winreg

    def text(key: str) -> str:
        try:
            value, _ = winreg.QueryValueEx(properties, key)
        except FileNotFoundError:
            return ""
        return value if isinstance(value, str) else ""

    friendly = text("{a45c254e-df1c-4efd-8020-67d146a850e0},14")
    label = text("{a45c254e-df1c-4efd-8020-67d146a850e0},2")
    adapter = text("{b3f8fa53-0004-438e-9003-51a46e139bfc},6")
    if label and adapter:
        return friendly or f"{label} ({adapter})"
    return friendly or label or adapter or "unknown"


class _AudioProperty(C.Structure):
    _fields_ = [("selector", C.c_uint32), ("scope", C.c_uint32), ("element", C.c_uint32)]


def _mac_devices() -> list[_AudioDevice]:
    """Read CoreAudio metadata without creating taps, streams, or input units."""
    audio = C.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
    foundation = C.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    audio.AudioObjectGetPropertyDataSize.argtypes = [
        C.c_uint32, C.POINTER(_AudioProperty), C.c_uint32, C.c_void_p, C.POINTER(C.c_uint32),
    ]
    audio.AudioObjectGetPropertyData.argtypes = [*audio.AudioObjectGetPropertyDataSize.argtypes, C.c_void_p]
    audio.AudioObjectHasProperty.argtypes = [C.c_uint32, C.POINTER(_AudioProperty)]
    audio.AudioObjectHasProperty.restype = C.c_ubyte
    foundation.CFStringGetLength.argtypes = [C.c_void_p]
    foundation.CFStringGetLength.restype = C.c_long
    foundation.CFStringGetCString.argtypes = [C.c_void_p, C.c_void_p, C.c_long, C.c_uint32]
    foundation.CFStringGetCString.restype = C.c_bool
    foundation.CFRelease.argtypes = [C.c_void_p]
    foundation.CFRelease.restype = None

    def address(selector: bytes, scope: bytes = b"glob") -> _AudioProperty:
        return _AudioProperty(int.from_bytes(selector, "big"), int.from_bytes(scope, "big"), 0)

    def size(device: int, prop: _AudioProperty) -> int:
        length = C.c_uint32()
        if audio.AudioObjectGetPropertyDataSize(device, C.byref(prop), 0, None, C.byref(length)):
            raise OSError("CoreAudio property size unavailable")
        return length.value

    def read(device: int, prop: _AudioProperty, value) -> int:
        length = C.c_uint32(C.sizeof(value))
        if audio.AudioObjectGetPropertyData(device, C.byref(prop), 0, None, C.byref(length), C.byref(value)):
            raise OSError("CoreAudio property unavailable")
        return length.value

    def has_streams(device: int, scope: bytes) -> bool:
        prop = address(b"stm#", scope)
        return bool(audio.AudioObjectHasProperty(device, C.byref(prop))) and size(device, prop) > 0

    def string(device: int, selector: bytes) -> str:
        value = C.c_void_p()
        read(device, address(selector), value)
        if not value:
            return "unknown"
        try:
            buffer = C.create_string_buffer(foundation.CFStringGetLength(value) * 4 + 1)
            if foundation.CFStringGetCString(value, buffer, len(buffer), 0x08000100):  # UTF-8
                return buffer.value.decode("utf-8")
            return "unknown"
        finally:
            foundation.CFRelease(value)

    prop = address(b"dev#")
    ids = (C.c_uint32 * (size(1, prop) // C.sizeof(C.c_uint32)))()
    devices = []
    for device in ids[:read(1, prop, ids) // C.sizeof(C.c_uint32)]:
        recording = has_streams(device, b"inpt")
        playback = has_streams(device, b"outp")
        if recording or playback:
            direction = "duplex" if recording and playback else "recording" if recording else "playback"
            devices.append(_AudioDevice(string(device, b"lnam"), string(device, b"uid "), direction))
    return devices


def _audio_devices(system: str) -> list[_AudioDevice] | Unknown:
    try:
        if system == "Darwin":
            return _mac_devices()
        if system == "Windows":
            return _windows_devices()
    except (OSError, ValueError, AttributeError, ImportError):
        pass
    return "unknown"


def _has_module(name: str) -> bool:
    try:
        return find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _capture_dependency(system: str, supported: bool | Unknown) -> NativeCaptureDependency:
    if system == "Darwin":
        return {"name": "catap", "status": (
            "unsupported" if supported is False or sys.version_info < (3, 11) else
            "unknown" if supported == "unknown" else
            "installed" if _has_module("catap") else "missing"
        )}
    if system == "Windows":
        return {"name": "comtypes", "status": (
            "unsupported" if supported is False else "unknown" if supported == "unknown" else
            "installed" if _has_module("comtypes") else "missing"
        )}
    return {"name": "unknown", "status": "unsupported" if supported is False else "unknown"}


def _safe_text(value: str, secrets: tuple[str, ...]) -> str:
    return "unknown" if any(secret in value for secret in secrets) else value


def _desktop_status(os_status: DoctorOS, secrets: tuple[str, ...]) -> DoctorDesktop:
    system = os_status["platform"]
    devices = _audio_devices(system)
    virtual: list[VirtualDevice] = []
    audiouse_directions: dict[str, set[str]] = {"virtual": set(), "voice": set()}
    if devices != "unknown":
        for device in devices:
            name = device.name.casefold()
            direction: Literal["playback", "recording", "duplex", "input", "output"] = device.direction
            driver: Literal["audiouse", "blackhole", "vb_cable"]
            if system == "Darwin" and (
                device.id.casefold() in ("audiousevirtualmic_uid", "audiousevoicemic_uid")
                or name in ("audiouse virtual mic", "audiouse voice mic")
            ) and direction == "recording":
                driver, direction = "audiouse", "input"
            elif system == "Darwin" and (
                device.id.casefold() in ("audiousevirtualsink_uid", "audiousevoicesink_uid")
                or name in ("audiouse virtual sink", "audiouse voice sink")
            ) and direction == "playback":
                driver, direction = "audiouse", "output"
            elif system == "Darwin" and ("blackhole" in name or "blackhole" in device.id.casefold()):
                driver = "blackhole"
            elif system == "Windows" and re.search(
                r"\b(?:vb[- ](?:audio\s+)?(?:virtual\s+)?cable|cable(?:-[a-z])? (?:input|output))\b", name,
            ):
                driver = "vb_cable"
            else:
                continue
            if driver == "audiouse":
                pair = "voice" if device.id.casefold() in ("audiousevoicemic_uid", "audiousevoicesink_uid") or name in (
                    "audiouse voice mic", "audiouse voice sink",
                ) else "virtual"
                audiouse_directions[pair].add(direction)
            virtual.append({
                "name": _safe_text(device.name, secrets), "id": _safe_text(device.id, secrets),
                "direction": direction, "driver": driver,
            })
    complete_pairs = {pair for pair, directions in audiouse_directions.items() if directions == {"input", "output"}}
    routing = " ".join(hint for pair, hint in (
        ("virtual", _AUDIOUSE_ROUTING), ("voice", _AUDIOUSE_VOICE_ROUTING),
    ) if pair in complete_pairs)
    return {
        "virtual_microphone": "unknown" if devices == "unknown" else any(
            device["direction"] in ("recording", "duplex", "input") for device in virtual
        ),
        "virtual_devices": "unknown" if devices == "unknown" else virtual,
        "native_capture_dependency": _capture_dependency(system, os_status["native_process_capture_supported"]),
        "permission_status": "unknown",
        "routing_hint": routing if complete_pairs else
            {"Darwin": _MAC_ROUTING, "Windows": _WIN_ROUTING}.get(system, "unknown"),
    }


async def _gateway_status(
    host: str | None, port: int | None, token: str | None, timeout: float,
) -> tuple[DoctorGateway, Literal["missing_token", "invalid_address", "legacy"] | None]:
    summary: DoctorGateway = {
        "reachable": "unknown", "authenticated": "unknown", "models": unknown_models(),
        "endpoints_summary": {"count": "unknown", "has_active_endpoint": "unknown"},
    }
    try:
        port = validate_loopback(
            os.getenv("AGENT_API_HOST", "127.0.0.1") if host is None else host,
            os.getenv("AGENT_API_PORT", "8767") if port is None else port,
        )
    except AgentError:
        return summary, "invalid_address"

    # Always use the numeric IPv4 address, including when a loopback alias is configured.
    if token is None:
        try:
            await diagnostic_get(
                connection_options("127.0.0.1", port, None), "/v1/endpoints", timeout, status_only=True,
            )
            summary["reachable"] = True
        except AgentError:
            summary["reachable"] = False
        summary["authenticated"] = False
        return summary, "missing_token"

    client = AgentClient(host="127.0.0.1", port=port, token=token, timeout=timeout)

    async def probe(operation):
        try:
            return 200, await operation()
        except AgentError as exc:
            return exc.payload.get("status_code"), None

    (endpoint_status, endpoints), (diagnostic_status, diagnostics) = await asyncio.gather(
        probe(client.endpoints_summary), probe(client.diagnostics),
    )
    statuses = (endpoint_status, diagnostic_status)
    summary["reachable"] = any(status is not None for status in statuses)
    if endpoints is not None or diagnostics is not None:
        summary["authenticated"] = True
    elif 401 in statuses:
        summary["authenticated"] = False
    if endpoints is not None:
        summary["endpoints_summary"] = endpoints
    if diagnostics is not None:
        summary["models"] = diagnostics["models"]
    return summary, "legacy" if diagnostic_status == 404 and endpoints is not None else None


def _next_actions(
    os_status: DoctorOS, gateway: DoctorGateway, desktop: DoctorDesktop, connection_issue: str | None,
) -> list[AgentExecutableAction | HumanRequiredAction]:
    actions: list[AgentExecutableAction | HumanRequiredAction] = []

    def run(message: str, command: str) -> None:
        actions.append({"kind": "agent_executable", "message": message, "command": command})

    def human(message: str) -> None:
        actions.append({"kind": "human_required", "message": message})

    if gateway["reachable"] is False:
        run("Start the gateway from the checkout if it is stopped.", "python gateway/server.py")
    if connection_issue == "invalid_address":
        human("Check the configured loopback host and Agent API port.")
    elif connection_issue == "missing_token" and gateway["reachable"] is True:
        human("Check access to the gateway's token file or configure AGENT_API_TOKEN privately.")
    elif gateway["authenticated"] is False and gateway["reachable"] is True:
        human("Use the same agent token as the gateway.")
    elif connection_issue == "legacy":
        human("Use a gateway version that supports /v1/diagnostics to check provider configuration.")
    if all(model["key_configured"] is False for model in gateway["models"].values()):
        human("Open http://127.0.0.1:8765 on the gateway computer and enter an OpenAI or Gemini API key. "
              "The voice engine settings also support a custom realtime server URL.")
    if not _has_module("mcp"):
        run("Install the optional SDK if you want to use MCP.", 'pip install -e ".[mcp]"')

    system = os_status["platform"]
    devices = desktop["virtual_devices"]
    has_route = devices != "unknown" and desktop["virtual_microphone"] is True and any(
        device["direction"] in ("playback", "duplex", "output") for device in devices
    )
    if system == "Darwin":
        if desktop["native_capture_dependency"]["status"] == "missing":
            human('If you choose native desktop process capture, install catap with pip install -e ".[macos-capture]".')
        elif os_status["native_process_capture_supported"] is True and sys.version_info < (3, 11):
            human("Use Python 3.11 or newer for native desktop process capture.")
        if devices != "unknown" and not has_route:
            if shutil.which("brew"):
                run("Install BlackHole for desktop call audio.", "brew install --cask blackhole-2ch")
            else:
                human("Install BlackHole, or set up Homebrew and rerun doctor.")
        human("If macOS requests audio capture or microphone access, grant it in System Settings.")
    elif system == "Windows":
        if desktop["native_capture_dependency"]["status"] == "missing":
            run("Install comtypes for Windows process capture.", 'pip install -e ".[windows-capture]"')
        elif os_status["native_process_capture_supported"] is False:
            human("Windows Application Loopback requires Windows build 20348 or newer.")
        if devices != "unknown" and not has_route:
            human("Install or enable both VB-CABLE endpoints, approve the administrator prompt, and reboot if requested.")
    if has_route:
        human("Select the virtual microphone once in the call app. " + desktop["routing_hint"])
    return actions


async def diagnose(
    *, host: str | None = None, port: int | None = None, token: str | None = None, timeout: float = 3.0,
    no_token_file: bool = False,
) -> DoctorReport:
    """Check local setup without changing audio routing or starting a session."""
    try:
        explicit_token = (token or "").strip() or os.getenv("AGENT_API_TOKEN", "").strip()
        resolved_token = resolve_agent_token(token) if explicit_token or not no_token_file else None
    except (AgentError, OSError, RuntimeError):
        resolved_token = None
    secrets = tuple(filter(None, (
        (token or "").strip(), resolved_token, os.getenv("AGENT_API_TOKEN", "").strip(),
        os.getenv("OPENAI_API_KEY", "").strip(), os.getenv("GEMINI_API_KEY", "").strip(),
        os.getenv("GATEWAY_TOKEN", "").strip(),
    )))
    os_status = _os_status()
    desktop = _desktop_status(os_status, secrets)
    gateway, issue = await _gateway_status(host, port, resolved_token, timeout)
    actions = _next_actions(os_status, gateway, desktop, issue)
    try:
        package_version = version("audio-use")
    except PackageNotFoundError:
        package_version = "unknown"
    for field in ("platform", "release", "version"):
        os_status[field] = _safe_text(os_status[field], secrets)
    return {
        "version": _safe_text(package_version, secrets), "os": os_status, "gateway": gateway,
        "desktop": desktop, "next_actions": actions,
    }
