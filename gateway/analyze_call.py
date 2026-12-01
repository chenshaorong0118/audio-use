"""Quick call telemetry & WAV diagnostic report for Audio Use Gateway logs.

Usage:
  python analyze_call.py                  # Analyze latest call-*.jsonl in gateway/logs/
  python analyze_call.py logs/call-xxx.jsonl
"""

from __future__ import annotations

import json
import sys
import wave
from pathlib import Path
from typing import Any, Dict, List


def analyze_wav(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    import struct

    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        n = wf.getnframes()
        raw = wf.readframes(n)
    if n == 0:
        return {"duration_s": 0.0}
    samples = struct.unpack(f"<{n}h", raw)
    peak = max(abs(s) for s in samples)
    clipped = sum(1 for s in samples if abs(s) >= 32760)
    # Count 20ms silence pockets inside active speech windows
    win = 320  # 20ms at 16kHz
    silent_frames = 0
    active_frames = 0
    zero_gaps_inside_speech = 0
    prev_active = False
    for off in range(0, n - win + 1, win):
        blk = samples[off : off + win]
        p = max(abs(x) for x in blk)
        if p < 50:
            silent_frames += 1
            if prev_active:
                zero_gaps_inside_speech += 1
            prev_active = False
        else:
            active_frames += 1
            prev_active = True
    return {
        "duration_s": round(n / sr, 2),
        "peak": peak,
        "clipped_samples": clipped,
        "active_20ms_frames": active_frames,
        "silent_20ms_frames": silent_frames,
        "speech_to_silence_transitions": zero_gaps_inside_speech,
    }


def main() -> None:
    base = Path(__file__).resolve().parent / "logs"
    if len(sys.argv) > 1:
        jsonl = Path(sys.argv[1])
    else:
        files = sorted(base.glob("call-*.jsonl"))
        if not files:
            print(f"No call-*.jsonl found in {base}")
            return
        jsonl = files[-1]

    events: List[Dict[str, Any]] = []
    for line in jsonl.read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(json.loads(line))

    disconnects = [e for e in events if e.get("event") == "endpoint_disconnect"]
    windows = [e for e in events if e.get("event") == "window_metrics"]
    flushes = [e for e in events if e.get("event") == "flush"]
    tools = [e for e in events if e.get("event") == "tool_call"]

    print(f"=== Audio Use Call Report: {jsonl.name} ===")
    print(f"Total events: {len(events)} | 5s active windows: {len(windows)} | Disconnects: {len(disconnects)} | Flushes: {len(flushes)} | Tool calls: {len(tools)}")

    if disconnects:
        print("\n-- Disconnects --")
        for d in disconnects:
            print(
                f"  {d['iso']} ep={d['endpoint_id']} uptime={d['uptime_s']}s "
                f"code={d.get('close_code')} reason={d.get('reason')!r} "
                f"rx={d.get('rx_frames')} tx={d.get('tx_frames')} rssi={d.get('last_hb', {}).get('rssi')}"
            )

    if windows:
        rx_fps = [w["rx_fps"] for w in windows if w["rx_fps"] > 0]
        tx_fps = [w["tx_fps"] for w in windows if w["tx_fps"] > 0]
        gaps = [w["rx_gap_max_ms"] for w in windows if w["rx_gap_max_ms"] > 0]
        sends = [w["tx_send_max_ms"] for w in windows if w["tx_send_max_ms"] > 0]
        qs = [w["pacer_q_max_ms"] for w in windows]
        rssis = [w["esp_rssi"] for w in windows if isinstance(w.get("esp_rssi"), int)]
        print("\n-- Link Quality Summary --")
        if rx_fps:
            print(f"  Uplink   fps: avg={sum(rx_fps)/len(rx_fps):.1f} min={min(rx_fps):.1f} | max Wi-Fi gap={max(gaps, default=0.0):.1f}ms")
        if tx_fps:
            print(f"  Downlink fps: avg={sum(tx_fps)/len(tx_fps):.1f} | max TCP send={max(sends, default=0.0):.2f}ms | max pacer queue={max(qs):.0f}ms")
        if rssis:
            print(f"  ESP32   RSSI: min={min(rssis)} dBm avg={sum(rssis)/len(rssis):.1f} dBm")
        print(f"  Total tx_fail: {sum(w['tx_fail'] for w in windows)}")

    if tools:
        print("\n-- Tool Calls --")
        for t in tools:
            print(f"  {t['iso']} {t['name']}({t['args']}) -> {t['result']}")

    stem = jsonl.stem
    for suffix in ("uplink", "downlink"):
        wp = jsonl.parent / f"{stem}_{suffix}.wav"
        info = analyze_wav(wp)
        if info:
            print(f"\n-- WAV {wp.name} --")
            for k, v in info.items():
                print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
