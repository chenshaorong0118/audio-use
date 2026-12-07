"""A control view of the existing audio connections."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    if __package__ == "gateway.endpoints":
        from ..protocol import EndpointConn
    else:
        from protocol import EndpointConn


FlushStatus = Literal["flush_sent", "flush_completed", "outcome_unknown"]


@dataclass(frozen=True)
class EndpointCapabilities:
    full_duplex: bool = False
    capture: bool = False
    playback: bool = False
    process_isolated: bool = False
    hardware_hook: bool = False
    dtmf_inband: bool = False
    flush_ack: bool = False


@runtime_checkable
class AudioEndpoint(Protocol):
    @property
    def endpoint_id(self) -> str: ...

    @property
    def capabilities(self) -> EndpointCapabilities: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def flush(self, epoch: int) -> FlushStatus: ...


class EndpointConnAdapter:
    """Attach control operations to a borrowed WS connection owned by CallHub."""

    def __init__(self, connection: EndpointConn, *, send_timeout: float) -> None:
        self._connection = connection
        self._send_timeout = send_timeout
        self._started = True  # A connection already admitted by the hub.

    @property
    def endpoint_id(self) -> str:
        return self._connection.endpoint_id

    @property
    def capabilities(self) -> EndpointCapabilities:
        return EndpointCapabilities(
            full_duplex=True,
            capture=True,
            playback=True,
            hardware_hook=(
                bool(self._connection.status.get("hardware_hook"))
                if "hardware_hook" in self._connection.status
                else self._connection.status.get("board", self.endpoint_id) == "sticks3"
            ),
            dtmf_inband=True,
        )

    async def start(self) -> None:
        self._started = True

    async def stop(self) -> None:
        self._started = False

    async def flush(self, epoch: int) -> FlushStatus:
        """Send the legacy WS flush, whose wire format has no epoch or ACK."""
        if not self._started:
            raise RuntimeError("Endpoint adapter is stopped")
        try:
            await asyncio.wait_for(self._connection.ws.send_text('{"type":"flush"}'), self._send_timeout)
        except Exception:
            return "outcome_unknown"
        return "flush_sent"
