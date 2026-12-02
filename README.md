<div align="center">

# audio-use

**Hardware-level *Audio Use* for any device — powered by a $5–$25 ESP32-S3.**

Turn an ESP32-S3 (M5Stack StickS3) into a driverless **USB-C full-duplex headset (UAC 2.0 + HID)**, or use the included **desktop virtual-audio bridge**, so Realtime Voice AI (**Gemini Live** / **OpenAI Realtime GA**) can listen, speak, barge in, navigate IVR menus via DTMF, and manage real calls across **iOS, macOS, Windows, and Android** — no phone app, no jailbreak, no Accessibility hacks.

[![Build StickS3 Firmware & Test Gateway](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml)
![Hardware](https://img.shields.io/badge/Hardware-ESP32--S3%20%2F%20StickS3-blue)
![Verified](https://img.shields.io/badge/Verified-iOS%20%7C%20macOS%20%7C%20Windows-brightgreen)
![AI](https://img.shields.io/badge/Voice%20AI-Gemini%20Live%20%7C%20OpenAI%20Realtime%20GA-orange)

[English](README.md) · [简体中文](README.zh-CN.md) · [Windows Setup](docs/SETUP-WINDOWS.md) · [macOS Setup](docs/SETUP-MACOS.md) · [Desktop WeChat / Meeting](docs/DESKTOP-WECHAT.md) · [Protocol](docs/PROTOCOL.md) · [Audio Tuning](docs/TUNING.md)

</div>

---

## Live Hardware Demo (Real iPhone WeChat Call)

<div align="center">

<a href="https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4">
  <img src="docs/assets/demo-iphone-wechat-cover.jpg" width="320" alt="Real iPhone WeChat voice call via M5Stack StickS3 USB-C + Audio Use Gateway">
</a>

<br>

**▶ [Watch Full Demo (720p · 91s · with audio)](https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4)** · [Compact Version (8.3 MB)](https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo-web.mp4)

<sub>Unedited real-world WeChat voice call on a stock USB-C iPhone + M5Stack StickS3 (<code>bridge48k</code>) + Audio Use Gateway + live transcript console. Real-time full-duplex speech &amp; instant barge-in; avatars/names masked.</sub>

</div>

---

## Why *Audio Use*?

We already have **Computer Use**, **Browser Use**, and **Phone Use** — all built around screens, pixels, and clicks. Yet many everyday tasks happen purely over **live audio**: phone calls, WeChat voice calls, courier/delivery check-ins, customer-support IVR menus, and online meetings.

Software-only mobile call agents hit OS sandboxes, Live Captions lag/announcements, or require separate SIP numbers that never touch your personal phone or WeChat.

**`audio-use` takes the simplest universal path:** standard USB audio (`AudioUse Headset`, terminal `0x0402`). Plug in an ESP32-S3 over USB-C — or attach a desktop virtual sound card — and any real-time voice model gains a clean, low-latency, full-duplex audio bus.

> **Relationship to Phone Use (`esp32-iphone-agent`):** `audio-use` is the standalone **ears + mouth** layer (real-time audio), completely decoupled from screen-clicking **Phone Use**. Use it on its own for calls/meetings, or pair it with an upper-layer agent later.

---

## Architecture

One Python gateway, two interchangeable endpoint adapters (hardware USB-C & software virtual sound card), and two native Live AI providers:

```text
[Phone / Computer (USB Audio Host)]   (iOS · macOS · Windows · Android)
        │  ▲  USB-C: Synchronous UAC 2.0 (16 or 48 kHz mono) + HID
        ▼  │
[Adapter 1: M5Stack StickS3 (ESP32-S3, ESP-IDF v5.4)]
        │  ▲  Wi-Fi: UDP 8766 (20ms 16kHz PCM16) + WS 8765 (control/flush/HID)
        ▼  │
[Audio Use Python Gateway (gateway/)]  ◄── [Adapter 2: desktop_audio_bridge.py (BlackHole / VB-Cable)]
  ├── Providers : Gemini Live (gemini-3.8-live) | OpenAI Realtime GA (gpt-realtime-2.1)
  ├── Audio Core: 16↔24 kHz resampler · jitter-resilient pacer · echo guard · DTMF synth
  ├── Call Gate : optional outgoing ringtone filter & auto-unmute on callee speech
  └── Web UI    : model/voice/language switcher · live captions · whisper nudge · dual-channel monitor
```

For low-level transport framing, pacer cushion, ringtone Answer Gate thresholds, and telemetry details, see [docs/TUNING.md](docs/TUNING.md) and [docs/PROTOCOL.md](docs/PROTOCOL.md).

---

## Verification Matrix

Real-hardware results verified so far (honestly separated from unverified platforms):

| Platform / Target | Status | Verified Result / Notes |
|---|---|---|
| **iOS USB-C iPhone + StickS3 (`bridge48k`)** | ✅ Verified | End-to-end **Cellular & WeChat Voice** calls with **Gemini Live** and **OpenAI Realtime GA** over UDP 8766. Measured continuous full-duplex call: **165 s, 0 disconnects, 0 `tx_fail`, 0 clipping**. |
| **macOS CoreAudio + StickS3** | ✅ Verified | Driverless enumeration; 2 s `tone440` capture **64000/64000 B (440 Hz, peak 8000)**; full-duplex 400 ms loopback **0 dropouts**. |
| **Windows 11 + StickS3** | ✅ Verified | Driverless `AudioUse` playback + capture + `HID-compliant headset` (`ErrorCode = 0`); 2 s `tone440` capture **64000/64000 B**. |
| **Desktop Virtual Audio Bridge** | ✅ Implemented | `gateway/desktop_audio_bridge.py` for zero-hardware PC WeChat / Tencent Meeting / Zoom via BlackHole / VB-Cable / VoiceMeeter. |
| **HID Auto Hang-up** | ⚠️ Partial | Consumer Play/Pause (`0xCD`) + Telephony Drop (`0x26`) implemented; mainland WeChat lacks CallKit, iOS cellular HID hang-up still under verification. |
| **Android USB-C / Lightning iPhone** | ⏳ Pending | Android USB routing pending device test; Lightning iPhones require an OTG/Camera Adapter. |

---

## Quick Start

### 1. Run the Gateway (Zero Hardware Needed to Test APIs)

```bash
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use/gateway
python3 -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env        # Set GEMINI_API_KEY and/or OPENAI_API_KEY
python server.py
```

Open `http://127.0.0.1:8765`, pick **Gemini Live** or **OpenAI Realtime**, and use **Browser Mic Test** to verify voice, barge-in, and whisper nudges right away. For hardware boards on LAN, allow inbound **TCP 8765 + UDP 8766**.

### 2. Flash StickS3 Firmware (Prebuilt from CI — No ESP-IDF Needed)

Download an artifact from [GitHub Actions](https://github.com/chenshaorong0118/audio-use/actions) (use **`audio-use-sticks3-bridge48k`** for iPhone Cellular / WeChat calls; `tone440` / `loopback48k` for offline USB tests). Hold StickS3's side PWR/Reset button ~2 s until the green LED blinks, then flash:

```bash
# Initial flash (full merged image at 0x0):
python -m pip install esptool
python -m esptool --chip esp32s3 --port <YOUR_PORT> write_flash 0x0 audio-use-sticks3-bridge48k-merged.bin

# Later app-only updates (preserves NVS Wi-Fi & gateway settings):
python -m esptool --chip esp32s3 --port <YOUR_PORT> write_flash 0x10000 esp32_uac_call_poc.bin
```

### 3. Provision Wi-Fi via SoftAP (No Rebuilding)

Join the board's **`AudioUse-Setup`** Wi-Fi AP and open **`http://192.168.4.1`**. Enter your Wi-Fi credentials and `ws://<gateway-lan-ip>:8765/ws/device`, save to NVS, and reboot.

---

## Documentation

| Doc | Contents |
|---|---|
| [docs/SETUP-WINDOWS.md](docs/SETUP-WINDOWS.md) | Windows gateway setup, firewall rules, StickS3 flashing |
| [docs/SETUP-MACOS.md](docs/SETUP-MACOS.md) | macOS gateway setup, CoreAudio debugging, StickS3 flashing |
| [docs/DESKTOP-WECHAT.md](docs/DESKTOP-WECHAT.md) | Zero-hardware & hardware setups for desktop WeChat / meetings |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | UDP 8766 / WebSocket 8765 wire framing & device test matrix |
| [docs/TUNING.md](docs/TUNING.md) | 48kHz DSP, pacer cushion, Answer Gate, Echo Guard & WAV debug options |

---

## Privacy & Responsible Use

- Local WAV recording (`AUDIO_DEBUG_WAV`) is **OFF by default** (`0`); enable `AUDIO_DEBUG_WAV=1` only when explicitly diagnosing call audio (saved to gitignored `gateway/logs/`).
- `GATEWAY_TOKEN` protects `/ws/device` WebSocket only (not UDP or `/ws/ui`); run on a trusted local network.
- Always comply with local call-recording and AI-disclosure laws, and test only on calls where all participants are informed and consenting.
