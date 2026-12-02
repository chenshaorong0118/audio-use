"""Provider-independent transcript revisions and per-session event pagination."""

import json
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace

if __package__:
    from .events import EventPage, SessionEvent, TranscriptRole, TranscriptUpdate
else:
    from events import EventPage, SessionEvent, TranscriptRole, TranscriptUpdate


def _utf8_prefix(text: str, byte_limit: int) -> str:
    return text.encode("utf-8", errors="replace")[:byte_limit].decode("utf-8", errors="ignore")


def _event_bytes(event: SessionEvent) -> int:
    return len(json.dumps(asdict(event), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


class UtteranceAssembler:
    def __init__(self, *, max_events: int = 512, max_text_bytes: int = 16_384) -> None:
        if max_events < 1 or max_text_bytes < 1:
            raise ValueError("Transcript limits must be positive")
        self._events: deque[SessionEvent] = deque(maxlen=max_events)
        self._streams: OrderedDict[tuple[TranscriptRole, object], SessionEvent] = OrderedDict()
        self._max_streams = max(max_events, 32)
        self._max_text_bytes = max_text_bytes
        self._seq = 0
        self._utterance_count = 0
        self._subscribers: set[Callable[[SessionEvent], None]] = set()

    @contextmanager
    def subscribe(
        self, notify: Callable[[SessionEvent], None], after_seq: int,
    ) -> Iterator[tuple[SessionEvent, ...]]:
        """Capture history and subscribe at the same high-water mark on the owning loop."""
        history = tuple(event for event in self._events if event.seq > after_seq)
        self._subscribers.add(notify)
        try:
            yield history
        finally:
            self._subscribers.discard(notify)

    @property
    def latest_seq(self) -> int:
        return self._seq

    def reset_stream(self) -> None:
        """Discard stream keys on a gate close or reconnect, preserving the event log."""
        self._streams.clear()

    def ingest(self, update: TranscriptUpdate) -> SessionEvent | None:
        stream = (update.role, update.key)
        previous = self._streams.get(stream)
        if previous is not None and previous.final:
            return None
        if not update.text and (not update.final or previous is None):
            return None

        prior_text = previous.text if previous else ""
        text = update.text
        if not text:
            text = prior_text
        elif update.mode == "delta" or (update.mode == "auto" and not text.startswith(prior_text)):
            text = prior_text + text
        text = _utf8_prefix(text, self._max_text_bytes)
        if previous is not None and text == prior_text and not update.final:
            return None
        if previous is None:
            self._utterance_count += 1
        self._seq += 1
        event = SessionEvent(
            seq=self._seq,
            utterance_id=previous.utterance_id if previous else f"u_{self._utterance_count}",
            revision=previous.revision + 1 if previous else 1,
            role=update.role,
            text=text,
            final=update.final,
            timestamp_ms=time.time_ns() // 1_000_000,
        )
        self._events.append(event)
        if update.key is None and update.final:
            self._streams.pop(stream, None)
        else:
            self._streams[stream] = event
            self._streams.move_to_end(stream)
            if len(self._streams) > self._max_streams:
                self._streams.popitem(last=False)
        for notify in self._subscribers:
            notify(event)
        return event

    def page(self, after_seq: int = 0, limit: int = 100, byte_budget: int = 65_536) -> EventPage:
        """Budget the compact UTF-8 JSON events array, including JSON escapes.

        Trim an oversized first event to make progress and flag its shortened text.
        If its metadata alone cannot fit, the caller can retry with a larger budget.
        """
        if after_seq < 0 or limit < 1 or byte_budget < 2:
            raise ValueError("Invalid event cursor, limit or byte budget")
        gap = bool(self._events and after_seq < self._events[0].seq - 1)
        cursor = after_seq
        events = []
        used = 2  # Array brackets.
        truncated = False
        for event in self._events:
            if event.seq <= after_seq:
                continue
            if len(events) == limit:
                break
            size = _event_bytes(event)
            if used + size + bool(events) > byte_budget:
                if not events:
                    shortened = self._fit_event(event, byte_budget - used)
                    if shortened is not None:
                        events.append(shortened)
                        cursor = event.seq
                        truncated = True
                break
            used += size + bool(events)
            events.append(event)
            cursor = event.seq
        return EventPage(tuple(events), cursor, cursor < self._seq, gap, truncated)

    @staticmethod
    def _fit_event(event: SessionEvent, budget: int) -> SessionEvent | None:
        best = replace(event, text="")
        if _event_bytes(best) > budget:
            return None
        low, high = 1, len(event.text)
        while low <= high:
            middle = (low + high) // 2
            candidate = replace(event, text=event.text[:middle])
            if _event_bytes(candidate) <= budget:
                best = candidate
                low = middle + 1
            else:
                high = middle - 1
        return best
