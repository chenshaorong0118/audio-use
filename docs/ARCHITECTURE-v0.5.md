# Audio Use Product Architecture v0.5

> **Status:** Product/architecture direction, 2026-12-03<br>
> **Repository baseline reviewed:** `main` at `c388b6b0d7ab2116a69f13df2be50b9f5e837fc7` (documentation refactor baseline)<br>
> **Purpose:** Re-center Audio Use around the cross-platform audio runtime and endpoint ecosystem. This document supersedes the product-positioning emphasis of the earlier v0.3 architecture note; it does not invalidate the v0.3 runtime invariants or wire-protocol compatibility rules.

---

## 1. Product definition

**Audio Use is a cross-platform audio runtime and control plane for AI agents.**

It gives an Agent a reliable way to:

- discover audio endpoints and their capabilities;
- capture audio from a selected application or communication endpoint;
- inject generated speech into that endpoint's input path;
- maintain a long-running real-time voice session;
- read incremental transcripts and runtime events;
- interrupt, nudge, send in-band DTMF, and invoke endpoint-specific controls;
- inspect what is available and why a capability is unavailable.

Audio Use is the **audio execution layer**, not a voice-agent framework, telephony provider, screen automation framework, or hardware product.

The product should be understood as:

1. **Audio Runtime** — capture, routing, processing, pacing, echo protection and lifecycle.
2. **Agent Control Plane** — CLI / MCP / HTTP / SSE / Skill.
3. **Desktop Native Endpoints** — macOS process taps and Windows Application Loopback.
4. **Virtual Audio** — virtual microphone/sink routing and application audio injection.
5. **Voice Engine Providers** — Gemini Live, OpenAI Realtime and future compatible engines.
6. **Mobile Compatibility** — Android USB routing (pending verification), USB Audio and optional StickS3.

The runtime and endpoint abstractions are the product. A particular board, driver or model is an implementation choice.

## 2. Endpoint strategy: platform-native first, compatibility bridge when needed

StickS3 is **not the center of Audio Use**. It is an optional USB headset endpoint and a pragmatic compatibility bridge for iOS, where ordinary third-party apps cannot freely capture and inject another app's live call audio.

The product hierarchy is:

| Priority | Endpoint family | Role | Current status |
|---|---|---|---|
| Primary desktop path | macOS native process capture + virtual mic/sink | Capture only the selected app; inject AI speech into its microphone path without routing all system audio | macOS 14.2+ path implemented; reported live WeChat 4.2 / Phone verification on tested setup |
| Primary desktop path | Windows Application Loopback + virtual microphone | Capture the selected process tree and inject AI speech through a recording endpoint | Native capture implemented; VB-CABLE routing integrated; live Windows call verification still pending |
| Compatibility path | USB Audio Class headset endpoint | Use the host OS's standard audio routing when native app-level access is unavailable | Generic USB audio is supported; StickS3 is the current reference implementation |
| iOS bridge | StickS3 / ESP32-S3 USB-C UAC 2.0 + HID | Pragmatic physical bridge into iOS cellular and WeChat audio paths | iPhone USB-C real-call path reported verified; this is a platform workaround, not the universal architecture |
| Other future endpoints | Android USB, Linux native capture, Bluetooth/SIP/other transports | Extend endpoint coverage when evidence and use cases justify it | Explicitly pending or out of current scope |

### Product language

Prefer:

- "Audio Use Runtime"
- "native desktop audio endpoint"
- "process-isolated capture"
- "virtual microphone/sink"
- "USB headset compatibility endpoint"
- "iOS hardware bridge (optional)"

Avoid describing the whole product as:

- an ESP32/StickS3 project;
- a USB headset product;
- a phone-call bot;
- a device-specific audio bridge.

The ESP32-S3/StickS3 should appear in documentation as one endpoint implementation and as the currently verified iOS compatibility route. It should not dominate the product introduction, architecture diagram, roadmap, package naming or core abstractions.

## 3. Architecture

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
          ├─ macOS Virtual Mic / Sink
          ├─ Windows WASAPI Application Loopback
          ├─ Windows Virtual Microphone (VB-CABLE)
          ├─ USB Audio Class Endpoint
          │  └─ ESP32-S3 / StickS3 (optional)
          │     LAN: TCP/WS 8765 + UDP 8766
          └─ Linux / Android native endpoints (planned)
```

“Endpoint Manager” names the gateway’s endpoint lifecycle/routing responsibility;
it does not imply a new standalone service or a module with that exact name.
Linux/Android native endpoints are planned. Android USB UAC routing is a separate,
implemented generic endpoint path with device/ROM verification pending.
Native desktop endpoints do not require the LAN hardware transport.

Firmware is maintained in [audio-use-esp32](https://github.com/audio-use/audio-use-esp32). This repository retains
the generic `/ws/device` protocol, UDP transport and remote endpoint adapter.
Native desktop endpoints share bounded queues and sounddevice playback in
`gateway/endpoints/audio_io.py`.

The gateway owns PCM, provider sockets, session state, endpoint lifecycles, pacing and transcript history. CLI/MCP are stateless clients. Disconnecting an Agent client must not terminate a running audio session.

### 3.1 Control plane and data plane

| Interface | Bind | Purpose | Compatibility rule |
|---|---|---|---|
| Console/device HTTP + WS | Existing :8765 listener | Human console and remote-device WS control | Preserve existing paths |
| Hardware PCM | Existing UDP :8766 | 20 ms / 16 kHz mono PCM16 hardware audio | Do not change the packet format in control-plane milestones |
| Agent API | 127.0.0.1:8767 | Authenticated local HTTP and SSE | Separate `AGENT_API_TOKEN`; never expose on LAN |
| MCP | stdio by default; optional local Streamable HTTP | Agent-facing tools that call the Agent API | No PCM or provider sockets in MCP process |

The two gateway listeners share the same long-lived runtime and asyncio-owned state. Do not introduce Redis, a second audio process or an MCP-owned media loop merely to support Agent integrations.

### 3.2 Endpoint contract

An endpoint describes an audio transport and the operations it can actually perform. Capabilities are declarations, not promises inferred from the endpoint's name.

Examples:

- `capture`, `playback`, `full_duplex`
- `process_isolated`
- `hardware_hook`
- `dtmf_inband`
- `flush_ack`
- `device_playback_position`

Do not require every endpoint to implement every operation. A macOS process capture endpoint may only capture; a virtual microphone endpoint may only accept playback; a USB headset endpoint may support full duplex and HID hook actions.

The Agent API should expose endpoint capabilities and clear unavailable reasons. It must not silently substitute system-wide capture when process-isolated capture fails.

### 3.3 Session and transcript contract

Keep these state dimensions independent:

- `state`: AI engine lifecycle (`starting`, `ready`, `stopping`, `stopped`, `failed`);
- `gate_state`: local AI audio gate (`armed`, `open`, `closed`);
- `remote_call_state`: independently evidenced remote call state (`unknown`, `ringing`, `connected`, `ended`).

An audio heuristic opening the gate is not proof that a remote phone call connected.

Each session owns a monotonic transcript sequence, bounded event history, utterance IDs and revisions. HTTP cursor reads and SSE subscriptions must not share or block the media queue. Slow SSE consumers disconnect and resume from a cursor.

Mutating commands use `request_id` idempotency. Same ID plus same parameters replays the original receipt; same ID plus different parameters returns HTTP 409. Ambiguous DTMF/HID outcomes return `outcome_unknown` and are never blindly retried. Stop has highest command priority.

### 3.4 Nudge and interruption

A `timing=now` Nudge invalidates old output using a monotonically increasing stream epoch, cancels the current model response, clears gateway/Pacer output, requests endpoint flush and reconciles model context using only observable playback evidence.

Keep receipts honest:

- `accepted`: gateway admitted the command;
- `forwarded`: command was sent to the provider or endpoint;
- `flush_sent`: flush request was sent;
- `flush_completed`: the relevant output buffer confirmed clearing;
- `outcome_unknown`: the final physical or remote effect cannot be established.

Do not claim that the handset played, heard, understood or acted on a command without independent evidence. Until a hardware endpoint implements playback-position reporting and `flush_ack`, hardware playback position is estimated or unknown, not exact.

## 4. Current implementation snapshot

This section records repository evidence, not a claim that every path has been validated on every machine.

### 4.1 What was delivered during the 2026-12-02 evening push

Local time below is Asia/Taipei (UTC+8). The work moved the repository substantially beyond the earlier v0.3 proposal:

| Local time | Commit | Delivered |
|---|---|---|
| 14:34 | `fcc79aa` | M1-1: SessionRegistry, CommandQueue, UtteranceAssembler and AudioEndpoint protocol |
| 16:02 | `f397ada` | M1-2: stream epoch, full-chain Nudge flush, OpenAI truncate handling and exclusive DTMF output |
| 16:21 | `bb8aa38` | M1-3: same-process dual listener, loopback Agent HTTP API and resumable SSE |
| 16:55 | `70ad908` | M2-1: pyproject, stateless CLI and thin MCP server |
| 17:28 | `50d460e` | M2-2: bounded desktop bridge queues, native-rate capture and stateful resampling; desktop pacer tuned |
| 18:08 | `e50cf8b` | M3-1: `audio-use doctor --json`, diagnostics and root `SKILL.md` |
| 18:33 | `b437b22` | M3-2: native desktop capture layer, macOS catap endpoint and desktop API |
| 19:01 | `2e9f44e` | M3-3: Windows 11 Application Loopback backend with strict no-silent-system-fallback rule |
| 23:29 | `3b865ec` | macOS AudioUse Virtual Mic/Sink HAL driver and Doctor detection |
| 23:29 | `00f4608` | Desktop live-call hardening: catap 0.6.1, VAD/barge-in, echo guard and MCP parity |
| 23:30 | `665f12a` | Documentation for AudioUse Virtual Mic/Sink and desktop call workflow |
| 00:11 (Dec 3) | `447ed70` | Unified Voice Engine Registry and Visual Console v2 |
| 00:39 (Dec 3) | `65528fc` | v0.4.0 package, 13-tool MCP server, client config generation and safe dial preparation |
| 00:40 (Dec 3) | `5b35633` | v0.4.0 multi-platform project status and MCP handoff documentation |

### 4.2 Subsequent progress on 2026-12-03

| Local time | Commit | Delivered |
|---|---|---|
| 10:03 | `3e9d8a7` | CI installs editable package before gateway tests so `httpx` is available for console API tests |
| 10:59 | `418b342` | Custom Gemini/OpenAI realtime server URL support; loopback-only console API setup/probe and clearer credential setup guidance |

The original implementation snapshot reviewed `418b342`; its GitHub Actions push workflow run #34 completed successfully. This is CI evidence, not a substitute for physical Windows call testing or cross-device verification.

Later source additions on the documentation baseline:

| Commit | Delivered | Evidence boundary |
|---|---|---|
| `9b5f432` | Python 3.12 one-line installers, project registration, install-agent, gateway CLI | Installer/unit/CI coverage; no new physical call verification implied |
| `c388b6b` | This runtime-first product architecture | Documentation only; package remains 0.4.0 |

### 4.3 Capability and verification status

| Area | Implementation status | Evidence / remaining boundary |
|---|---|---|
| Agent control plane | Implemented | Local HTTP/SSE API, session registry, transcript cursor, CLI, Doctor and MCP tools; CI passes on reviewed head |
| Voice engines | Gemini Live and OpenAI Realtime runnable | TTS and browser voice entries are registry placeholders, not runnable adapters |
| macOS desktop | Implemented | catap process capture plus AudioUse Virtual Mic/Sink; reported live WeChat 4.2 / Phone zero-hardware route on tested setup; signed/notarized distribution remains pending |
| Windows desktop | Implemented | Microsoft Application Loopback process capture and VB-CABLE routing; mocked/CI tests pass; live call and audio-quality verification remains pending |
| Shared desktop audio I/O | Implemented | Bounded queues and playback in `audio_io.py`; native capture backends share the helper |
| iOS USB-C | Implemented compatibility path | StickS3 real iPhone cellular and WeChat full-duplex path reported verified; one 165 s run recorded 0 disconnects, 0 tx_fail and 0 clipping |
| Android USB-C | Pending | Device/ROM/WeChat routing and OTG power matrix not yet verified |
| Linux native desktop | Pending | No native per-process capture backend |
| HID call control | Partial | Consumer Play/Pause and Telephony Drop implemented; iOS cellular and mainland WeChat hang-up not established |
| Custom realtime server URLs | Implemented on current head | Endpoint resolution/probe and local console setup; validate against each intended compatible server |

## 5. Roadmap, re-centered around runtime and endpoints

### P0 — Stabilize the runtime contract

- Keep SessionRegistry, UtteranceAssembler, command idempotency and SSE cursor semantics stable.
- Keep Nudge epoch/flush semantics observable and conservative.
- Keep endpoint capability reporting truthful.
- Preserve the current hardware wire protocol until a separately reviewed firmware milestone.
- Maintain regression tests for Web UI, CLI, MCP and live-provider adapters.

### P1 — Make desktop the default showcase

- Finish physical Windows 11 call verification for WeChat and at least one meeting application.
- Test macOS app/version combinations and Intel/Apple Silicon hosts; prepare signed/notarized driver distribution.
- Keep process-isolated capture as the default. System-wide loopback is explicit opt-in only.
- Improve installation and Doctor guidance so a user can identify capture permission, target process, virtual microphone and playback route independently.
- Use shared audio I/O for native desktop backends; the standalone legacy WS bridge has been removed.

### P2 — Mobile compatibility, not mobile-first architecture

- Keep StickS3 as an optional generic USB Audio Class endpoint, with iOS as its primary current use case.
- Verify Android USB routing across OEM ROMs before claiming support.
- Continue HID profile experiments only with per-device evidence; a sent HID report is not proof of answer/hang-up.
- Plan firmware epoch/flush acknowledgement as a versioned, backward-compatible protocol extension.
- Preserve the known-good iOS `bridge48k` artifact during all firmware experiments.

### P3 — Expand the endpoint ecosystem

Prioritize only after the core desktop path and API contract are stable:

- Linux native process capture;
- additional virtual audio backends;
- Android-specific routing improvements;
- additional USB Audio Class devices;
- SIP or other telephony transports only if they add reach beyond existing application audio paths.

## 6. Non-goals and safety boundaries

- Audio Use does not bypass OS permission prompts or application security boundaries.
- Process-isolated capture must never silently degrade to system-wide capture.
- Audio Use does not automate risky third-party call UI actions. WeChat dial/accept/hang-up remains human-controlled unless a supported and verified endpoint control exists.
- Stopping an AI session is not the same as hanging up a remote call.
- A provider tool call, DTMF waveform emission or HID transfer is not proof of remote execution.
- Recording and monitoring must be transparent, consent-based and subject to local law.
- No claim of universal Android/iOS/Windows/macOS compatibility from one tested device or one successful CI run.

## 7. Documentation alignment checklist

Documentation alignment rules for the v0.5 refactor:

- `README.md` and `README.zh-CN.md`: lead with the Audio Runtime and native desktop endpoints; move the StickS3/iPhone demo into an optional mobile compatibility section rather than the product's opening identity.
- `docs/ARCHITECTURE-v0.3.md`: keep as historical engineering baseline; link this v0.5 product architecture as the current positioning and roadmap.
- `docs/PROJECT-STATUS.md`: update release/status version when the package version actually changes; do not call a version v0.5 merely because a v0.5 document exists.
- `docs/QUICKSTART-DESKTOP-AGENT.md`: make native desktop the primary quickstart and present StickS3 as the iOS bridge route.
- Keep platform verification claims separated into real-device, mocked/CI and pending categories.

---

**Decision:** Audio Use is a platform-neutral Audio Runtime with a first-class endpoint ecosystem and Agent Control Plane. StickS3 remains a valuable, proven iOS compatibility bridge, but it is not the product's organizing principle.
