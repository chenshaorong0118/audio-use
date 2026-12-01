<div align="center">

# audio-use

**A USB headset bridge for real-time voice AI, built on ESP32-S3.**

Connect a M5Stack StickS3 to a phone or computer as a driverless **UAC 2.0 full-duplex headset + HID**. The board carries call audio over Wi-Fi to a Python gateway running **Gemini Live** or **OpenAI Realtime GA**. See the verification matrix for tested devices and remaining limitations.

[![Build StickS3 Firmware & Test Gateway](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml)

[English](README.md) · [简体中文](README.zh-CN.md) · [Windows Setup](docs/SETUP-WINDOWS.md) · [macOS Setup](docs/SETUP-MACOS.md) · [Desktop WeChat / Meeting](docs/DESKTOP-WECHAT.md) · [Protocol & Matrix](docs/PROTOCOL.md)

</div>

## How it works

The host sees an ordinary USB headset (`AudioUse Headset`, terminal `0x0402`). Audio routing uses the host's USB audio support, without a phone app or jailbreak. Compatibility depends on the device and call app; Android remains unverified.

```text
Phone / computer (USB audio host)
        ⇅ USB-C: synchronous UAC 2.0, PCM16 mono, 16 or 48 kHz + HID
M5Stack StickS3 (ESP32-S3, ESP-IDF v5.4)
        ⇅ Wi-Fi: UDP 8766 — 20 ms, 16 kHz PCM16 audio
        ⇅ WebSocket 8765 /ws/device — JSON status, flush, HID hook
Python gateway (macOS / Windows / Linux)
        ├── Gemini Live: gemini-3.8-live (16 kHz input / 24 kHz output)
        ├── OpenAI Realtime GA: gpt-realtime-2.1 (24 kHz both ways)
        ├── Web console: provider/model/voice, language, endpoint, monitor
        └── Optional desktop virtual-audio bridge: WebSocket audio fallback
```

Hardware audio uses **connectionless UDP**, replacing the TCP audio path and removing TCP head-of-line stalls and the audio disconnects observed with that path. Each audio datagram is **648 bytes**: an 8-byte header (`AU` + type + flags + `seq_le`, a 32-bit little-endian sequence number) and **640 bytes of PCM16** (320 samples, 20 ms at 16 kHz). UDP does not retransmit lost packets or guarantee delivery. WebSocket remains the control channel and carries fallback audio for the desktop virtual-audio bridge. See [the protocol](docs/PROTOCOL.md) for exact framing.

## Gateway features

- **Two live providers:** Gemini Live (`gemini-3.8-live`) and OpenAI Realtime **GA** (`gpt-realtime-2.1`, default voice `marin`). OpenAI uses `semantic_vad` with medium eagerness and explicit `response.cancel` on barge-in; interruption clears queued audio and sends a device flush.
- **Smart Call Answer Gate (no firmware changes):** default `auto_smart` filters WeChat/cellular outgoing ringtones and unmutes AI on callee speech (at least **400 ms of changing voiced evidence**, with up to **700 ms chronological preroll** to preserve the opening “喂?”) or detected ringtone cutoff. Mac real-time call monitoring stays audible while ringing. Supports `manual` (Spacebar / one-click 📞 answer-and-unmute override), `auto_mic` for incoming calls, optional `ai_speak_first` opening nudge, and `arm_call` between calls. A hardware-disabled microphone blocks automatic activation; digital silence and missing packets cannot establish pickup. Armed sessions closed with 1008/inactivity sleep until pickup and reconnect automatically. After observed hardware activity, 4 seconds of explicit mic+speaker idle heartbeats automatically rearm the gate. Speech-triggered pickup does not inject an opening nudge.
- **Audio processing:** streaming 16↔24 kHz resampling, `UplinkAGC` with a noise gate and bounded gain, and a **20 ms downlink pacer targeting ~650 ms lead** in the ESP32's **256 KB PSRAM ring buffer**, with **3 ms spaced refill**. Trailing partial frames are zero-padded after **60 ms idle**; barge-in sends duplicate UDP flush packets. The gateway downlink queue is capped at 30 seconds; excess new audio is dropped. During AI playback and for 700 ms after sending, the echo guard freezes AGC gain, attenuates uplink below raw RMS 550, and passes louder speech unchanged.
- **Web console:** model/voice dropdowns, Chinese/English language lock or automatic language selection, live transcripts, owner text nudges, browser-microphone testing, and an active-endpoint switcher for hardware and desktop bridges.
- **Real-time dual-channel Mac call monitor:** listen to caller and AI audio in the browser. Downlink `/ws/ui` audio uses per-client bounded, non-blocking queues so slow browsers cannot stall the UDP pacer. Use headphones to avoid acoustic feedback.
- **Call actions:** synthesized DTMF (`press_dtmf`) and HID call-control commands (`hang_up`); HID command delivery is implemented, but successful host/app hang-up is not universally verified.
- **Diagnostics:** structured JSONL telemetry, `/api/metrics`, and local uplink/downlink WAV analysis via `gateway/analyze_call.py`. Logs and WAVs go to ignored `gateway/logs/`; WAV capture defaults to enabled (`AUDIO_DEBUG_WAV=1`), and can be disabled with `AUDIO_DEBUG_WAV=0`.
- **Desktop mode:** `gateway/desktop_audio_bridge.py` connects virtual audio devices (BlackHole / VB-Cable / VoiceMeeter) to the same gateway without a board. See [desktop setup](docs/DESKTOP-WECHAT.md).

## Verification matrix

These are the reported real-hardware results, not a claim that every OS, app, or HID action works. The 165 s result below is a measured call, not a guarantee for all networks.

| Target | Verified result / remaining work |
|---|---|
| **Windows 11 + StickS3** | Driverless enumeration and 2 s `tone440` capture: **64000/64000 B**. |
| **macOS CoreAudio + StickS3** | Driverless enumeration; 2 s `tone440` capture: **64000/64000 B, peak=8000, 440 Hz**. Full-duplex **400 ms loopback: peak=9999/10000, 660 Hz, 0 dropouts**. These are local audio tests, not verification of every Mac call app. |
| **iOS USB-C iPhone + StickS3 `bridge48k`** | End-to-end **Cellular and WeChat Voice** calls with **Gemini Live and OpenAI Realtime GA** over **UDP 8766** verified. Recorded continuous full-duplex call: **165 s, 0 disconnects, 0 `tx_fail`, 0 clipping**. |
| **Gateway answer gate / downlink pacer** | Live-verified ringtone filtering and automatic AI unmute; the ~650 ms cushion survived **300–550 ms Mac Wi-Fi stalls without underrun stutter** in tested calls. These are observed results, not guarantees for all audio or networks. |
| **HID auto hang-up** | Implemented: Consumer Play/Pause **`0xCD`** + Telephony Drop **`0x26`**. Mainland WeChat lacks CallKit; automatic WeChat hang-up is not verified. **iOS cellular HID hang-up remains under verification.** |
| **Lightning iPhones** | Require an **OTG/Camera Adapter**, rather than a plain USB-C-to-Lightning charge cable. No Lightning call result is claimed here. |
| **Android USB-C** | **Pending real-device verification**, including USB audio routing and call control. |

CI is configured to run gateway tests and build the five firmware variants below. The workflow configuration alone is not evidence of a particular GitHub Actions run passing. Hardware results above are separate from CI checks.

## Firmware variants

All variants expose synchronous UAC 2.0, PCM16 mono, plus HID, without an explicit feedback endpoint. CI uses ESP-IDF v5.4 and publishes artifacts named `audio-use-sticks3-<variant>`.

| Variant | USB rate | Purpose |
|---|---|---|
| `bridge` | 16 kHz | Wi-Fi gateway bridge, native internal 16 kHz audio. |
| **`bridge48k`** | **48 kHz** | **Recommended for iOS VoIP / WeChat.** Phase-continuous 3:1 DSP between USB 48 kHz and internal 16 kHz (three-sample averaging down, linear interpolation up); network audio stays at 16 kHz. |
| `loopback` | 16 kHz | Offline 400 ms digital full-duplex loopback. |
| `loopback48k` | 48 kHz | Offline loopback with the same 48↔16 kHz DSP. |
| `tone440` | 16 kHz | Offline pulsed 440 Hz microphone test tone and speaker level monitoring. |

## Quick start

### 1. Start the gateway

```bash
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use/gateway
python3 -m venv .venv
source .venv/bin/activate  # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env      # Windows PowerShell: Copy-Item .env.example .env
# Edit .env: set GEMINI_API_KEY and/or OPENAI_API_KEY
python server.py
```

Open `http://127.0.0.1:8765`, choose a provider, model, voice, language and endpoint, then start the AI session. Browser Mic Test can check the provider before connecting hardware. For a board, allow inbound **TCP 8765 and UDP 8766** on the gateway's LAN interface. UDP uses `GATEWAY_PORT + 1`; it has no separate port environment variable.

### 2. Flash a firmware artifact

Download and extract the desired artifact from a successful [GitHub Actions run](https://github.com/chenshaorong0118/audio-use/actions). Use `bridge48k` for iPhone calls, or `tone440` / `loopback` for offline USB tests. Enter StickS3 download mode (hold the side PWR/Reset button about 2 s until the green LED blinks) and select the resulting serial port.

First installation, using a merged image at **`0x0`**:

```bash
python -m pip install esptool
python -m esptool --chip esp32s3 --port <YOUR_PORT> write_flash 0x0 audio-use-sticks3-bridge48k-merged.bin
```

For subsequent app-only updates with the same partition layout, flash the artifact's **`esp32_uac_call_poc.bin` at `0x10000`**. This preserves NVS Wi-Fi, gateway URL and token settings; do not erase flash. Treat merged-image flashing as initial installation, not the NVS-preserving update procedure.

```bash
python -m esptool --chip esp32s3 --port <YOUR_PORT> write_flash 0x10000 esp32_uac_call_poc.bin
```

### 3. Provision Wi-Fi without rebuilding

With `bridge` / `bridge48k`, join **`AudioUse-Setup`** and open **`http://192.168.4.1`** manually. Enter Wi-Fi credentials, `ws://<gateway-lan-ip>:8765/ws/device`, and the optional gateway token. Save to NVS and reboot. The firmware also opens the setup AP after repeated STA connection failures; after joining Wi-Fi it returns to STA mode, with the portal available at **`http://<esp32-ip>/`**.

`sdkconfig.defaults` sets **`CONFIG_HTTPD_MAX_REQ_HDR_LEN=2048`** for modern Safari/Chrome request headers. NVS provisioning removes the need to compile personal Wi-Fi credentials into firmware.

`GATEWAY_TOKEN` checks `/ws/device` WebSocket connections only; it does **not** authenticate UDP audio or the web console. Run the current gateway and provisioning portal on a trusted local network.

## Remaining verification

- Android USB-C enumeration, audio routing and real calls.
- iOS cellular HID hang-up and app-specific HID behavior; mainland WeChat has no CallKit integration.
- Additional call apps, devices and longer network-stability runs beyond the measured results above.

## Responsible use

Follow applicable call-recording and AI-disclosure requirements. Use and test on calls where participants are informed and consenting; local telemetry can contain transcripts and audio. Never commit `.env`, personal Wi-Fi settings, logs, WAVs, or local launch/test scripts.
