"""Types shared by the client, CLI, and MCP tools."""

from typing import Any, Literal, TypedDict

Provider = str
DialChannel = Literal["phone", "facetime", "facetime_audio", "meeting", "wechat"]
GateMode = Literal["auto_smart", "manual", "auto_mic"]
NudgeTiming = Literal["now", "next_turn"]
NudgeScope = Literal["next_turn", "session"]
CallAction = Literal["answer", "hangup", "mute", "toggle"]
GatewayCallAction = Literal["answer", "hangup", "center", "drop", "pulse", "mute", "toggle"]
DesktopPreset = Literal["wechat", "phone", "meeting"]
DesktopCaptureMode = Literal["process", "system_loopback"]

JsonObject = dict[str, Any]


class DesktopEndpoint(TypedDict):
    endpoint_id: str
    request_id: str
    capture_mode: DesktopCaptureMode


class StreamEvent(TypedDict):
    id: int | None
    event: str
    data: JsonObject


Unknown = Literal["unknown"]


class ModelKeyStatus(TypedDict):
    key_configured: bool | Unknown


class DiagnosticsModels(TypedDict):
    openai: ModelKeyStatus
    gemini: ModelKeyStatus


class GatewayDiagnostics(TypedDict):
    models: DiagnosticsModels


class EndpointsSummary(TypedDict):
    count: int | Unknown
    has_active_endpoint: bool | Unknown


class DoctorGateway(GatewayDiagnostics):
    reachable: bool | Unknown
    authenticated: bool | Unknown
    endpoints_summary: EndpointsSummary


class DoctorOS(TypedDict):
    platform: str
    release: str
    version: str
    native_process_capture_supported: bool | Unknown


class VirtualDevice(TypedDict):
    name: str
    id: str
    direction: Literal["playback", "recording", "duplex", "input", "output"]
    driver: Literal["blackhole", "vb_cable", "audiouse"]


class NativeCaptureDependency(TypedDict):
    name: str
    status: Literal["installed", "missing", "built_in", "unsupported", "unknown"]


class DoctorDesktop(TypedDict):
    virtual_microphone: bool | Unknown
    virtual_devices: list[VirtualDevice] | Unknown
    native_capture_dependency: NativeCaptureDependency
    permission_status: Unknown
    routing_hint: str


class AgentExecutableAction(TypedDict):
    kind: Literal["agent_executable"]
    message: str
    command: str


class HumanRequiredAction(TypedDict):
    kind: Literal["human_required"]
    message: str


class DoctorReport(TypedDict):
    version: str
    os: DoctorOS
    gateway: DoctorGateway
    desktop: DoctorDesktop
    next_actions: list[AgentExecutableAction | HumanRequiredAction]
