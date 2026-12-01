<div align="center">

# esp32-live-call-agent (CallStick)

**Hardware-level *Audio Use* for any device — powered by a $5–$25 ESP32-S3.**

Turn an ESP32-S3 (M5Stack StickS3 / XIAO ESP32S3) into a driverless **USB-C full-duplex headset (UAC 2.0 + HID Telephony)** so Realtime Voice AI agents (**Gemini Live API** / **OpenAI Realtime API**) can listen, speak, interrupt, navigate IVR menus via DTMF, and hang up across **iOS, Android, macOS, and Windows** — with zero phone apps, no jailbreak, and no Accessibility hacks.

[![Build StickS3 Firmware & Test Gateway](https://github.com/chenshaorong0118/esp32-live-call-agent/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/esp32-live-call-agent/actions/workflows/build.yml)
![Target](https://img.shields.io/badge/Hardware-ESP32--S3%20%2F%20StickS3-blue)
![Protocol](https://img.shields.io/badge/USB-UAC%202.0%20Sync%20%2B%20HID%20Telephony-green)
![AI](https://img.shields.io/badge/Voice%20AI-Gemini%20Live%20%7C%20OpenAI%20Realtime-orange)

[English](README.md) · [简体中文](README.zh-CN.md) · [Windows Setup](docs/SETUP-WINDOWS.md) · [macOS Setup](docs/SETUP-MACOS.md) · [Desktop WeChat / Meeting](docs/DESKTOP-WECHAT.md) · [Protocol & Matrix](docs/PROTOCOL.md)

</div>

---

## Why *Audio Use*?

We already have **Computer Use**, **Browser Use**, and **Phone Use** — all built around pixels, clicks, and UI trees.  
Yet a huge part of real-world tasks happens purely over **live audio**: phone calls, customer support IVR menus, courier/delivery calls, clinic appointments, and voice meetings.

Software-only call agents hit hard OS walls:
- Mobile OSes sandbox call audio (no app can capture/inject cellular or WeChat/FaceTime audio directly);
- Workarounds like Live Captions + Live Speech add 5–10 seconds of turn latency, break on accents, announce transcription, and fail on FaceTime;
- SIP trunking requires separate phone numbers and never touches your personal WeChat, FaceTime, or Teams calls.

**Our approach is deliberately boring and universal:** plug in a standard USB-C wired headset.  
To iOS, Android, macOS, and Windows, `esp32-live-call-agent` is just an ordinary class-compliant headset (`0x0402`) with a physical hook-switch button (`HID Telephony 0x0B`). Behind the USB-C plug, an ESP32-S3 streams 20 ms full-duplex PCM16 frames over Wi-Fi to a lightweight gateway driving Gemini Live or OpenAI Realtime.

> **Honest status:** This is an active, working hardware/software prototype — not hypeware. See the [Verification Matrix](#verification-matrix) below for exactly what is verified on real hardware today and what still needs device-by-device testing.

---

## What Makes It *Audio Use* (Not Just a Mic Bridge)

| Primitive | How It Works |
|---|---|
| **Driverless Cross-Platform Audio** | Custom TinyUSB **UAC 2.0 Synchronous** descriptor (16 kHz / 16-bit mono, Terminal `0x0402` Headset) with **no Explicit Feedback EP**, avoiding the classic Windows (`16.16`) vs. Apple (`10.14`) feedback format split so one firmware targets Windows, macOS, iOS, and Android. |
| **True Barge-In (Interrupt)** | When the human caller speaks over the AI, the gateway sends `{"type":"flush"}` and the ESP32-S3 immediately clears its playback ring buffer instead of talking over them. |
| **Act Through Sound (`press_dtmf`)** | Built-in ITU-T Q.23 dual-tone synthesizer lets the AI call `press_dtmf("0")` to navigate phone trees ("Press 0 for operator") directly through audio — no screen touching required. |
| **Hardware Call Control (`hang_up`)** | Standard USB **HID Telephony (`Usage Page 0x0B`)** exposes Hook Switch (`0x20`) and Phone Mute (`0x2F`) so the AI or operator can end calls cleanly. |
| **Model-Agnostic Gateway** | Single Python FastAPI gateway with pluggable **Gemini Live API** (`gemini-3.8-live`) and **OpenAI Realtime API** (`gpt-realtime-2.1` / `2.1-mini`) adapters, streaming 16 kHz ↔ 24 kHz resampling, live transcripts, and real-time owner "whisper nudges". |
| **Zero-Hardware Desktop Mode Too** | Want to connect desktop WeChat Voice, Tencent Meeting, or Zoom without a board? Use `gateway/desktop_audio_bridge.py` with VB-Cable / VoiceMeeter (Windows) or BlackHole (macOS) on the exact same gateway. |

---

## Architecture

```text
[iOS / Android / macOS / Windows]   (Driverless · Phone, WeChat, FaceTime, Zoom, Teams)
        │  ▲  USB-C: Synchronous UAC 2.0 Headset (0x0402, 16kHz Mono) + HID Telephony (0x0B)
        ▼  │
[ESP32-S3 Firmware (M5Stack StickS3 · Pure ESP-IDF v5.4)]
        │  ▲  Wi-Fi STA <-> WebSocket (20ms PCM16 binary frames + flush / hook JSON)
        ▼  │
[CallStick Python Gateway (Windows / macOS / Linux)]
  ├── Web Console (switch provider, edit task prompt, live captions, whisper nudge, DTMF, browser-mic test)
  ├── GeminiLiveProvider     (16k in / 24k out, sessionResumption, interrupted, tool calls)
  ├── OpenAIRealtimeProvider (24k in / 24k out, semantic_vad, barge-in flush, tool calls)
  └── Optional desktop_audio_bridge.py (zero-hardware virtual sound card for desktop WeChat / meetings)
```

---

## Verification Matrix

We strictly separate **verified hardware facts** from **planned / in-progress tests**:

| Target / Component | Status | Evidence / Notes |
|---|---|---|
| **ESP-IDF v5.4 CI Builds** (`bridge`, `loopback`, `tone440`) | ✅ Verified | 4/4 GitHub Actions jobs passing; merged `.bin` artifacts published on every push |
| **Gateway DSP (16k↔24k Resampler & DTMF)** | ✅ Verified | Unit tests passing in CI (`gateway/tests/test_audio_dsp.py`) |
| **Windows 11 + M5Stack StickS3 USB Enumeration** | ✅ Verified | Driverless `耳机 (CallStick Audio)` playback + capture endpoints & `HID-compliant headset`, `ConfigManagerErrorCode = 0` |
| **Windows 11 + StickS3 Audio Capture (`tone440`)** | ✅ Verified | 2 s WinMM capture: `64000 / 64000 bytes` (0 drops), `peak = 7961` (target `8000`), `active_ratio = 38.8%` (target `40%`) |
| **macOS** (enumeration + FaceTime / WeChat loopback) | ⏳ Pending device test | Same Synchronous UAC 2.0 firmware; test steps in [docs/SETUP-MACOS.md](docs/SETUP-MACOS.md) |
| **iOS USB-C** (Voice Memos / Cellular / WeChat / FaceTime) | ⏳ Pending device test | Must verify per-app bidirectional routing & lock-screen stability |
| **Android USB-C** (Recorder / Cellular / WeChat) | ⏳ Pending device test | Same `tone440` / `loopback` test matrix in [docs/PROTOCOL.md](docs/PROTOCOL.md) |
| **End-to-End Live Call** (`bridge` + Gemini/OpenAI Live) | ⏳ Pending device test | Browser-mic test mode ready today; full StickS3 live call test next |

---

## Quick Start (10 Minutes)

### 1. Test Both Live APIs First (Zero Hardware Needed)

```bash
git clone https://github.com/chenshaorong0118/esp32-live-call-agent.git
cd esp32-live-call-agent/gateway
python -m venv .venv
# Windows: .\.venv\Scripts\Activate.ps1   |   macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # Fill in GEMINI_API_KEY and/or OPENAI_API_KEY
python server.py
```

Open `http://127.0.0.1:8765`, pick **Gemini Live** or **OpenAI Realtime**, click **Start**, and click **Browser Mic Test** to verify voice, barge-in, whisper nudges, and DTMF before touching hardware.

### 2. Flash Prebuilt Firmware to M5Stack StickS3 (No ESP-IDF Needed)

Download `callstick-sticks3-tone440-merged.bin` or `callstick-sticks3-loopback-merged.bin` from [GitHub Actions](https://github.com/chenshaorong0118/esp32-live-call-agent/actions), put StickS3 in download mode (hold side PWR/Reset button ~2 s until green LED blinks), and flash at `0x0`:

```bash
esptool.py --chip esp32s3 --port <YOUR_PORT> write_flash 0x0 callstick-sticks3-tone440-merged.bin
```

Detailed guides:
- **Windows:** [docs/SETUP-WINDOWS.md](docs/SETUP-WINDOWS.md)
- **macOS:** [docs/SETUP-MACOS.md](docs/SETUP-MACOS.md)
- **Desktop WeChat / Tencent Meeting / Zoom:** [docs/DESKTOP-WECHAT.md](docs/DESKTOP-WECHAT.md)
- **Wire Protocol & 4-Platform Test Matrix:** [docs/PROTOCOL.md](docs/PROTOCOL.md)

---

## Roadmap

- [x] 4-platform Synchronous UAC 2.0 (`0x0402`) + HID Telephony (`0x0B`) firmware on StickS3
- [x] Unified Python gateway supporting Gemini Live API & OpenAI Realtime API + DTMF + Web Console
- [x] Windows 11 driverless enumeration & lossless 16 kHz capture verification
- [x] Desktop virtual-audio bridge (`desktop_audio_bridge.py`) for zero-hardware PC WeChat / meetings
- [ ] Real-device routing verification across iOS (Phone / WeChat / FaceTime), Android, and macOS
- [ ] Captive-portal Wi-Fi provisioning (store home router + phone hotspot credentials in NVS without reflashing)
- [ ] Optional IMA-ADPCM / Opus compression for weak mobile hotspots
- [ ] StickS3 on-screen status UI + physical mute / takeover button

---

## Responsible Use Notice

Always comply with local call-recording and AI-disclosure laws. Test only on calls where all participants are informed and consenting.
