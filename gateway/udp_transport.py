"""Connectionless UDP 20ms PCM16 audio transport for hardware endpoints."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from audio_dsp import pcm16_rms
from protocol import (
    CHUNK_FRAME_BYTES,
    UDP_AUDIO_HDR,
    UDP_MAGIC,
    UDP_TYPE_HELLO,
    UDP_TYPE_UPLINK,
)

logger = logging.getLogger("audiouse.udp")


class UdpAudioProtocol(asyncio.DatagramProtocol):
    """Receives 20ms uplink PCM datagrams and binds UDP peer addresses to WS endpoints."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        hub_getter: Callable[[], Any],
    ) -> None:
        self.loop = loop
        self._hub_getter = hub_getter
        self._uplink_q: asyncio.Queue[tuple[bytes, int, float]] = asyncio.Queue(maxsize=100)
        self._consumer = loop.create_task(self._uplink_loop())

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._hub_getter().udp_transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) < UDP_AUDIO_HDR.size:
            return
        magic, ptype, _flags, seq = UDP_AUDIO_HDR.unpack_from(data, 0)
        if magic != UDP_MAGIC:
            return
        if not (
            (ptype == UDP_TYPE_UPLINK and len(data) == UDP_AUDIO_HDR.size + CHUNK_FRAME_BYTES)
            or (ptype == UDP_TYPE_HELLO and len(data) == UDP_AUDIO_HDR.size)
        ):
            return

        hub = self._hub_getter()
        ip = addr[0]
        ep_id = None
        for cid, ep in hub.endpoints.items():
            if ep.ws.client and ep.ws.client.host == ip:
                ep_id = cid
                break
        if ep_id is None:
            return
        if hub.udp_peers.get(ep_id) != addr:
            hub.udp_peers[ep_id] = addr
            logger.info("UDP audio peer bound: %s <-> %s:%d", ep_id, addr[0], addr[1])
            hub._ensure_pacer()

        if ptype == UDP_TYPE_UPLINK and len(data) == UDP_AUDIO_HDR.size + CHUNK_FRAME_BYTES:
            prev = hub._udp_rx_last_seq.get(ep_id)
            if prev is not None and seq > prev + 1 and (seq - prev - 1) < 1000:
                hub.udp_rx_lost += seq - prev - 1
            hub._udp_rx_last_seq[ep_id] = seq

            pcm = data[UDP_AUDIO_HDR.size :]
            hub.telemetry.on_uplink_frame(ep_id, pcm, pcm16_rms(pcm))
            if ep_id == hub.active_endpoint_id or hub.active_endpoint_id is None:
                try:
                    self._uplink_q.put_nowait((pcm, hub._call_generation, self.loop.time()))
                except asyncio.QueueFull:
                    pass

    async def _uplink_loop(self) -> None:
        while True:
            pcm, generation, timestamp = await self._uplink_q.get()
            try:
                await self._hub_getter().forward_uplink(pcm, generation, timestamp)
            except Exception:
                logger.exception("Uplink frame failed; keeping UDP consumer alive")
            finally:
                self._uplink_q.task_done()
