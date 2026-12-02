"""Types shared by the client, CLI, and MCP tools."""

from typing import Any, Literal, TypedDict

Provider = Literal["openai", "gemini"]
GateMode = Literal["auto_smart", "manual", "auto_mic"]
NudgeTiming = Literal["now", "next_turn"]
NudgeScope = Literal["next_turn", "session"]
CallAction = Literal["answer", "hangup", "mute", "toggle"]
GatewayCallAction = Literal["answer", "hangup", "center", "drop", "pulse", "mute", "toggle"]

JsonObject = dict[str, Any]


class StreamEvent(TypedDict):
    id: int | None
    event: str
    data: JsonObject
