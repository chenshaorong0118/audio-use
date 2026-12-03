<div align="center">

# audio-use

**Cross-platform *Audio Use* infrastructure for AI Agents — native desktop process capture + $5–$25 ESP32-S3 hardware audio.**

Give Claude Code, Codex, Cursor, or any Computer/Phone Use agent a clean, full-duplex **Audio Runtime + Local Control Plane** (`audio-use` CLI, thin MCP server, `doctor --json`, and `SKILL.md`). Attach **native per-process desktop capture** (macOS `catap` / Windows 11 official Application Loopback) for zero-hardware WeChat/meeting calls, or plug in an **ESP32-S3 (M5Stack StickS3)** USB-C headset (`UAC 2.0 + HID`) for real **iOS / Android** phone calls — no phone app, no jailbreak, no Accessibility hacks.

[![Build StickS3 Firmware & Test Gateway](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml)
![Agent](https://img.shields.io/badge/Agent-CLI%20%7C%20MCP%20%7C%20SKILL.md-purple)
![Hardware](https://img.shields.io/badge/Hardware-ESP32--S3%20%2F%20StickS3-blue)
![Verified](https://img.shields.io/badge/Verified-iOS%20%7C%20macOS%20%7C%20Windows-brightgreen)
![AI](https://img.shields.io/badge/Voice%20AI-Gemini%20Live%20%7C%20OpenAI%20Realtime%20GA-orange)

[English](README.md) · [简体中文](README.zh-CN.md) · [Desktop Agent Guide](docs/QUICKSTART-DESKTOP-AGENT.md) · [Agent API](docs/AGENT-API.md) · [SKILL.md](SKILL.md) · [Windows Setup](docs/SETUP-WINDOWS.md) · [macOS Setup](docs/SETUP-MACOS.md) · [Protocol](docs/PROTOCOL.md) · [Tuning](docs/TUNING.md)

</div>

---

## Quick install

- **macOS / Linux** `curl -fsSL https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.sh | bash`
- **Windows 11 PowerShell** `irm https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.ps1 | iex`

From an existing checkout, run `bash install.sh` or `.\install.ps1`. The installer creates a Python 3.12 environment and registers detected project clients. Open that checkout in your agent, or run `audio-use install-agent --client auto --scope user --dry-run` from the activated `.venv` to preview user-level registration. Remove `--dry-run` to apply it.

1. Run `audio-use gateway` from the activated `.venv`, or use the full executable path printed by the installer.
2. Open <http://127.0.0.1:8765> to configure and test an OpenAI or Gemini key and optional custom server URL, then use Audio Use from your agent.

See [MCP setup](docs/MCP-SETUP.md) for scope, transport, and client options.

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

**v0.4.0:** [Visual Console v2](http://127.0.0.1:8765/) adds desktop audio controls, live transcripts, and telemetry. The **Unified Voice Engine Registry** serves Gemini / OpenAI and reserves TTS & Web Voice Bridge plugin slots (not runnable yet). Standalone **`audio-use-mcp`** exposes **13 tools**; `audio-use mcp-config --client ...` generates Codex, Claude, Cursor, and Antigravity configuration. `audio_dial_prepare` prepares safe dialing while WeChat dial/accept/hang-up remains human-in-the-loop. See [project status](docs/PROJECT-STATUS.md) for the multi-platform handoff and pending checks.

Single-process **Audio Runtime + Isolated Local Control Plane** (`docs/ARCHITECTURE-v0.3.md`): live PCM stays inside `gateway/`, while stateless CLI/MCP clients talk to `127.0.0.1:8767` (disconnecting an Agent never drops an active call):

```text
[AI Agents: Claude Code · Codex · Cursor · Computer Use]
        │  SKILL.md · `audio-use` CLI (--json) · Thin MCP Server (stdio / HTTP)
        ▼  127.0.0.1:8767 (/v1/* HTTP + SSE, independent AGENT_API_TOKEN)
┌─────────────────────────────────────────────────────────────────────────┐
│  Audio Use Gateway (gateway/, single process / single asyncio loop)     │
│  ├── Control Plane : SessionRegistry · CommandQueue · UtteranceAssembler│
│  ├── Live Models   : Gemini Live (gemini-3.8-live) | OpenAI Realtime GA │
│  ├── Audio Core    : 16↔24 kHz resampler · stream_epoch nudge · DTMF    │
│  └── LAN & Web UI  : 0.0.0.0:8765 (/ws/device, /ws/ui) + UDP 8766       │
└───────────────▲───────────────────────────────────────▲─────────────────┘
                │                                       │
  [Native Desktop Capture (Zero Hardware)]   [Hardware Adapter: StickS3 USB-C]
  · macOS 14.2+ per-process (`catap`)        · Driverless UAC 2.0 + HID (0x0402)
  · Win11 20348+ Application Loopback        · iOS / Android / PC real calls
  · Legacy `desktop_audio_bridge.py`         · UDP 8766 (650ms pacer cushion)
```

For API details, transport framing, and audio tuning, see [docs/AGENT-API.md](docs/AGENT-API.md), [docs/ARCHITECTURE-v0.3.md](docs/ARCHITECTURE-v0.3.md), [docs/TUNING.md](docs/TUNING.md), and [docs/PROTOCOL.md](docs/PROTOCOL.md).

---

## Verification Matrix

Verification results so far (separated from CI-only / pending real-device checks):

| Platform / Target | Status | Verified Result / Notes |
|---|---|---|
| **iOS USB-C iPhone + StickS3 (`bridge48k`)** | ✅ Real-Device Verified | End-to-end **Cellular & WeChat Voice** calls with **Gemini Live** and **OpenAI Realtime GA** over UDP 8766. Measured continuous full-duplex call: **165 s, 0 disconnects, 0 `tx_fail`, 0 clipping**. |
| **macOS CoreAudio + StickS3** | ✅ Real-Device Verified | Driverless enumeration; 2 s `tone440` capture **64000/64000 B (440 Hz, peak 8000)**; full-duplex 400 ms loopback **0 dropouts**. |
| **Windows 11 + StickS3** | ✅ Real-Device Verified | Driverless `AudioUse` playback + capture + `HID-compliant headset` (`ErrorCode = 0`); 2 s `tone440` capture **64000/64000 B**. |
| **Agent Control Plane (v0.4.0)** | ✅ Unit-Test Verified | Loopback `127.0.0.1:8767` HTTP + SSE, `stream_epoch` Whisper Nudge, CLI/doctor, 13-tool MCP server, client configuration generation, and safe dialing. Current verification and environment limits: [project status](docs/PROJECT-STATUS.md). |
| **macOS Native Desktop + AudioUse Virtual Audio** | ✅ Real-Device Verified | Zero-hardware, zero-echo WeChat 4.2 / Phone calls: macOS 14.2+ per-process capture (`catap`) + **AudioUse Virtual Sink → Virtual Mic**. No Multi-Output or default speaker/mic changes; other app/version combinations need validation. |
| **Windows 11 Native Desktop Per-Process Capture (M3)** | 🧪 CI Verified (Live Call Pending) | Build 20348+, official Application Loopback COM / WASAPI + VB-CABLE; never silently falls back to system loopback. Mocked CI suites pass; live WeChat/meeting call tests pending. |
| **HID Auto Hang-up** | ⚠️ Partial | Consumer Play/Pause (`0xCD`) + Telephony Drop (`0x26`) implemented; mainland WeChat lacks CallKit, iOS cellular HID hang-up still under verification. |
| **Android USB-C / Lightning iPhone** | ⏳ Pending | Android USB routing pending device test; Lightning iPhones require an OTG/Camera Adapter. |

---

## Quick Start

### 1. Desktop AI Agent Quick Start (Zero Hardware — Manual Dialing + Audio Use)

```bash
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use
python3 -m venv .venv
source .venv/bin/activate   # Windows PowerShell: .\.venv\Scripts\Activate.ps1

# macOS 14.2+ (Python 3.11+):
pip install -e ".[macos]"
# Windows 11 (build >= 20348):
# pip install -e ".[windows]"

cp gateway/.env.example gateway/.env   # Set OPENAI_API_KEY and/or GEMINI_API_KEY
python gateway/server.py
```

Modular extras remain supported: macOS `pip install -e ".[gateway,mcp,desktop,macos-capture]"`; Windows `pip install -e ".[gateway,mcp,desktop,windows-capture]"`; Linux gateway/StickS3 `pip install -e ".[gateway,mcp]"`. In PowerShell, copy configuration with `Copy-Item gateway/.env.example gateway/.env`.

For the verified macOS zero-hardware, zero-echo route, build and install [AudioUse Virtual Audio](drivers/macos-virtual-mic/) from the repository root (Xcode command line tools required):

```bash
cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh
```

This builds the universal arm64+x86_64 CoreAudio HAL plugin **AudioUseVirtualAudio.driver**, bridging two independent USB-transport devices via a lock-free ring buffer: **AudioUse Virtual Mic** (input-only, 1ch / 48 kHz) and **AudioUse Virtual Sink** (output-only, 2ch / 48 kHz). End active calls first; installation restarts CoreAudio with SIP-compatible `sudo killall coreaudiod`. Reopen the call app afterward.

Select **AudioUse Virtual Mic** inside WeChat 4.x / Phone / meeting apps and send AI playback to **AudioUse Virtual Sink**. WeChat 4.x and macOS Continuity Phone filter virtual/duplex devices such as BlackHole 2ch (Transport: Virtual) and Aggregate Devices (Transport: Unknown) from their mic picker, silently falling back to the built-in mic and causing echo. The AudioUse mic passes these filters. Per-process capture keeps caller audio separate; only AI voice enters the sink, eliminating the acoustic echo path while leaving the Mac's default speaker/mic untouched. The driver does not perform acoustic echo cancellation. **BlackHole 2ch** remains a legacy alternative for apps accepting virtual devices. Windows keeps **VB-CABLE + WASAPI**: playback to **CABLE Input**, app mic **CABLE Output**.

In a second terminal at the repository root, run preflight diagnostics and control audio via CLI or MCP:

```bash
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
audio-use desktop-start --pid <PID> --playback-device "AudioUse Virtual Sink" --json  # macOS
audio-use mcp-config --client codex   # Also: claude, cursor, antigravity
audio-use-mcp --transport stdio       # MCP clients launch this standalone server
```

Doctor detects the pair in `desktop.virtual_devices` as `driver: "audiouse"` with `input` / `output` directions and supplies the matching `routing_hint`; without a route it may still suggest BlackHole. MCP uses `audio_desktop_start` with `playback_device="AudioUse Virtual Sink"`; see [MCP-SETUP.md](docs/MCP-SETUP.md) for all 13 tools and client setup. The existing `audio-use mcp` command remains supported.

**Desktop workflow boundary:** `audio_dial_prepare` (CLI: `audio-use dial`) previews by default; WeChat returns manual steps even with `launch=True`. Audio Use handles real-time capture, AI voice injection, live transcripts, and mid-call **Whisper Nudge** through CLI/MCP. For apps with anti-automation risk controls, especially WeChat, manually click dial/accept/hang up in the app UI; do not automate WeChat UI clicks. Desktop endpoints have no hardware call hook, and stopping the AI session does not hang up the app call.

See [docs/QUICKSTART-DESKTOP-AGENT.md](docs/QUICKSTART-DESKTOP-AGENT.md) and [SKILL.md](SKILL.md) for the complete desktop WeChat / meeting test walkthrough. You can also open `http://127.0.0.1:8765` for the human Web Console & Browser Mic Test.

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
| [docs/PROJECT-STATUS.md](docs/PROJECT-STATUS.md) | v0.4.0 progress, platform verification, installation/configuration, and engineering handoff |
| [docs/MCP-SETUP.md](docs/MCP-SETUP.md) | 13 MCP tools, Codex / Claude / Cursor / Antigravity configuration, and safe dialing |
| [docs/PROVIDER-INTERFACE.md](docs/PROVIDER-INTERFACE.md) | Unified engine registry, LiveProvider contract, and TTS / Web Voice Bridge extensions |
| [docs/QUICKSTART-DESKTOP-AGENT.md](docs/QUICKSTART-DESKTOP-AGENT.md) | macOS / Windows 11 desktop calls: manual dialing + CLI/MCP audio control |
| [docs/AGENT-API.md](docs/AGENT-API.md) | Local `127.0.0.1:8767` `/v1/*` HTTP + SSE contract, `audio-use` CLI & MCP setup |
| [SKILL.md](SKILL.md) | Agent SOP source of truth for Claude Code, Codex, and Cursor |
| [docs/ARCHITECTURE-v0.3.md](docs/ARCHITECTURE-v0.3.md) | Architecture baseline, invariants, and milestones |
| [docs/SETUP-WINDOWS.md](docs/SETUP-WINDOWS.md) | Windows gateway setup, firewall rules, StickS3 flashing |
| [docs/SETUP-MACOS.md](docs/SETUP-MACOS.md) | macOS Virtual Mic/Sink setup, gateway, CoreAudio debugging, StickS3 flashing |
| [docs/DESKTOP-WECHAT.md](docs/DESKTOP-WECHAT.md) | Native desktop capture + Virtual Mic/Sink, physical StickS3, and legacy bridges |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | UDP 8766 / WebSocket 8765 wire framing & device test matrix |
| [docs/TUNING.md](docs/TUNING.md) | 48kHz DSP, pacer cushion, Answer Gate, Echo Guard & WAV debug options |

---

## Privacy & Responsible Use

- Local Agent API binds strictly to `127.0.0.1:8767` with an independent random Bearer token stored outside the repo, plus strict `Host`/`Origin` checks.
- Windows 11 per-process capture returns `process_capture_unavailable` on failure and **never silently falls back to system-wide loopback** (explicit `--allow-system-loopback` opt-in required).
- Local WAV recording (`AUDIO_DEBUG_WAV`) is **OFF by default** (`0`); enable `AUDIO_DEBUG_WAV=1` only when explicitly diagnosing call audio (saved to gitignored `gateway/logs/`).
- `GATEWAY_TOKEN` protects `/ws/device` WebSocket only (not UDP or `/ws/ui`); run on a trusted local network.
- Always comply with local call-recording and AI-disclosure laws, and test only on calls where all participants are informed and consenting.
