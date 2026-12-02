"""Per-session command ordering and request-id replay."""

import asyncio
import heapq
import itertools
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

if __package__:
    from .events import CommandKind, CommandReceipt, CommandStatus
else:
    from events import CommandKind, CommandReceipt, CommandStatus


class IdempotencyConflictError(ValueError):
    """A request ID was already used for different command parameters."""


CommandHandler = Callable[[CommandKind, dict[str, Any]], Awaitable[CommandStatus]]
_PRIORITY = {"stop": 0, "interrupt": 1, "nudge": 2, "dtmf": 3}


@dataclass
class _Request:
    request_id: str
    command: CommandKind
    params_json: str
    result: asyncio.Future[CommandReceipt]


class CommandQueue:
    def __init__(self, session_id: str, handler: CommandHandler) -> None:
        self._session_id = session_id
        self._handler = handler
        self._requests: dict[str, _Request] = {}
        self._pending: list[tuple[int, int, _Request]] = []
        self._order = itertools.count()
        self._worker: asyncio.Task[None] | None = None
        self._stop_requested = False

    async def submit(self, request_id: str, command: CommandKind, params: Mapping[str, Any]) -> CommandReceipt:
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id is required")
        if command not in _PRIORITY:
            raise ValueError(f"Unsupported command: {command}")
        params_json = json.dumps(dict(params), sort_keys=True, separators=(",", ":"), allow_nan=False)
        request = self._requests.get(request_id)
        if request is not None:
            if (request.command, request.params_json) != (command, params_json):
                raise IdempotencyConflictError(f"Request ID already used: {request_id}")
        else:
            request = _Request(request_id, command, params_json, asyncio.get_running_loop().create_future())
            self._requests[request_id] = request
            if self._stop_requested and command in ("nudge", "dtmf"):
                self._cancel(request)
            else:
                if command == "stop":
                    self._stop_requested = True
                    self._cancel_pending()
                heapq.heappush(self._pending, (_PRIORITY[command], next(self._order), request))
                if self._worker is None:
                    self._worker = asyncio.create_task(self._run())
        # Cancelling a waiter must leave the command and its replay value intact.
        return await asyncio.shield(request.result)

    def _cancel(self, request: _Request) -> None:
        request.result.set_result(self._receipt(request, "accepted", "cancelled_by_stop"))

    def _cancel_pending(self) -> None:
        remaining = []
        for entry in self._pending:
            request = entry[2]
            if request.command in ("nudge", "dtmf"):
                self._cancel(request)
            else:
                remaining.append(entry)
        heapq.heapify(remaining)
        self._pending = remaining

    def _receipt(self, request: _Request, status: CommandStatus, detail: str | None = None) -> CommandReceipt:
        return CommandReceipt(self._session_id, request.request_id, request.command, status, detail)

    async def _run(self) -> None:
        try:
            while self._pending:
                _, _, request = heapq.heappop(self._pending)
                try:
                    status = await self._handler(request.command, json.loads(request.params_json))
                    receipt = self._receipt(request, status)
                except Exception:
                    receipt = self._receipt(request, "outcome_unknown", "handler_failed")
                except asyncio.CancelledError:
                    request.result.set_result(self._receipt(request, "outcome_unknown", "handler_cancelled"))
                    while self._pending:
                        _, _, pending = heapq.heappop(self._pending)
                        pending.result.set_result(self._receipt(pending, "accepted", "worker_cancelled"))
                    raise
                request.result.set_result(receipt)
        finally:
            self._worker = None
