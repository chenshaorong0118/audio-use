# Audio Pipeline & Telephony Tuning Guide

This document collects the low-level transport, DSP, pacer, and telephony-gating parameters tuned during real iPhone Cellular / WeChat Voice hardware tests. Keeping them here keeps the main README focused on *Audio Use* architecture while preserving every verified engineering detail.

---

## 1. Real-Time Audio Transport (UDP 8766 + WS 8765)

- **Why UDP for audio:** Carrying 20 ms real-time PCM frames over TCP WebSocket caused head-of-line stalls and disconnects during 300–550 ms Wi-Fi congestion windows.
- **Framing:** Every audio datagram is **648 bytes**:
  - 8-byte header: magic `AU` (2 B) + type (1 B: `0x01` uplink, `0x02` downlink, `0x03` hello) + flags (1 B: `0x01` flush) + `seq_le` (4 B uint32 LE)
  - 640-byte payload: 320 samples of 16 kHz / 16-bit signed LE mono PCM (20 ms)
- **Control channel:** WebSocket (`8765 /ws/device`) remains the control link for 2 s status heartbeats, flush notifications, and HID Telephony commands, and serves as the fallback audio transport for `desktop_audio_bridge.py`.
- **Port convention:** UDP automatically binds to `GATEWAY_PORT + 1` (default `8766`).

---

## 2. 48 kHz ↔ 16 kHz Hardware DSP (`bridge48k`)

- **Why `bridge48k` is recommended for iOS:** iOS VoIP apps (including WeChat Voice) negotiate and route 48 kHz USB headsets more reliably than 16 kHz-only headsets.
- **On-board conversion:** The ESP32-S3 runs a phase-continuous 3:1 converter (3-sample averaging 48→16 kHz on uplink, linear interpolation 16→48 kHz on downlink) so Wi-Fi/UDP stays lightweight at 16 kHz (256 kbps/direction).

---

## 3. Downlink Pacer & Barge-In Flush (`gateway/pacer.py`)

- **Target cushion:** The pacer targets **~650 ms lead** (`TARGET_LEAD_MS = 650.0`) inside the ESP32-S3's **256 KB PSRAM playback ring buffer**, with **3 ms** spaced refill steps (`BURST_STEP_S = 0.003`).
- **Observed resilience:** Survived 300–550 ms Mac Wi-Fi stalls without underrun stutter in live iPhone calls.
- **Tail padding & queue cap:** Trailing partial frames are zero-padded after **60 ms idle** (`TAIL_IDLE_S = 0.060`); the gateway downlink buffer is capped at **30 seconds** (`MAX_OUT_BYTES`) so excess audio is dropped rather than growing unbounded behind a slow peer.
- **Barge-in flush:** On user interruption, the gateway clears queued audio, sends **duplicate UDP flush packets** (5 ms apart, holding new speech until the second flush goes out), plus a WebSocket `flush` control message.

---

## 4. Optional Outgoing Call Answer Gate (`gateway/call_gate.py` & `audio_dsp.py`)

When placing outgoing cellular or WeChat calls, ringback tones would otherwise trigger the AI before the callee answers:

- **`auto_smart` (default):** Filters outgoing ringback tones on raw (pre-AGC) audio and opens the AI gate upon:
  - Callee speech (**≥ 400 ms** of changing voiced evidence, replaying up to **700 ms** of chronological preroll so the opening "喂?" is never clipped), OR
  - Detected ringtone cutoff.
- **`manual`:** Hold AI muted until you press `Spacebar` or click the Answer/Unmute button in the Web console.
- **`auto_mic`:** Opens the gate as soon as the host activates the USB microphone stream (handy for incoming calls).
- **Safety & lifecycle guards:**
  - Hardware `mic_active=false`, digital silence, and missing packets never trigger automatic pickup.
  - Armed sessions closed by upstream `1008` / inactivity enter sleep mode and auto-reconnect upon pickup.
  - After active hardware traffic, **4 seconds** of continuous `mic_active=false && spk_active=false` heartbeats automatically re-arm the gate for the next call.
  - Speech-triggered pickup skips any optional `ai_speak_first` opening nudge to avoid talking over the callee.

---

## 5. Uplink AGC & Echo Guard (`gateway/audio_dsp.py`)

- `UplinkAGC` applies a noise gate (`noise_gate_rms = 55.0`) and bounded gain (`target_rms = 3200.0`, `max_gain = 4.0`).
- During active AI playback and for **700 ms** afterward (`is_ai_playing()`), the echo guard freezes AGC gain, attenuates quiet uplink below raw **RMS 550**, and passes louder human barge-in speech unchanged.

---

## 6. Telemetry & Local WAV Debugging (`gateway/telemetry.py`)

- Structured JSONL metrics are written to gitignored `gateway/logs/` and exposed via `GET /api/metrics`.
- **Privacy default:** Local WAV recording (`AUDIO_DEBUG_WAV`) defaults to **OFF (`0`)**. To capture uplink/downlink 16 kHz WAVs for offline diagnosis with `python gateway/analyze_call.py`, set `AUDIO_DEBUG_WAV=1` in `gateway/.env`.
- Disable all file logs with `AUDIO_USE_DISABLE_LOGS=1`.

---

## 7. SoftAP Provisioning & Security Notes

- First boot (or repeated STA failures) opens **`AudioUse-Setup`** at **`http://192.168.4.1`** to store Wi-Fi credentials, `ws://<gateway-ip>:8765/ws/device`, and optional token in NVS (`CONFIG_HTTPD_MAX_REQ_HDR_LEN=2048` for Safari/Chrome).
- `GATEWAY_TOKEN` authenticates `/ws/device` WebSocket connections only; it does not encrypt or authenticate UDP audio or `/ws/ui`. Run on a trusted LAN.
