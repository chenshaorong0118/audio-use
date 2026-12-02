"""In-memory control plane data shared by the gateway components."""

from dataclasses import dataclass, field
from typing import Hashable, Literal


CommandKind = Literal["stop", "interrupt", "nudge", "dtmf"]
CommandStatus = Literal["accepted", "forwarded", "flush_sent", "flush_completed", "outcome_unknown"]
TranscriptRole = Literal["caller", "assistant", "system"]
TranscriptMode = Literal["delta", "snapshot", "auto"]


@dataclass(frozen=True)
class TranscriptUpdate:
    """Update a provider stream, or the current utterance for the role.

    The auto mode recognizes prefix-extended snapshots and appends other chunks.
    """

    role: TranscriptRole
    text: str
    final: bool = False
    key: Hashable | None = None
    mode: TranscriptMode = "delta"


@dataclass(frozen=True)
class SessionEvent:
    seq: int
    utterance_id: str
    revision: int
    role: TranscriptRole
    text: str
    final: bool
    timestamp_ms: int
    type: Literal["transcript"] = field(default="transcript", init=False)


@dataclass(frozen=True)
class EventPage:
    events: tuple[SessionEvent, ...]
    next_cursor: int
    has_more: bool
    gap_detected: bool = False
    text_truncated: bool = False


@dataclass(frozen=True)
class CommandReceipt:
    session_id: str
    request_id: str
    command: CommandKind
    status: CommandStatus
    detail: str | None = None

    def __post_init__(self) -> None:
        if self.status not in ("accepted", "forwarded", "flush_sent", "flush_completed", "outcome_unknown"):
            raise ValueError(f"Unsupported command status: {self.status}")
