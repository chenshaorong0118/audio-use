<div align="center">

# audio-use

**v0.5.0** · Source baseline: `18d9f2a` on `main` (2026-12-03), plus the uncommitted release preparation.

**Cross-platform real-time audio runtime for AI agents — native desktop process capture, virtual microphone injection, live voice engines, and a unified CLI/MCP control plane.**

[![CI](https://github.com/audio-use/audio-use/actions/workflows/build.yml/badge.svg)](https://github.com/audio-use/audio-use/actions/workflows/build.yml)
![Agent](https://img.shields.io/badge/Agent-CLI%20%7C%20MCP%20%7C%20Skill-purple)
![Voice Engines](https://img.shields.io/badge/Voice-Gemini%20Live%20%7C%20OpenAI%20Realtime-orange)

[English](README.md) · [简体中文](README.zh-CN.md) · [Quick Start](docs/QUICKSTART-DESKTOP-AGENT.md) · [MCP Setup](docs/MCP-SETUP.md) · [Project Status](docs/PROJECT-STATUS.md)

</div>

---

## What is Audio Use?

**Give your agent a live audio channel.** Audio Use is an Audio Runtime and Agent Control Plane for applications that need to listen, speak and keep a conversation going.

It brings the execution-layer approach of **Browser Use / Computer Use** to audio: capture a selected application's sound, send generated speech into its microphone, and control the session through a common interface. Start on macOS or Windows with native desktop audio. Add a USB audio endpoint when a mobile platform needs a compatibility bridge.

| Layer | What it gives your agent |
|---|---|
| **Audio Runtime** | Real-time capture, playback, routing, processing and session lifecycle |
| **Agent Control Plane** | One workflow across CLI, MCP, HTTP/SSE and Skill |
| **Native Desktop Endpoints** | Selected-process audio capture on macOS and Windows |
| **Virtual Audio** | AI speech delivered to an application's microphone input |
| **Voice Engines** | Gemini Live, OpenAI Realtime, and native desktop Voice bridging |
| **Mobile Compatibility** | Optional USB headset bridge; tested on the iPhone path below |

## Why Audio Use?

A screen gives an agent somewhere to act. A live audio channel lets it join the conversation: a desktop voice call, an online meeting, or an IVR menu that expects a spoken reply or keypad tone.

Audio Use keeps that channel running in a local gateway. Your agent can read transcripts, redirect the conversation with **Whisper Nudge**, send in-band DTMF, or stop its participation. Switching or disconnecting a CLI/MCP client leaves the gateway's session running.

Use it on its own for audio tasks, or pair it with Computer Use, Browser Use or Phone Use when a task also needs screen interaction.

---

## Architecture

```text
                      External Agent
                            │
                     CLI / MCP / Skill
                            │
        Local Agent Control Plane · 127.0.0.1:8767
                            │
    ┌──────────────────────────────────────────────┐
    │              Audio Use Gateway               │
    │                                              │
    │ SessionRegistry · UtteranceAssembler         │
    │ CommandQueue · ProviderRegistry              │
    │ Audio DSP · Pacer · Echo Guard               │
    └──┬───────────────────────────────────────────┘
       └─ Endpoint Manager
          ├─ macOS Process Capture (catap)
          ├─ macOS Virtual Mic / Sink + Voice Mic / Sink (two independent pairs)
          ├─ Windows WASAPI Application Loopback
          ├─ Windows Virtual Microphone (VB-CABLE)
          ├─ USB Audio Class Endpoint
          │  └─ ESP32-S3 / StickS3 (optional)
          │     LAN: TCP/WS 8765 + UDP 8766
          └─ Linux / Android native endpoints (planned)
```

The gateway owns audio streams, model connections and session state. CLI/MCP clients use the authenticated **HTTP/SSE control plane on 127.0.0.1:8767**. Native desktop endpoints connect locally; the optional hardware path uses the existing LAN transport. The **8765** listener also serves the web console and remote-device WebSocket interface.

[Product architecture v0.5](docs/ARCHITECTURE-v0.5.md) · [Agent API](docs/AGENT-API.md) · [Wire protocol](docs/PROTOCOL.md)

## Desktop Quick Start

### 1. Install

**macOS**

```bash
curl -fsSL https://raw.githubusercontent.com/audio-use/audio-use/main/install.sh | bash
```

**Windows 11 · PowerShell**

```powershell
irm https://raw.githubusercontent.com/audio-use/audio-use/main/install.ps1 | iex
```

Already cloned the repo? Run `bash install.sh` or `.\install.ps1` from its root. The installer creates a Python 3.12 environment and registers detected project clients. On macOS it can build/install AudioUse Virtual Audio with Xcode command line tools; installation uses sudo and restarts CoreAudio, so end calls first. Windows requires a separate [VB-CABLE installation](https://vb-audio.com/Cable/).

Activate the root environment (`source .venv/bin/activate` on macOS; `.\.venv\Scripts\Activate.ps1` in PowerShell) and start:

```sh
audio-use gateway
```

Open **<http://127.0.0.1:8765>** to configure and test an OpenAI or Gemini key. A compatible custom server URL is optional.

### 2. Choose the audio route

| Platform | Capture the caller | Send AI speech to | Select as the app microphone |
|---|---|---|---|
| **macOS 14.2+** | `catap` Process Tap | AudioUse Virtual Sink | AudioUse Virtual Mic |
| **Windows 11 build 20348+** | WASAPI Application Loopback | CABLE Input | CABLE Output |

Keep the app's speaker on its normal output. Apps with a microphone picker need no system default changes. For macOS Voice apps without a picker, the console can explicitly borrow the system input as **AudioUse Voice Mic**, then restore it manually or automatically on gateway shutdown. This control requires a same-origin loopback client. On macOS, grant the terminal/host the requested audio-capture permissions. On Windows, process capture fails explicitly rather than silently recording the whole system.

### 3. Connect an endpoint

In a second activated terminal:

```sh
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
```

Use the discovered PID in the command for your platform:

```sh
# macOS
audio-use desktop-start --pid PID --playback-device "AudioUse Virtual Sink" --json
# Windows
audio-use desktop-start --pid PID --playback-device "CABLE Input" --json
```

Save the returned `endpoint_id`. The [desktop walkthrough](docs/QUICKSTART-DESKTOP-AGENT.md) takes you through starting a conversation, reading transcripts and releasing the endpoint. WeChat dial/accept/hang-up stays manual; stopping AI participation does not hang up the call.

[macOS setup](docs/SETUP-MACOS.md) · [Windows setup](docs/SETUP-WINDOWS.md) · [Desktop routing](docs/DESKTOP-WECHAT.md)

## Agent Integration

Use the CLI directly, or let Claude Code, Codex, Antigravity or Grok Build call Audio Use through MCP. [SKILL.md](SKILL.md) supplies the workflow from preflight to cleanup.

```sh
# Preview project registration, then apply it
audio-use install-agent --client codex --scope project --dry-run
audio-use install-agent --client codex --scope project

# Or print a configuration snippet for manual setup
audio-use mcp-config --client codex
```

MCP clients normally launch `audio-use-mcp --transport stdio` themselves. The server exposes **13 tools**; `audio-use mcp` remains compatible. Specify `--scope project` as above for project configuration; the standalone install command defaults to user scope. See [MCP setup](docs/MCP-SETUP.md) for all clients and transports.

Once a test call is connected, a CLI session looks like this. Replace the endpoint/session placeholders with returned IDs:

```sh
audio-use start --endpoint ENDPOINT_ID --provider openai --no-wait-for-answer --json
audio-use watch SESSION_ID --format ndjson
audio-use nudge --session SESSION_ID --timing now --text "Ask for the order number." --json
audio-use stop --session SESSION_ID --json
audio-use desktop-stop --endpoint ENDPOINT_ID --json
```

Run `watch` in its own terminal. A Nudge can interrupt the current response and redirect the next one; use transcripts and audible results to check what happened. API command receipts describe gateway actions, not remote confirmation.

## Voice Engine Providers

**Gemini Live**, **OpenAI Realtime**, and **`desktop_voice`** are runnable adapters. Discover configured engines and options with:

```sh
audio-use providers --json
```

Configure keys and test a connection in the local console, then select an engine for your session. TTS Pipeline, Web ChatGPT and Web Gemini remain **planned registry entries**, not runnable features. The console's browser microphone test is available separately.

`desktop_voice` routes audio through a local app's native Voice mode without a model API key; start Voice manually in that app. It has no text Nudge or system-prompt support. **Whisper Nudge remains available with the realtime API providers.**

[Provider contract and extension guide](docs/PROVIDER-INTERFACE.md)

## v0.5.0 macOS milestones

The [recorded macOS verification](docs/DESKTOP-VOICE-BRIDGE.md#当前验证边界) covers the installed **four-device HAL driver**: **AudioUse Virtual Mic/Sink** for the call app and **AudioUse Voice Mic/Sink** for the Voice app, with independent audio rings. It also records **CATapMuted** capture retaining PCM while suppressing the captured Voice app's speaker output, and restoring that output after capture stops. Enable it with `desktop_voice`'s `mute_capture: true`; the call-side start API does not expose mute.

The same record reports real-device, multi-turn full-duplex **WeChat ↔ Codex native Voice** and **Apple Phone (`avconferenced`) ↔ Codex native Voice** calls. Those results apply to the tested macOS setup; they do not verify every Voice app or platform.

Main also includes the **Visual Console v2 `desktop_voice` panel**, CoreAudio `active_virtual_mic` detection with **[Virtual Mic] / [Voice Mic]** activity hints, **`--preset phone` prioritizing `avconferenced`** when multiple Phone processes match, **Doubao / 豆包 aliases**, and the optional system-input borrow/restore control described above. Doubao alias support is implementation evidence, not a recorded Doubao live-call result. See [project status](docs/PROJECT-STATUS.md) for source/test evidence and remaining work.

## Platform Support Matrix

| Platform | Audio path | Verification |
|---|---|---|
| **macOS 14.2+** | Process Tap + two AudioUse Mic/Sink pairs; `desktop_voice` | ✅ Recorded WeChat / Apple Phone ↔ Codex native Voice verification on the tested setup |
| **Windows 11 build 20348+** | WASAPI process capture + VB-CABLE | 🧪 Implemented and CI/unit-test verified; live call pending |
| **Linux** | Gateway + CLI/MCP + USB endpoint transport | Implemented; physical USB call check pending; native capture planned |
| **iOS USB-C** | Optional StickS3 USB headset bridge | ✅ Tested iPhone cellular / WeChat path verified |
| **Android USB-C** | Generic UAC headset endpoint | Implemented endpoint; device/ROM routing verification pending |

Real-device results apply to the tested setup. Implementation and CI results do not establish physical call compatibility. [Project status](docs/PROJECT-STATUS.md) records the evidence and remaining checks.

## Mobile Compatibility

**StickS3 is an optional USB audio endpoint.** It gives iOS a practical headset bridge where ordinary third-party apps cannot freely access another app's live call audio. The gateway still runs on a host; desktop-native sessions do not require the board.

### Real iPhone WeChat call · 91 seconds

<div align="center">

<a href="https://github.com/audio-use/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4">
  <img src="docs/assets/demo-iphone-wechat-cover.jpg" width="320" alt="Real iPhone WeChat voice call via M5Stack StickS3 USB-C + Audio Use Gateway">
</a>

<br>

**▶ [Watch Full Demo (720p · 91s · with audio)](https://github.com/audio-use/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4)** · [Compact Version (8.3 MB)](https://github.com/audio-use/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo-web.mp4)

<sub>Unedited real-world WeChat voice call on a stock USB-C iPhone + M5Stack StickS3 (<code>bridge48k</code>) + Audio Use Gateway + live transcript console. Real-time full-duplex speech &amp; instant barge-in; avatars/names masked.</sub>

</div>

### Retained hardware results

| Tested path | Recorded result |
|---|---|
| **USB-C iPhone + bridge48k** | Cellular and WeChat calls with Gemini Live / OpenAI Realtime; one **165 s** full-duplex run: **0 disconnects, 0 tx_fail, 0 clipping** |
| **macOS + StickS3** | Driverless enumeration; **2 s tone440: 64000/64000 B, 440 Hz, peak 8000**; 400 ms full-duplex loopback: **peak 9999/10000, 660 Hz, 0 dropouts** |
| **Windows 11 + StickS3** | Playback/capture and HID enumeration: **ErrorCode 0**; **2 s tone440: 64000/64000 B** |

The 165 s result is one run, not a measurement of every combination or proof of zero UDP loss. USB tone results do not verify native Windows calls. Android/Lightning routing and iOS cellular/mainland WeChat HID hang-up still need device verification; Consumer Play/Pause (`0xCD`) and Telephony Drop (`0x26`) being implemented does not establish their effect.

**[USB / Mobile Endpoint guide →](https://github.com/audio-use/audio-use-esp32)** covers [CI firmware downloads](https://github.com/audio-use/audio-use/actions), all five variants (`bridge48k`, `bridge`, `tone440`, `loopback`, `loopback48k`), initial/app-only flashing and SoftAP provisioning. Hardware framing and DSP details remain in the [protocol](docs/PROTOCOL.md) and [tuning guide](docs/TUNING.md).

## Security & Privacy

- **Local control.** Agent HTTP/SSE uses a loopback listener, an independent Bearer token and strict Host/Origin checks. Keep Agent/MCP listeners local and credentials out of commands.
- **Selected-process capture.** Windows does not silently fall back to system-wide audio. Whole-system loopback requires explicit opt-in; leave it off for normal use.
- **Recording off by default.** `AUDIO_DEBUG_WAV=0`. JSONL telemetry is separate; `AUDIO_USE_DISABLE_LOGS=1` disables both JSONL and WAV file creation.
- **Trusted LAN for hardware.** `GATEWAY_TOKEN` protects only `/ws/device`, not UDP or the console. Use calls with participants informed and consenting.

## Development / Contributing

Use [project status](docs/PROJECT-STATUS.md) for v0.5.0 setup details, verification commands and open work. The package version is **0.5.0**, aligned with the v0.5 product architecture. Validate new endpoint/app combinations before expanding support claims.

<details>
<summary><strong>Documentation map</strong></summary>

| Guide | Contents |
|---|---|
| [Architecture v0.5](docs/ARCHITECTURE-v0.5.md) · [Engineering baseline v0.3](docs/ARCHITECTURE-v0.3.md) | Product direction and retained runtime invariants |
| [Project status](docs/PROJECT-STATUS.md) | Platform evidence, environment configuration and engineering handoff |
| [Desktop Quick Start](docs/QUICKSTART-DESKTOP-AGENT.md) | End-to-end desktop workflow |
| [macOS](docs/SETUP-MACOS.md) · [Windows](docs/SETUP-WINDOWS.md) · [Desktop routing](docs/DESKTOP-WECHAT.md) | Installation, permissions and audio routing |
| [Agent API](docs/AGENT-API.md) · [MCP setup](docs/MCP-SETUP.md) · [Skill](SKILL.md) | Control interfaces and agent workflow |
| [Voice provider contract](docs/PROVIDER-INTERFACE.md) | Current adapters and planned extension contracts |
| [USB / Mobile Endpoints](https://github.com/audio-use/audio-use-esp32) | Firmware, provisioning and hardware checks |
| [Protocol](docs/PROTOCOL.md) · [Audio tuning](docs/TUNING.md) | Transport framing, DSP and diagnostics |

</details>


## Community

This project is shared with the [LINUX  DO](https://linux.do/) community. Ideas, discussion, and feedback are welcome.
