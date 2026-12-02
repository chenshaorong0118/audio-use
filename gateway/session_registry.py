"""Single-loop session state and transcript ownership for CallHub."""

from dataclasses import dataclass, replace
from typing import Literal
from uuid import uuid4

if __package__:
    from .utterance_assembler import UtteranceAssembler
else:
    from utterance_assembler import UtteranceAssembler


SessionState = Literal["starting", "ready", "stopping", "stopped", "failed"]
GateState = Literal["armed", "open", "closed"]
RemoteCallState = Literal["unknown", "ringing", "connected", "ended"]


class SessionConflictError(RuntimeError):
    """A session is active or another start has already been requested."""


@dataclass(frozen=True)
class SessionSnapshot:
    session_id: str
    provider: str
    model: str
    state: SessionState = "starting"
    gate_state: GateState = "closed"
    remote_call_state: RemoteCallState = "unknown"
    provider_sleeping: bool = False
    next_cursor: int = 0


class SessionRegistry:
    """CallHub serializes provider changes. Registry methods never await."""

    def __init__(self, *, max_sessions: int = 32) -> None:
        if max_sessions < 1:
            raise ValueError("Session retention must be positive")
        self._max_sessions = max_sessions
        self._active_id: str | None = None
        self._sessions: dict[str, SessionSnapshot] = {}
        self._transcripts: dict[str, UtteranceAssembler] = {}

    @property
    def active(self) -> SessionSnapshot | None:
        return self.get(self._active_id) if self._active_id else None

    def get(self, session_id: str) -> SessionSnapshot:
        return replace(self._sessions[session_id], next_cursor=self.transcripts(session_id).latest_seq)

    def transcripts(self, session_id: str) -> UtteranceAssembler:
        return self._transcripts[session_id]

    def start(self, provider: str, model: str) -> SessionSnapshot:
        if self._active_id is not None:
            raise SessionConflictError("An AI session is already active")
        snapshot = SessionSnapshot(uuid4().hex, provider, model)
        self._active_id = snapshot.session_id
        self._sessions[snapshot.session_id] = snapshot
        self._transcripts[snapshot.session_id] = UtteranceAssembler()
        if len(self._sessions) > self._max_sessions:
            oldest_id = next(iter(self._sessions))
            del self._sessions[oldest_id]
            del self._transcripts[oldest_id]
        return snapshot

    def set_gate(self, gate_state: GateState) -> None:
        if gate_state not in ("armed", "open", "closed"):
            raise ValueError(f"Unsupported gate state: {gate_state}")
        session_id = self._active_id
        if session_id is not None:
            current = self._sessions[session_id]
            if current.gate_state == "open" and gate_state != "open":
                self.transcripts(session_id).reset_stream()
            self._sessions[session_id] = replace(current, gate_state=gate_state)

    def set_remote_call_state(self, session_id: str, state: RemoteCallState, *, evidence: str) -> None:
        """Record independent telephony evidence supplied by a trusted caller."""
        if not evidence.strip() or state not in ("unknown", "ringing", "connected", "ended"):
            raise ValueError("Remote call state requires valid independent evidence")
        self._sessions[session_id] = replace(self._sessions[session_id], remote_call_state=state)

    def set_ready(self, session_id: str) -> None:
        current = self._sessions[session_id]
        if current.state == "starting":
            self._sessions[session_id] = replace(current, state="ready", provider_sleeping=False)

    def set_sleeping(self, session_id: str) -> None:
        current = self._sessions[session_id]
        if current.state in ("starting", "ready"):
            self.transcripts(session_id).reset_stream()
            self._sessions[session_id] = replace(current, state="starting", provider_sleeping=True)

    def begin_stop(self, session_id: str) -> None:
        current = self._sessions[session_id]
        if current.state in ("starting", "ready"):
            self._sessions[session_id] = replace(current, state="stopping", provider_sleeping=False)

    def finish(self, session_id: str, *, failed: bool = False) -> None:
        if self._active_id != session_id:
            return
        current = self._sessions[session_id]
        self.transcripts(session_id).reset_stream()
        self._sessions[session_id] = replace(current, state="failed" if failed else "stopped", provider_sleeping=False)
        self._active_id = None
