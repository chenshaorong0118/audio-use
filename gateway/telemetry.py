"""Structured call-link telemetry & optional local WAV tap for Audio Use Gateway.

Writes JSONL telemetry (and optional local-only 16kHz mono WAVs when AUDIO_DEBUG_WAV=1)
to gateway/logs/ (gitignored) so every call can be analyzed quantitatively across:
  - WebSocket uptime, disconnect close codes/reasons, and reconnect intervals
  - Uplink (Endpoint -> Gateway) frame rate, inter-frame gap jitter, and RMS
  - Downlink (Gateway -> Endpoint) pacer frame rate, queue depth, and send latency
  - Remote endpoint heartbeat deltas (underruns_delta, RSSI, UAC rate, USB mount state)
  - Live LLM events (session lifecycle, flushes, tool calls, transcripts)
"""

from __future__ import annotations

import json
import logging
import os
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from audio_dsp import pcm16_rms

logger = logging.getLogger("audiouse.metrics")


class CallTelemetry:
    def __init__(self, logs_dir: Path, *, enabled: Optional[bool] = None) -> None:
        self.live_enabled = False
        self.logs_dir = logs_dir
        self.enabled = enabled is not False and os.getenv("AUDIO_USE_DISABLE_LOGS", "0") != "1"
        if self.enabled:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        self.run_id = stamp
        self.jsonl_path = self.logs_dir / f"call-{stamp}.jsonl"
        self.save_wav = self.enabled and os.getenv("AUDIO_DEBUG_WAV", "0").strip().lower() in ("1", "true", "yes")

        self._uplink_wav: Optional[wave.Wave_write] = None
        self._downlink_wav: Optional[wave.Wave_write] = None
        self._closed = False

        # Per-window (5s) counters
        self._win_start = time.monotonic()
        self._rx_frames = 0
        self._rx_bytes = 0
        self._rx_last_ts: Optional[float] = None
        self._rx_gap_max_ms = 0.0
        self._rx_rms_sum = 0
        self._rx_rms_max = 0

        self._tx_frames = 0
        self._tx_bytes = 0
        self._tx_rms_sum = 0
        self._tx_rms_max = 0
        self._last_tx_rms = 0
        self._last_tx_rms_at = 0.0
        self._tx_send_max_ms = 0.0
        self._tx_send_sum_ms = 0.0
        self._tx_fail = 0
        self._pacer_q_max_ms = 0.0

        self._ai_in_chunks = 0
        self._ai_in_bytes = 0
        self._flushes = 0
        self._tool_calls = 0

        # Per-endpoint cumulative tracking
        self._ep_connect_ts: Dict[str, float] = {}
        self._ep_last_underruns: Dict[str, int] = {}
        self._ep_last_hb: Dict[str, Dict[str, Any]] = {}
        self._ep_total_rx: Dict[str, int] = {}
        self._ep_total_tx: Dict[str, int] = {}

        # Snapshot for /api/metrics
        self.latest_window: Dict[str, Any] = {}
        self.disconnect_history: list[Dict[str, Any]] = []

        self._write_event("gateway_start", {"run_id": self.run_id, "save_wav": self.save_wav})

    def start_live(self) -> None:
        self.live_enabled = True
        self._live_start = time.monotonic()
        self._live_rx = self._live_tx = self._live_fail = self._live_flush = 0
        self._live_up_rms = self._live_down_rms = 0
        self._live_up_at = self._live_down_at = 0.0

    def on_live_downlink(self, pcm16: bytes) -> None:
        if self.live_enabled:
            self._live_tx += 1
            self._live_down_rms, self._live_down_at = pcm16_rms(pcm16), time.monotonic()

    def recent_downlink_rms(self) -> int:
        return self._last_tx_rms if time.monotonic() - self._last_tx_rms_at < 2.0 else 0

    def live_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        elapsed = max(now - self._live_start, 0.001)
        snapshot = {
            "uplink_rms": self._live_up_rms if now - self._live_up_at < 1.5 else 0,
            "downlink_rms": self._live_down_rms if now - self._live_down_at < 1.5 else 0,
            "uplink_fps": round(self._live_rx / elapsed, 1),
            "downlink_fps": round(self._live_tx / elapsed, 1),
            "tx_fail": self._live_fail, "flushes": self._live_flush,
        }
        self._live_start = now
        self._live_rx = self._live_tx = 0
        return snapshot

    def _write_event(self, event: str, data: Dict[str, Any]) -> None:
        if not self.enabled:
            return
        rec = {
            "ts": round(time.time(), 3),
            "iso": datetime.now().isoformat(timespec="milliseconds"),
            "event": event,
            **data,
        }
        try:
            with self.jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _open_wav(self, suffix: str) -> Optional[wave.Wave_write]:
        if not self.save_wav:
            return None
        wf = None
        try:
            wf = wave.open(str(self.logs_dir / f"call-{self.run_id}_{suffix}.wav"), "wb")
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            return wf
        except Exception:
            if wf is not None:
                try:
                    wf.close()
                except Exception:
                    pass
            return None

    def close(self) -> None:
        """Finalize headers and prevent late callbacks reopening recordings.

        JSONL writes use a context manager per event, so no JSONL handle stays
        open between events. Force out the final partial metrics window.
        """
        if self._closed:
            return
        self._closed = True
        self.maybe_flush_window(None, 0, force=True)
        self.close_wavs()
        self.save_wav = False
        self.enabled = False

    def close_wavs(self) -> None:
        for attr in ("_uplink_wav", "_downlink_wav"):
            wf = getattr(self, attr)
            if wf is not None:
                try:
                    wf.close()
                except Exception:
                    pass
                setattr(self, attr, None)

    def on_endpoint_connect(self, ep_id: str, client_host: str, active_id: Optional[str]) -> None:
        self._ep_connect_ts[ep_id] = time.monotonic()
        self._ep_total_rx[ep_id] = 0
        self._ep_total_tx[ep_id] = 0
        self._write_event(
            "endpoint_connect",
            {"endpoint_id": ep_id, "client": client_host, "active_id": active_id},
        )

    def on_endpoint_disconnect(
        self, ep_id: str, close_code: Optional[int], reason: str
    ) -> None:
        now = time.monotonic()
        uptime_s = round(now - self._ep_connect_ts.get(ep_id, now), 2)
        item = {
            "endpoint_id": ep_id,
            "uptime_s": uptime_s,
            "close_code": close_code,
            "reason": reason,
            "rx_frames": self._ep_total_rx.get(ep_id, 0),
            "tx_frames": self._ep_total_tx.get(ep_id, 0),
            "last_hb": self._ep_last_hb.get(ep_id, {}),
        }
        self.disconnect_history.append(item)
        if len(self.disconnect_history) > 50:
            self.disconnect_history.pop(0)
        logger.warning(
            "Endpoint %s disconnected after %.1fs (code=%s reason=%r rx=%d tx=%d last_rssi=%s udf=%s)",
            ep_id,
            uptime_s,
            close_code,
            reason,
            item["rx_frames"],
            item["tx_frames"],
            item["last_hb"].get("rssi"),
            item["last_hb"].get("underruns"),
        )
        self._write_event("endpoint_disconnect", item)
        for records in (self._ep_connect_ts, self._ep_last_underruns,
                        self._ep_last_hb, self._ep_total_rx, self._ep_total_tx):
            records.pop(ep_id, None)

    def on_heartbeat(self, ep_id: str, status: Dict[str, Any]) -> None:
        prev_u = self._ep_last_underruns.get(ep_id)
        cur_u = status.get("underruns")
        udf_delta = 0
        if isinstance(cur_u, int):
            if prev_u is not None and cur_u >= prev_u:
                udf_delta = cur_u - prev_u
            self._ep_last_underruns[ep_id] = cur_u
        snap = dict(status)
        snap["underruns_delta"] = udf_delta
        self._ep_last_hb[ep_id] = snap
        self._write_event("heartbeat", {"endpoint_id": ep_id, **snap})

    def on_uplink_frame(self, ep_id: str, pcm16: bytes, rms: int) -> None:
        now = time.monotonic()
        if self.live_enabled:
            self._live_rx += 1
            self._live_up_rms, self._live_up_at = rms, now
        if self._rx_last_ts is not None:
            gap_ms = (now - self._rx_last_ts) * 1000.0
            if gap_ms > self._rx_gap_max_ms and gap_ms < 5000.0:
                self._rx_gap_max_ms = gap_ms
        self._rx_last_ts = now
        self._rx_frames += 1
        self._rx_bytes += len(pcm16)
        self._rx_rms_sum += rms
        if rms > self._rx_rms_max:
            self._rx_rms_max = rms
        self._ep_total_rx[ep_id] = self._ep_total_rx.get(ep_id, 0) + 1

        if self.save_wav:
            if self._uplink_wav is None:
                self._uplink_wav = self._open_wav("uplink")
            if self._uplink_wav is not None:
                try:
                    self._uplink_wav.writeframes(pcm16)
                except Exception:
                    pass

    def on_ai_audio_enqueued(self, pcm16: bytes, queue_bytes: int) -> None:
        self._ai_in_chunks += 1
        self._ai_in_bytes += len(pcm16)
        q_ms = queue_bytes / 32.0
        if q_ms > self._pacer_q_max_ms:
            self._pacer_q_max_ms = q_ms

    def on_downlink_frame_sent(
        self, ep_id: str, pcm16: bytes, send_ms: float, queue_bytes: int, ok: bool
    ) -> None:
        if self.live_enabled:
            if ok:
                self.on_live_downlink(pcm16)
            else:
                self._live_fail += 1
        if ok:
            rms = self._live_down_rms if self.live_enabled else pcm16_rms(pcm16)
            self._tx_rms_sum += rms
            self._tx_rms_max = max(self._tx_rms_max, rms)
            self._last_tx_rms, self._last_tx_rms_at = rms, time.monotonic()
            self._tx_frames += 1
            self._tx_bytes += len(pcm16)
            self._tx_send_sum_ms += send_ms
            if send_ms > self._tx_send_max_ms:
                self._tx_send_max_ms = send_ms
            self._ep_total_tx[ep_id] = self._ep_total_tx.get(ep_id, 0) + 1
        else:
            self._tx_fail += 1
        q_ms = queue_bytes / 32.0
        if q_ms > self._pacer_q_max_ms:
            self._pacer_q_max_ms = q_ms

        if self.save_wav and ok:
            if self._downlink_wav is None:
                self._downlink_wav = self._open_wav("downlink")
            if self._downlink_wav is not None:
                try:
                    self._downlink_wav.writeframes(pcm16)
                except Exception:
                    pass

    def on_flush(self, dropped_bytes: int) -> None:
        if self.live_enabled:
            self._live_flush += 1
        self._flushes += 1
        self._write_event("flush", {"dropped_ms": round(dropped_bytes / 32.0, 1)})

    def on_tool_call(self, name: str, args: Dict[str, Any], result: str) -> None:
        self._tool_calls += 1
        self._write_event("tool_call", {"name": name, "args": args, "result": result})

    def on_provider_event(self, kind: str, detail: Dict[str, Any]) -> None:
        self._write_event(f"provider_{kind}", detail)

    def on_transcript(self, role: str, text: str, is_final: bool) -> None:
        if text:
            self._write_event("transcript", {"role": role, "text": text, "final": is_final})

    def maybe_flush_window(self, active_ep_id: Optional[str], queue_bytes: int, *, force: bool = False) -> Optional[Dict[str, Any]]:
        now = time.monotonic()
        dt = now - self._win_start
        if dt < 5.0 and not force:
            return None
        dt = max(dt, 1e-6)

        has_activity = (
            self._rx_frames > 0
            or self._tx_frames > 0
            or self._ai_in_chunks > 0
            or self._flushes > 0
        )
        hb = self._ep_last_hb.get(active_ep_id or "", {})
        snap = {
            "window_s": round(dt, 2),
            "active_ep": active_ep_id,
            "rx_fps": round(self._rx_frames / dt, 1),
            "rx_gap_max_ms": round(self._rx_gap_max_ms, 1),
            "rx_rms_avg": int(self._rx_rms_sum / self._rx_frames) if self._rx_frames else 0,
            "rx_rms_max": self._rx_rms_max,
            "tx_fps": round(self._tx_frames / dt, 1),
            "tx_rms_avg": int(self._tx_rms_sum / self._tx_frames) if self._tx_frames else 0,
            "tx_rms_max": self._tx_rms_max,
            "tx_send_avg_ms": round(self._tx_send_sum_ms / self._tx_frames, 2) if self._tx_frames else 0.0,
            "tx_send_max_ms": round(self._tx_send_max_ms, 2),
            "tx_fail": self._tx_fail,
            "pacer_q_ms": round(queue_bytes / 32.0, 1),
            "pacer_q_max_ms": round(self._pacer_q_max_ms, 1),
            "ai_in_chunks": self._ai_in_chunks,
            "ai_in_ms": round(self._ai_in_bytes / 32.0, 1),
            "flushes": self._flushes,
            "tool_calls": self._tool_calls,
            "esp_rssi": hb.get("rssi"),
            "esp_uac_rate": hb.get("uac_rate"),
            "esp_underruns": hb.get("underruns"),
            "esp_underruns_delta": hb.get("underruns_delta", 0),
        }

        # Reset window
        self._win_start = now
        self._rx_frames = 0
        self._rx_bytes = 0
        self._rx_gap_max_ms = 0.0
        self._rx_rms_sum = 0
        self._rx_rms_max = 0
        self._tx_frames = 0
        self._tx_bytes = 0
        self._tx_rms_sum = 0
        self._tx_rms_max = 0
        self._tx_send_max_ms = 0.0
        self._tx_send_sum_ms = 0.0
        self._tx_fail = 0
        self._pacer_q_max_ms = 0.0
        self._ai_in_chunks = 0
        self._ai_in_bytes = 0
        self._flushes = 0
        self._tool_calls = 0

        self.latest_window = snap
        if has_activity:
            self._write_event("window_metrics", snap)
            logger.info(
                "[METRICS %s] up=%.1ffps(gap_max=%.0fms rms=%d/%d) | "
                "dn=%.1ffps(rms=%d/%d q=%.0f/%.0fms send=%.1f/%.1fms fail=%d) | "
                "ai=%.0fms(%dch flush=%d) | esp(rssi=%s udf=%s +%s %sHz)",
                active_ep_id or "-",
                snap["rx_fps"],
                snap["rx_gap_max_ms"],
                snap["rx_rms_avg"],
                snap["rx_rms_max"],
                snap["tx_fps"],
                snap["tx_rms_avg"],
                snap["tx_rms_max"],
                snap["pacer_q_ms"],
                snap["pacer_q_max_ms"],
                snap["tx_send_avg_ms"],
                snap["tx_send_max_ms"],
                snap["tx_fail"],
                snap["ai_in_ms"],
                snap["ai_in_chunks"],
                snap["flushes"],
                snap["esp_rssi"],
                snap["esp_underruns"],
                snap["esp_underruns_delta"],
                snap["esp_uac_rate"],
            )
        return snap
