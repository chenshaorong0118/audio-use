# Audio Use

**Cross-platform real-time audio runtime for AI agents — native desktop process capture, virtual microphone injection, live voice engines, and a unified CLI/MCP control plane.**

Audio Use is a cross-platform **Audio Runtime and Agent Control Plane**: the audio execution layer that complements Computer Use and Browser Use.

Start with native macOS or Windows desktop endpoints; use the CLI, MCP or Skill to capture selected application audio, inject AI speech, manage sessions and read live events. An optional USB Audio Class endpoint provides a compatibility route for platforms such as iOS.

[![CI](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml/badge.svg)](https://github.com/chenshaorong0118/audio-use/actions/workflows/build.yml)
![Agent](https://img.shields.io/badge/Agent-CLI%20%7C%20MCP%20%7C%20Skill-purple)

[English](README.md) · [简体中文](README.zh-CN.md) · [Desktop Quick Start](docs/QUICKSTART-DESKTOP-AGENT.md) · [Architecture v0.5](docs/ARCHITECTURE-v0.5.md) · [MCP setup](docs/MCP-SETUP.md)

## 1. What is Audio Use?

A long-lived local gateway owns real-time audio, routing, DSP, provider connections and session state. Stateless CLI/MCP clients control it through an authenticated loopback HTTP/SSE API; an agent client disconnect does not stop an active audio session.

Capability priorities:

1. **Audio Runtime** — capture, processing, playback, interruption and session lifecycle.
2. **Agent Control Plane** — CLI / MCP / HTTP / SSE / Skill.
3. **Desktop Native Endpoints** — macOS process taps and Windows application loopback.
4. **Virtual Audio** — virtual microphone/sink routing and application injection.
5. **Voice Engine Providers** — Gemini Live and OpenAI Realtime.
6. **Mobile Compatibility** — Android USB routing (pending verification), USB Audio and optional StickS3.

## 2. Why Audio Use?

Agents that can see and click also need an audio layer for live conversations, meetings and IVR menus. Audio Use separates the audio runtime from the agent, application, model and endpoint so the same control workflow can serve different audio paths.

Desktop-native process capture avoids rerouting all system playback. On iOS, an optional USB headset bridge supplies the currently tested compatibility path where ordinary third-party apps lack unrestricted access to another app's call audio.

Audio Use is independent of screen automation. Combine it with Computer Use, Browser Use or Phone Use when a task needs both audio and UI actions.

## 3. Architecture

```text
External Agent
    ↓
CLI / MCP / Skill
    ↓
Local Agent Control Plane (127.0.0.1:8767, HTTP / SSE)
    ↓
Audio Use Gateway
├── SessionRegistry
├── UtteranceAssembler
├── CommandQueue
├── ProviderRegistry → Gemini Live / OpenAI Realtime
├── Audio DSP / Pacer / Echo Guard
└── Endpoint Manager (endpoint lifecycle and routing)
    ├── macOS Process Capture (catap Process Tap)
    ├── macOS Virtual Mic / Sink
    ├── Windows WASAPI Application Loopback
    ├── Windows Virtual Microphone (VB-CABLE)
    ├── USB Audio Class Endpoint (optional ESP32-S3 / StickS3)
    │   └── LAN Hardware Transport: TCP/WS 8765 + UDP 8766
    └── Future Linux / Android Native Endpoints (planned)
```

“Endpoint Manager” describes the gateway's endpoint lifecycle/routing responsibility, not a new standalone service. Linux/Android native endpoints are future work; Android USB headset routing is separately pending device verification. Native desktop endpoints feed the gateway directly and do not require LAN hardware transport.

The authenticated control plane stays at **127.0.0.1:8767**. The existing **8765** listener also serves the human console and legacy WebSocket bridge. See [v0.5 product architecture](docs/ARCHITECTURE-v0.5.md), [Agent API](docs/AGENT-API.md) and [protocol](docs/PROTOCOL.md); [v0.3](docs/ARCHITECTURE-v0.3.md) remains the historical engineering baseline.

## 4. Desktop Quick Start (macOS / Windows)

### Install and configure

From an existing checkout, run **macOS** `bash install.sh` or **Windows PowerShell** `.\install.ps1`. Alternatively:

```bash
# macOS
curl -fsSL https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.sh | bash
```

```powershell
# Windows 11
irm https://raw.githubusercontent.com/chenshaorong0118/audio-use/main/install.ps1 | iex
```

The installers create a Python 3.12 environment and register detected project clients. Open that checkout in your agent. macOS driver installation requires Xcode command line tools and administrator approval, and restarts CoreAudio: end calls first and reopen the call app. Windows VB-CABLE is installed separately. The installer does not establish that audio routing or a live call works.

Activate the repository's environment (`source .venv/bin/activate` on macOS; `.\.venv\Scripts\Activate.ps1` in PowerShell), then:

```sh
audio-use gateway
```

Open <http://127.0.0.1:8765> to configure and test an OpenAI or Gemini key and optional custom server URL. Existing environment variables take precedence over the local settings file. Manual installation and existing modular extras remain documented in the [macOS](docs/SETUP-MACOS.md) and [Windows](docs/SETUP-WINDOWS.md) guides. For a gateway-only Linux install, see [project status](docs/PROJECT-STATUS.md); Linux has no native process capture backend.

### macOS 14.2+: Process Tap + AudioUse Virtual Mic / Sink

Use `catap` Process Tap for selected-process capture. Grant the running terminal/host the requested macOS audio capture permissions. Send AI playback to **AudioUse Virtual Sink** and select **AudioUse Virtual Mic** inside WeChat / Phone / the meeting app. Keep app speaker output on its normal device; **no system default speaker or microphone change is required**.

For manual driver installation from the repository root:

```bash
(cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh)
```

The universal arm64+x86_64 HAL driver connects the output-only Sink to the input-only Mic. It does not perform acoustic echo cancellation. BlackHole remains an alternative for apps accepting virtual devices; tested WeChat 4.x / Phone routing uses AudioUse Virtual Mic. See [macOS setup](docs/SETUP-MACOS.md) for permissions and Phone/Continuity specifics.

### Windows: WASAPI Application Loopback + VB-CABLE

Requires Windows 11 with build **20348+**. Install [VB-CABLE](https://vb-audio.com/Cable/) and reopen the call app after any requested reboot. Microsoft WASAPI Application Loopback captures the selected process tree. Send AI playback to **CABLE Input** (playback device); select **CABLE Output** (recording device) as the app microphone. Keep caller audio out of CABLE Input.

Process capture failure returns `process_capture_unavailable`; **there is no silent fallback to whole-system recording**. Leave `--allow-system-loopback` off for normal use. Native Windows live-call verification remains pending.

In a second activated terminal at the repository root:

```sh
audio-use doctor --json
audio-use desktop-targets --preset wechat --json
# macOS:
audio-use desktop-start --pid PID --playback-device "AudioUse Virtual Sink" --json
# Windows (run this instead):
audio-use desktop-start --pid PID --playback-device "CABLE Input" --json
```

Replace PID with the discovered process and retain the returned endpoint ID. Follow the [complete desktop walkthrough](docs/QUICKSTART-DESKTOP-AGENT.md) for session start, transcripts, Nudge, stop and endpoint release. Manually dial/accept/hang up in WeChat; stopping AI participation does not hang up the app call.

## 5. Agent Integration (CLI / MCP / Skill)

With the gateway running, register a project client explicitly or generate a configuration snippet:

```sh
audio-use install-agent --client codex --scope project --dry-run
audio-use install-agent --client codex --scope project
audio-use mcp-config --client codex
audio-use-mcp --transport stdio
```

MCP clients normally launch the last command themselves. The server exposes **13 tools** and forwards control to the local Agent API; PCM stays in the gateway. The backward-compatible `audio-use mcp` entry point remains supported. `install-agent` writes configuration and copies the Skill; `mcp-config` only prints configuration. The standalone install command defaults to **user scope**, so examples specify project scope. Preview user registration with `audio-use install-agent --client auto --scope user --dry-run` before applying it.

[SKILL.md](SKILL.md) provides the agent workflow; [MCP setup](docs/MCP-SETUP.md) covers Claude Code, Codex, Cursor and Antigravity; [Agent API](docs/AGENT-API.md) defines session, cursor and command receipts.

## 6. Voice Engine Providers

**Gemini Live** and **OpenAI Realtime** have runnable adapters. Discover availability, configured credentials and engine options before starting:

```sh
audio-use providers --json
```

The local console can configure/test keys and optional compatible server URLs. Discovery is not proof of a successful connection to a specific server. **TTS Pipeline, Web ChatGPT and Web Gemini are planned registry entries, not running features.** The browser microphone test is a separate existing console feature. See the [provider contract](docs/PROVIDER-INTERFACE.md).

## 7. Platform Support Matrix

| Platform | Capability | Status / evidence boundary |
|---|---|---|
| macOS 14.2+ | Native process capture + AudioUse virtual audio | **Real-device verified on tested setup**: reported WeChat 4.2 / Phone calls; other hosts/app versions remain to verify |
| Windows 11 build 20348+ | WASAPI process capture + VB-CABLE | **Implemented; CI/unit-test verified; live call pending** |
| Linux | Gateway + CLI/MCP + USB endpoint transport | **Implemented; physical USB call verification pending**; native process capture is **planned** |
| iOS USB-C | Optional StickS3 USB headset bridge | **Real-device verified on tested iPhone path**: cellular and WeChat calls |
| Android USB-C | USB Audio Class headset routing | **Implemented generic USB endpoint; device/ROM verification pending**; no native Android backend |

“Real-device verified”, “CI/unit-test verified”, “implemented but not physically verified”, and “planned” describe different evidence levels. A build or USB tone test does not verify native call audio. See [project status](docs/PROJECT-STATUS.md) for precise remaining checks.

## 8. Mobile Compatibility (Android / iOS / StickS3)

ESP32-S3 / StickS3 is an **optional USB Audio Class endpoint**, primarily the tested iOS compatibility bridge. A gateway host is still required. Android routing, Lightning adapters and HID answer/hang-up need their own device evidence.

### Tested iPhone demonstration

<div align="center">

<a href="https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4">
  <img src="docs/assets/demo-iphone-wechat-cover.jpg" width="320" alt="Real iPhone WeChat voice call via M5Stack StickS3 USB-C + Audio Use Gateway">
</a>

<br>

**▶ [Watch Full Demo (720p · 91s · with audio)](https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo.mp4)** · [Compact Version (8.3 MB)](https://github.com/chenshaorong0118/audio-use/releases/download/v1.0.0/audio-use-iphone-wechat-demo-web.mp4)

<sub>Unedited real-world WeChat voice call on a stock USB-C iPhone + M5Stack StickS3 (<code>bridge48k</code>) + Audio Use Gateway + live transcript console. Real-time full-duplex speech &amp; instant barge-in; avatars/names masked.</sub>

</div>

### Existing USB evidence and setup

- USB-C iPhone + `bridge48k`: cellular and WeChat calls reported verified with Gemini Live and OpenAI Realtime; one **165 s** full-duplex run recorded **0 disconnects, 0 tx_fail, 0 clipping**. This does not establish zero UDP loss or 165 s testing of every combination.
- macOS + StickS3: driverless enumeration, **2 s tone440: 64000/64000 B, 440 Hz, peak 8000**; 400 ms full-duplex loopback: **peak 9999/10000, 660 Hz, 0 dropouts**.
- Windows 11 + StickS3: playback/capture and HID enumeration with **ErrorCode 0**; **2 s tone440: 64000/64000 B**. These results do not verify native Windows application capture.
- Consumer Play/Pause (`0xCD`) and Telephony Drop (`0x26`) are implemented; iOS cellular/mainland WeChat hang-up is not established.

[Download successful CI firmware](https://github.com/chenshaorong0118/audio-use/actions): `bridge48k` for the tested iPhone route; `bridge`, `tone440`, `loopback` and `loopback48k` remain available. Follow the [USB / Mobile Endpoint guide](docs/SETUP-USB-ENDPOINT.md) for initial/app-only flashing, SoftAP provisioning, network ports, host tests and source builds. [Protocol](docs/PROTOCOL.md) and [tuning](docs/TUNING.md) retain the hardware technical details.

## 9. Security & Privacy

- Agent HTTP/SSE binds to **127.0.0.1:8767** with an independent Bearer token stored outside the repo and strict Host/Origin checks. Keep credentials out of commands and transcripts.
- Process capture must not silently degrade to system-wide recording. Whole-system Windows capture requires explicit opt-in.
- Local WAV recording is **off by default** (`AUDIO_DEBUG_WAV=0`); enable only for consented diagnostics. JSONL telemetry is separate; `AUDIO_USE_DISABLE_LOGS=1` disables JSONL/WAV file creation.
- `GATEWAY_TOKEN` protects only `/ws/device`, not UDP or the console. Use a trusted LAN for hardware transport; keep Agent/MCP listeners loopback.
- Use and test calls with participants informed and consenting. Command receipts do not prove remote call state, DTMF recognition or handset action.

## 10. Development / Contributing

The product architecture is v0.5; the package version remains **0.4.0**. See [project status](docs/PROJECT-STATUS.md) for development checks, exact environment requirements, evidence and the roadmap. Firmware source, five CI variants, existing protocols and tests remain part of the project. Validate each new endpoint/app combination before broadening compatibility claims.

| Document | Purpose |
|---|---|
| [Product architecture v0.5](docs/ARCHITECTURE-v0.5.md) | Current runtime-first positioning and endpoint strategy |
| [Project status](docs/PROJECT-STATUS.md) | Package version, platform evidence, configuration and remaining checks |
| [Desktop Quick Start](docs/QUICKSTART-DESKTOP-AGENT.md) | macOS / Windows capture, injection and session walkthrough |
| [macOS setup](docs/SETUP-MACOS.md) · [Windows setup](docs/SETUP-WINDOWS.md) | Platform installation, permissions and troubleshooting |
| [Desktop routing](docs/DESKTOP-WECHAT.md) | Native routing, optional USB audio and legacy bridges |
| [Agent API](docs/AGENT-API.md) · [MCP setup](docs/MCP-SETUP.md) · [Skill](SKILL.md) | HTTP/SSE, CLI, 13 MCP tools and agent workflow |
| [Voice provider contract](docs/PROVIDER-INTERFACE.md) | Runnable engines and planned extension contracts |
| [USB / Mobile Endpoint guide](docs/SETUP-USB-ENDPOINT.md) | Firmware downloads, flashing, SoftAP and host checks |
| [Protocol](docs/PROTOCOL.md) · [Audio tuning](docs/TUNING.md) | Existing hardware framing, DSP and diagnostics |
| [Engineering architecture v0.3](docs/ARCHITECTURE-v0.3.md) | Historical baseline and compatibility invariants |
