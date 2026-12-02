"""Jitter-resilient 20ms downlink audio pacer & barge-in flush helpers."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Optional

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

        # Hold new speech until the redundant flush has also been sent.
        if hub._udp_flush_handle is not None:
            await wait_for_audio_or_flush()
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
        sent_ms += CHUNK_FRAME_MS
        next_send_at = now + get_burst_step_s()

        packet = bytes([WS_FRAME_DOWNLINK_AI]) + frame
        ep = hub.active_endpoint
        ep_id = ep.endpoint_id if ep else hub.active_endpoint_id
        udp_peer = hub.udp_peers.get(ep_id) if ep_id else None
        if udp_peer and hub.udp_transport:
            t0 = loop.time()
            ok = True
            try:
                hub._udp_tx_seq = (hub._udp_tx_seq + 1) & 0xFFFFFFFF
                dgram = UDP_AUDIO_HDR.pack(UDP_MAGIC, UDP_TYPE_DOWNLINK, 0, hub._udp_tx_seq) + frame
                hub.udp_transport.sendto(dgram, udp_peer)
            except Exception:
                ok = False
            hub.telemetry.on_downlink_frame_sent(
                ep_id or "udp", frame, (loop.time() - t0) * 1000.0, len(hub._out_buf), ok
            )
        elif ep:
            t0 = loop.time()
            ok = True
            try:
                await asyncio.wait_for(ep.ws.send_bytes(packet), WS_SEND_TIMEOUT)
            except Exception:
                ok = False
            hub.telemetry.on_downlink_frame_sent(
                ep.endpoint_id, frame, (loop.time() - t0) * 1000.0, len(hub._out_buf), ok
            )
        if hub._pacer_gen == last_gen:
            hub._last_downlink_sent_at = loop.time()
            hub._enqueue_ui_audio(packet)


async def flush_downlink(hub: Any) -> None:
    """Clear queued AI audio and send duplicate UDP flush + WS flush to endpoint."""
    dropped = len(hub._out_buf)
    hub._out_buf.clear()
    hub._out_last_audio_at = None
    hub._last_downlink_sent_at = None
    hub._pacer_gen += 1
    if hub._out_event is not None:
        hub._out_event.set()
    for queue in hub._ui_audio_queues.values():
        while not queue.empty():
            queue.get_nowait()
    hub.telemetry.on_flush(dropped)

    ep = hub.active_endpoint
    ep_id = ep.endpoint_id if ep else hub.active_endpoint_id
    udp_peer = hub.udp_peers.get(ep_id) if ep_id else None
    if hub._udp_flush_handle is not None:
        hub._udp_flush_handle.cancel()
        hub._udp_flush_handle = None
    if udp_peer and hub.udp_transport:
        transport = hub.udp_transport

        def send_udp_flush() -> None:
            try:
                hub._udp_tx_seq = (hub._udp_tx_seq + 1) & 0xFFFFFFFF
                transport.sendto(
                    UDP_AUDIO_HDR.pack(UDP_MAGIC, UDP_TYPE_DOWNLINK, UDP_FLAG_FLUSH, hub._udp_tx_seq),
                    udp_peer,
                )
            except Exception:
                pass

        def repeat_udp_flush() -> None:
            send_udp_flush()
            hub._udp_flush_handle = None
            if hub._out_event is not None:
                hub._out_event.set()

        send_udp_flush()
        hub._udp_flush_handle = asyncio.get_running_loop().call_later(0.005, repeat_udp_flush)
    if ep:
        try:
            await asyncio.wait_for(ep.ws.send_text(json.dumps({"type": "flush"})), WS_SEND_TIMEOUT)
        except Exception:
            pass
    await hub.broadcast_ui({"type": "flush"})
