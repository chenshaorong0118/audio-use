"""Jitter-resilient 20ms downlink audio pacer & barge-in flush helpers."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable, Optional

from endpoints.base import FlushStatus
from events import CommandStatus
from protocol import (
    CHUNK_FRAME_BYTES,
    CHUNK_FRAME_MS,
    UDP_AUDIO_HDR,
    UDP_FLAG_FLUSH,
    UDP_MAGIC,
    UDP_TYPE_DOWNLINK,
    WS_FRAME_DOWNLINK_AI,
    WS_SEND_TIMEOUT,
)
from providers.base import AudioStream


@dataclass(frozen=True)
class PlaybackProgress:
    stream: AudioStream
    sent_ms: int
    estimated_played_ms: int
    estimated: bool = True


class PlaybackTracker:
    """Keep PCM provenance through frame boundaries and model the pacer's lead."""

    def __init__(self) -> None:
        self._queued: deque[tuple[int, AudioStream | None]] = deque()
        self._sent: dict[AudioStream, tuple[int, float]] = {}

    def enqueue(self, size: int, stream: AudioStream | None) -> None:
        if self._queued and self._queued[-1][1] == stream:
            size += self._queued.pop()[0]
        self._queued.append((size, stream))

    def take_frame(self) -> list[tuple[int, AudioStream | None]]:
        remaining = CHUNK_FRAME_BYTES
        pieces = []
        while remaining and self._queued:
            size, stream = self._queued.popleft()
            used = min(size, remaining)
            pieces.append((used, stream))
            remaining -= used
            if used < size:
                self._queued.appendleft((size - used, stream))
        return pieces

    def sent(self, pieces: list[tuple[int, AudioStream | None]], play_at: float) -> None:
        play_at = max(play_at, asyncio.get_running_loop().time())
        for size, stream in pieces:
            play_at += size * CHUNK_FRAME_MS / (CHUNK_FRAME_BYTES * 1000)
            if stream is not None:
                previous_size, _ = self._sent.pop(stream, (0, 0.0))
                self._sent[stream] = (previous_size + size, play_at)
                if len(self._sent) > 16:
                    del self._sent[next(iter(self._sent))]

    def snapshot(self, stream: AudioStream | None = None) -> PlaybackProgress | None:
        if stream is None:
            stream = next(reversed(self._sent), None)
        if stream is None or stream not in self._sent:
            return None
        size, play_end = self._sent[stream]
        sent_ms = size * CHUNK_FRAME_MS / CHUNK_FRAME_BYTES
        remaining_ms = max(0.0, play_end - asyncio.get_running_loop().time()) * 1000
        return PlaybackProgress(stream, int(sent_ms), int(max(0.0, sent_ms - remaining_ms)))

    def clear(self) -> None:
        self._queued.clear()
        self._sent.clear()


@dataclass
class DtmfSegment:
    pcm: bytes
    stream_epoch: int
    endpoint: Any
    endpoint_id: str | None
    result: asyncio.Future[CommandStatus]
    offset: int = 0
    next_send_at: float = 0.0
    attempted: bool = False


def finish_dtmf(hub: Any, *, completed: bool = False) -> None:
    segment = hub._dtmf
    if segment is None:
        return
    hub._dtmf = None
    status: CommandStatus = "forwarded" if completed else "outcome_unknown" if segment.attempted else "accepted"
    segment.result.set_result(status)
    if hub._out_event is not None:
        hub._out_event.set()


async def _send_frame(
    hub: Any, frame: bytes, generation: int, *, dtmf: bool = False,
    on_sent: Callable[[], None] | None = None,
) -> bool:
    loop = asyncio.get_running_loop()
    packet = bytes([WS_FRAME_DOWNLINK_AI]) + frame
    ep = hub.active_endpoint
    native = hub.active_native_endpoint
    ep_id = ep.endpoint_id if ep else hub.active_endpoint_id
    udp_peer = hub.udp_peers.get(ep_id) if ep_id else None
    t0 = loop.time()
    ok = False
    external = bool(native or ep or (udp_peer and hub.udp_transport) or hub._bound_endpoint_id)
    browser_dtmf = dtmf and not external
    if native is not None:
        if generation != hub._pacer_gen or hub._out_epoch != hub.stream_epoch:
            return False
        ok = native.enqueue_playback(frame, epoch=hub.stream_epoch)
    elif udp_peer and hub.udp_transport:
        try:
            hub._udp_tx_seq = (hub._udp_tx_seq + 1) & 0xFFFFFFFF
            dgram = UDP_AUDIO_HDR.pack(UDP_MAGIC, UDP_TYPE_DOWNLINK, 0, hub._udp_tx_seq) + frame
            hub.udp_transport.sendto(dgram, udp_peer)
            ok = True
        except Exception:
            pass
    elif ep:
        async with hub._endpoint_send_lock:
            if generation != hub._pacer_gen or hub._out_epoch != hub.stream_epoch:
                return False
            try:
                await asyncio.wait_for(ep.ws.send_bytes(packet), WS_SEND_TIMEOUT)
                ok = True
            except Exception:
                pass
    elif browser_dtmf:
        ok = await hub._send_ui_dtmf(packet)

    if external:
        hub.telemetry.on_downlink_frame_sent(
            ep_id or "udp", frame, (loop.time() - t0) * 1000.0, len(hub._out_buf), ok
        )
    if not external and hub.ui_clients:
        hub.telemetry.on_live_downlink(frame)
    if generation == hub._pacer_gen and hub._out_epoch == hub.stream_epoch:
        hub._last_downlink_sent_at = loop.time()
        if ok and external and on_sent is not None:
            on_sent()
        if not browser_dtmf and (native or ep or udp_peer or hub._bound_endpoint_id is None):
            hub._enqueue_ui_audio(packet, on_sent=on_sent if not external else None)
        return ok
    return False


async def run_downlink_pacer(
    hub: Any,
    *,
    get_target_lead_ms: Callable[[], float],
    get_burst_step_s: Callable[[], float],
    get_tail_idle_s: Callable[[], float],
) -> None:
    """Build and maintain a playback cushion in ESP32 PSRAM with rate-limited refills."""
    assert hub._out_event is not None
    loop = asyncio.get_running_loop()
    utterance_t0: Optional[float] = None
    sent_ms = 0.0
    next_send_at = 0.0
    last_gen = hub._pacer_gen

    async def wait_for_audio_or_flush(delay: Optional[float] = None) -> None:
        if delay is None:
            await hub._out_event.wait()
        elif delay > 0:
            try:
                await asyncio.wait_for(hub._out_event.wait(), delay)
            except asyncio.TimeoutError:
                pass

    while True:
        hub._out_event.clear()
        if hub._pacer_gen != last_gen:
            last_gen = hub._pacer_gen
            utterance_t0 = None
            sent_ms = 0.0
            next_send_at = 0.0

        now = loop.time()
        est_lead_ms = sent_ms - (now - utterance_t0) * 1000.0 if utterance_t0 is not None else 0.0
        if utterance_t0 is not None and est_lead_ms <= 0:
            if len(hub._out_buf) < CHUNK_FRAME_BYTES:
                utterance_t0 = None
                sent_ms = 0.0
            else:
                # Playback cannot accumulate negative lead during a long loop stall.
                utterance_t0 = now - sent_ms / 1000.0
            est_lead_ms = 0.0

        # Do not send across a cut or before both endpoint flush paths settle.
        if (hub._out_epoch != hub.stream_epoch or hub._flushing
                or hub._udp_flush_handle is not None or hub._dtmf_preempted):
            await wait_for_audio_or_flush()
            continue

        segment = hub._dtmf
        if segment is not None:
            if (segment.stream_epoch != hub.stream_epoch or segment.endpoint is not hub.active_endpoint
                    or segment.endpoint_id != hub.active_endpoint_id):
                finish_dtmf(hub)
                continue
            if not segment.attempted:
                # Previously emitted speech can still be in the endpoint cushion.
                if est_lead_ms > 0:
                    await wait_for_audio_or_flush(est_lead_ms / 1000)
                    continue
                utterance_t0 = None
                sent_ms = 0.0
            delay = segment.next_send_at - now
            if delay > 0:
                await wait_for_audio_or_flush(delay)
                continue
            frame = segment.pcm[segment.offset:segment.offset + CHUNK_FRAME_BYTES]
            segment.attempted = True
            ok = await _send_frame(hub, frame, last_gen, dtmf=True)
            if hub._dtmf is segment:
                segment.offset += CHUNK_FRAME_BYTES
                segment.next_send_at = loop.time() + CHUNK_FRAME_MS / 1000
                if not ok or segment.offset == len(segment.pcm):
                    next_send_at = segment.next_send_at
                    finish_dtmf(hub, completed=ok)
            continue

        if len(hub._out_buf) < CHUNK_FRAME_BYTES:
            delay = None
            if hub._out_buf:
                assert hub._out_last_audio_at is not None
                delay = hub._out_last_audio_at + get_tail_idle_s() - now
                if delay <= 0:
                    hub._out_buf.extend(b"\x00" * (CHUNK_FRAME_BYTES - len(hub._out_buf)))
                    continue
            if utterance_t0 is not None:
                drained_in = est_lead_ms / 1000.0
                delay = min(delay, drained_in) if delay is not None else drained_in
            await wait_for_audio_or_flush(delay)
            continue

        target_lead_ms = get_target_lead_ms()
        delay = next_send_at - now
        if utterance_t0 is not None and est_lead_ms >= target_lead_ms:
            delay = max(delay, utterance_t0 + (sent_ms - target_lead_ms) / 1000.0 - now)
        if delay > 0:
            await wait_for_audio_or_flush(delay)
            continue

        if utterance_t0 is None:
            utterance_t0 = now
        frame = bytes(hub._out_buf[:CHUNK_FRAME_BYTES])
        del hub._out_buf[:CHUNK_FRAME_BYTES]
        pieces = hub._playback.take_frame()
        play_at = utterance_t0 + sent_ms / 1000.0
        sent_ms += CHUNK_FRAME_MS
        next_send_at = now + get_burst_step_s()

        on_sent = partial(hub._playback.sent, pieces, play_at) if any(stream for _, stream in pieces) else None
        await _send_frame(hub, frame, last_gen, on_sent=on_sent)


async def flush_downlink(hub: Any, *, wait_for_repeat: bool = True) -> FlushStatus:
    """Clear queued AI audio and send duplicate UDP flush + WS flush to endpoint."""
    hub._flushing += 1
    try:
        return await _flush_downlink(hub, wait_for_repeat)
    finally:
        hub._flushing -= 1
        if hub._out_event is not None:
            hub._out_event.set()


def discard_downlink(hub: Any) -> None:
    """Clear software buffers before a flush or when removing a local route."""
    dropped = len(hub._out_buf)
    hub._out_buf.clear()
    hub._playback.clear()
    hub._out_epoch = hub.stream_epoch
    hub._dtmf_preempted = False
    finish_dtmf(hub)
    hub._out_last_audio_at = None
    hub._last_downlink_sent_at = None
    hub._pacer_gen += 1
    if hub._out_event is not None:
        hub._out_event.set()
    for queue in hub._ui_audio_queues.values():
        while not queue.empty():
            queue.get_nowait()
    hub.telemetry.on_flush(dropped)


async def _flush_downlink(hub: Any, wait_for_repeat: bool) -> FlushStatus:
    discard_downlink(hub)
    ep = hub.active_endpoint
    native = hub.active_native_endpoint
    ep_id = ep.endpoint_id if ep else hub.active_endpoint_id
    udp_peer = hub.udp_peers.get(ep_id) if ep_id else None
    if hub._udp_flush_handle is not None:
        hub._udp_flush_handle.cancel()
        hub._udp_flush_handle = None
        if not hub._udp_flush_result.done():
            hub._udp_flush_result.set_result(False)
    udp_ok = True
    repeat = None
    if udp_peer and hub.udp_transport:
        transport = hub.udp_transport
        loop = asyncio.get_running_loop()
        repeat = hub._udp_flush_result = loop.create_future()

        def send_udp_flush() -> bool:
            try:
                hub._udp_tx_seq = (hub._udp_tx_seq + 1) & 0xFFFFFFFF
                transport.sendto(
                    UDP_AUDIO_HDR.pack(UDP_MAGIC, UDP_TYPE_DOWNLINK, UDP_FLAG_FLUSH, hub._udp_tx_seq),
                    udp_peer,
                )
            except Exception:
                return False
            return True

        def repeat_udp_flush() -> None:
            repeat.set_result(send_udp_flush())
            hub._udp_flush_handle = None
            if hub._out_event is not None:
                hub._out_event.set()

        udp_ok = send_udp_flush()
        hub._udp_flush_handle = loop.call_later(0.005, repeat_udp_flush)
    ws_ok = True
    if ep:
        async with hub._endpoint_send_lock:
            try:
                await asyncio.wait_for(ep.ws.send_text(json.dumps({"type": "flush"})), WS_SEND_TIMEOUT)
            except Exception:
                ws_ok = False
    native_status: FlushStatus | None = None
    if native is not None:
        try:
            native_status = await native.flush(hub.stream_epoch)
        except Exception:
            native_status = "outcome_unknown"
    ui_sent, ui_ok = await hub._flush_ui_audio()
    if repeat is not None:
        if not wait_for_repeat and not repeat.done():
            return "outcome_unknown"
        udp_ok = (await asyncio.shield(repeat)) and udp_ok
    if not udp_ok or not ws_ok or not ui_ok:
        return "outcome_unknown"
    if native_status is not None:
        return native_status
    if ep or repeat is not None or ui_sent:
        return "flush_sent"
    return "flush_completed"
