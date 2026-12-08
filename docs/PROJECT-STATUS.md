# Project status and multi-platform handoff — v0.5.0

This is the engineering handoff for the current `0.5.0` package in
[pyproject.toml](../pyproject.toml). It records implemented behavior, reported
live verification, setup, configuration, and remaining work. The
[v0.5 product architecture](ARCHITECTURE-v0.5.md) is the current positioning
baseline; [v0.3](ARCHITECTURE-v0.3.md) remains the historical engineering baseline
and compatibility contract. This working tree prepares v0.5.0; it does not
establish a published release. Use this page for status and
[MCP setup](MCP-SETUP.md) for client wiring.

## 1. Current release and platform verification

**Audio Use is a cross-platform Audio Runtime and Agent Control Plane.**
Priorities: Audio Runtime → Agent Control Plane → Desktop Native Endpoints →
Virtual Audio → Voice Engine Providers → Mobile Compatibility. StickS3 is an
optional USB Audio Class endpoint, primarily the tested iOS compatibility route.

Current source baseline: `18d9f2a` on `main` (2026-12-03), plus the uncommitted
v0.5.0 preparation (package metadata, this documentation, the MCP closed-loop
regression, and its CI collection). Package version is `0.5.0`. Prior milestones include local console
key/server configuration and connection probes (`418b342`), Python 3.12 installers,
`install-agent` and `audio-use gateway` (`9b5f432`), and the product architecture
(`c388b6b`). The macOS milestones below are now on main.

v0.5.0 includes **Gateway Visual Console v2** at
<http://127.0.0.1:8765/>, a **Unified Voice Engine Registry**, a turnkey
**`audio-use-mcp` server with 15 tools**, client configuration generation, and
safe dialing preparation. Console v2 includes desktop target/playback selection,
driver diagnostics, engine/model/voice discovery, live transcripts, prompt
presets, Whisper Nudge controls, audio levels, transport telemetry, and a
`desktop_voice` panel for the Voice app target, independent playback device,
and macOS capture-mute option.

Gemini Live, OpenAI Realtime, and `desktop_voice` are runnable engines. The
desktop bridge needs no model API key and relies on the user starting native
Voice in the app; it does not support text Nudge, system prompts, `speak_text`,
or DTMF tools. Whisper Nudge is supported by the realtime API providers. `tts_pipeline`,
`web_chatgpt`, and `web_gemini` are reserved registry entries with discovery
metadata and option schemas; they remain `available: false`, `status: planned`.
They are extension contracts, not working TTS or browser voice adapters.

### Platform support and evidence levels

| Platform / path | Capability | Verification status | Evidence / remaining boundary |
|---|---|---|---|
| **macOS 14.2+** | catap Process Tap + dual-pair AudioUse Virtual Mic/Sink and Voice Mic/Sink; `desktop_voice`; Python 3.11+ | **Real-device verified on tested setup** | Recorded WeChat and Apple Phone (`avconferenced`) ↔ Codex native Voice calls, installed four-device driver, and CATapMuted speaker suppression. See the evidence below. Universal arm64+x86_64 compilation does not verify every host/app version; signed/notarized distribution pending. |
| **Windows 11 build 20348+** | Microsoft WASAPI Application Loopback + VB-CABLE | **Implemented; CI/unit-test verified; live call pending** | Mocked process-capture/privacy tests; physical call audibility, echo, interruption, permission and recovery checks pending. No silent whole-system fallback. |
| **Linux** | Gateway, CLI/MCP, browser microphone test, USB endpoint transport | **Implemented; physical USB call verification pending** | No native Linux process-capture backend; that capability is **planned**. Gateway may run here while a board plugs into another host. |
| **iOS USB-C** | Optional StickS3 UAC headset bridge | **Real-device verified on tested iPhone path** | Cellular/WeChat with both live providers reported verified; not every device/app/network combination. |
| **Android USB-C** | Generic UAC headset firmware/routing path | **Implemented generic endpoint; not physically verified on Android** | Device/ROM/WeChat routing and OTG power checks pending; no native Android backend. |
| **Agent control plane** | CLI / MCP / HTTP / SSE / Skill | **CI/unit-test verified** | 13 MCP tools; client disconnection does not terminate gateway sessions. |
| **TTS / Web Voice Bridge** | Reserved provider registry entries | **Planned; not runnable** | Available=false, status=planned until a working adapter is registered. |

“Implemented” states source availability; “CI/unit-test verified” states automated
coverage; “real-device verified” requires a recorded physical result and stays
limited to the tested setup. An implementation can remain physically unverified.

### macOS milestones on main and their evidence

The physical results below are retained repository reports, not new hardware
verification performed during this release preparation:

- **Dual-pair four-device HAL driver**: [the verification record](DESKTOP-VOICE-BRIDGE.md#当前验证边界)
  reports a universal build, `test_ring` / `test_driver`, installation, and doctor
  detecting **AudioUse Virtual Mic/Sink + AudioUse Voice Mic/Sink**. The
  [driver](../drivers/macos-virtual-mic/README.md) uses independent rings for
  call and Voice audio; shared clocking does not mix the two groups.
- **CATapMuted speaker suppression** (`ef1c2de`): the same record reports Codex
  capture with ordinary output (`500/497` total/nonzero frames, `-26.56 dBFS`)
  and muted output (`499/499`, `-25.78 dBFS`), with captured PCM retained,
  speaker playback suppressed during capture, and playback restored afterward.
  `desktop_voice` exposes `mute_capture: true`; the call-side start API does
  not expose capture mute, so this is not automatic muting of both apps.
- **`desktop_voice` real-device bridge** (`9194b9e`): recorded multi-turn
  **WeChat ↔ Codex native Voice** and **Apple Phone / `avconferenced` ↔ Codex
  native Voice** calls, with both directions reported at `50.0 fps`, `fail=0`,
  `flush=0`, and no observed crosstalk or echo on that setup. This does not
  establish compatibility with every ChatGPT/Doubao version or prolonged
  restart/hotplug stability. See [bridge routing and limits](DESKTOP-VOICE-BRIDGE.md).
- **Console and routing polish** (`18d9f2a`): [Visual Console v2](../gateway/static/index.html)
  includes the `desktop_voice` panel. CoreAudio enrichment in
  [desktop_control.py](../gateway/desktop_control.py) attaches
  `active_virtual_mic: "call" | "voice"` for running input clients, rendered as
  **[Virtual Mic] / [Voice Mic]** activity hints. These are activity hints, not
  proof of remote call connection or audio quality.
- **Phone preset and Doubao aliases** (`18d9f2a`):
  [target resolution](../gateway/endpoints/native_desktop.py) prioritizes the
  unique `avconferenced` match for `--preset phone`; other ambiguities still
  require a PID. [Desktop inspection](../agent/desktop_inspect.py) recognizes
  Doubao / 豆包 and its browser/helper aliases. Coverage is in
  [macOS capture tests](../gateway/tests/test_macos_capture.py) and
  [inspection tests](../agent/tests/test_desktop_inspect.py); alias support
  does not establish a Doubao live-call result.
- **Optional macOS system-input borrow/auto-restore** (`18d9f2a`): the console's
  `POST /api/desktop/system-input` accepts `voice_mic` / `restore` only from a
  same-origin loopback client. It saves the prior physical input when available,
  switches to **AudioUse Voice Mic** for apps without a mic picker, and restores
  the saved input (or an available physical input) manually or on orderly
  gateway shutdown. Restoration is best effort; abrupt process termination
  cannot run shutdown cleanup. See [manager implementation](../gateway/desktop_control.py)
  and [gateway security/lifecycle](../gateway/server.py). This is implemented
  behavior, not a newly recorded physical acceptance test.

[Provider tests](../gateway/tests/test_desktop_voice_bridge.py) exercise bridge
configuration/lifecycle; [console JavaScript regression](../gateway/tests/ui_state_test.js)
checks the desktop Voice catalog and options payload. The new
[MCP closed-loop test](../agent/tests/test_mcp_e2e.py) dispatches the real
FastMCP tools (MCPServer on SDK v2) through `AgentClient` and an authenticated
in-process Agent API + `CallHub`: target listing with both active-mic hints,
`phone` → `avconferenced`, endpoint/session start, fake capture/playback PCM,
transcript reads with cursors, scoped Whisper Nudge with idempotent replay,
session stop, and endpoint release. Hardware and the realtime provider are
fake; this is automated control-plane evidence, not another live call.
The optional MCP CI step now collects `test_mcp*.py` so it includes this test
after installing the SDK; a new CI run was not triggered by this preparation.

### Retained USB endpoint evidence

StickS3 remains a UAC 2.0 + HID compatibility endpoint with Wi-Fi provisioning,
UDP transport and five firmware variants. Existing reported hardware checks:

| Tested path | Recorded result | Boundary |
|---|---|---|
| macOS CoreAudio + StickS3 | Driverless enumeration; 2 s tone440 **64000/64000 B, 440 Hz, peak 8000**; 400 ms full-duplex loopback **peak 9999/10000, 660 Hz, 0 dropouts** | USB results do not expand desktop app/model coverage. |
| Windows 11 + StickS3 | Playback/capture and HID enumeration **ErrorCode 0**; 2 s tone440 **64000/64000 B** | Does not verify native WASAPI call capture. |
| USB-C iPhone + bridge48k | Cellular/WeChat reported verified with Gemini Live/OpenAI Realtime; **165 s, 0 disconnects, 0 tx_fail, 0 clipping** in one recorded run | Not 165 s for every combination; not proof of zero UDP packet loss. |
| HID call control | Consumer Play/Pause (0xCD) + Telephony Drop (0x26) implemented | iOS cellular/mainland WeChat answer/hang-up effect not established. |

Android, Lightning adapters and Linux physical USB calls remain to verify.
See the [USB / Mobile Endpoint guide](https://github.com/audio-use/audio-use-esp32) for firmware and
provisioning; the [91-second demo](../README.md#mobile-compatibility)
remains in the README's Mobile Compatibility section.

The reported iPhone hardware run lasted 165 seconds with zero disconnects,
`tx_fail`, or clipping. This is one measured run, not a guarantee of zero UDP
loss or universal host compatibility. See [protocol and device checks](PROTOCOL.md)
and [macOS setup](SETUP-MACOS.md) for the existing evidence and limitations.
Live results above are project handoff evidence; local unit tests do not repeat
calls or install drivers.

## 2. Repository and runtime architecture

```text
audio-use/
├── gateway/                     Resident audio runtime; run server.py from checkout
│   ├── server.py                CallHub, console/WS listener, shared lifecycle
│   ├── agent_api.py             Separate loopback HTTP/SSE control listener
│   ├── desktop_control.py       Shared desktop validation, diagnostics, lifecycle
│   ├── protocol.py              Wire constants and command/options validation
│   ├── providers/               LiveProvider contract, ProviderRegistry, live adapters
│   ├── endpoints/               Shared audio_io queues/playback, remote and native endpoints
│   ├── static/index.html        Visual Console v2
│   └── tests/                   Python suites plus ui_state_test.js
├── agent/                       Stateless HTTP/SSE client, CLI, doctor, MCP, safe dialer
│   └── tests/                   Client/CLI/doctor/MCP/dialer regression tests
├── drivers/macos-virtual-mic/    Original HAL driver, ring buffer, C tests, build/install
└── docs/                        Setup, protocol, API, provider extension and handoff docs
```

One gateway process and asyncio loop own `CallHub`, provider connections, PCM,
endpoint lifecycles, session/transcript registries, and command queues. CLI and
MCP are thin clients; disconnecting them does not stop an active call.

| Default address / transport | Role and configuration |
| --- | --- |
| TCP `0.0.0.0:8765` | HTTP console, `/api/*`, `/ws/ui`, and `/ws/device`; `GATEWAY_HOST` / `GATEWAY_PORT`. |
| UDP `8766` | StickS3 20 ms, 16 kHz mono PCM16 audio; always `GATEWAY_PORT + 1`. Hardware WebSocket carries JSON control/status. Remote devices can use binary WebSocket audio fallback. |
| HTTP/SSE `127.0.0.1:8767` | Bearer-authenticated Agent `/v1/*` API; `AGENT_API_HOST` / `AGENT_API_PORT`. |
| stdio, or HTTP `127.0.0.1:8768/mcp` | MCP transport. Streamable HTTP is optional and launched separately. |

Desktop native capture feeds caller audio directly into `CallHub`; generated AI
audio returns to the selected playback device. The macOS Sink→Mic driver joins
only the AI playback and app microphone paths. It does not capture a physical
mic or perform acoustic echo cancellation. Keep remote caller playback out of
the sink to avoid feeding the caller back into the call.

## 3. Installation and configuration

### Recommended installer and local configuration

From an existing checkout use `bash install.sh` on macOS/Linux or
`.\install.ps1` on Windows 11. [MCP setup](MCP-SETUP.md) includes the remote
one-line commands. The installers use uv/Python 3.12 (or an existing Python 3.12
fallback), select platform extras, and register detected **project** clients.
macOS may build/install the HAL driver with sudo and restart CoreAudio;
`--skip-driver` skips this step. Windows VB-CABLE is installed separately.

Activate the root `.venv`, run `audio-use gateway`, then open
<http://127.0.0.1:8765> to configure/test at least one voice provider. The local
settings API stores keys in `gateway/.env` without returning plaintext secrets.
Process environment variables take precedence. Key-configuration/probe routes
are loopback-only; the console is not made generally authenticated by them.

Installers pass `--scope project`; standalone `audio-use install-agent` defaults
to **user** scope. Always specify the intended scope; use `--dry-run` to preview.
Existing client configuration changes create `.bak` backups. See
[MCP setup](MCP-SETUP.md) for client detection and configuration paths.

Manual installation remains available below. Do not overwrite an existing
`gateway/.env`; use the local console or edit the existing file privately.

### Common prerequisites

Use Python 3.10+ for gateway/CLI/MCP and **Python 3.11+ for macOS native
capture**. Keep the repository checkout: editable installation packages the
`agent` CLI, while the gateway, console and driver run from source. Firmware lives in the standalone ESP32 repository.
Install Git; install Node.js if running the console regression test. Configure
at least one live provider key before starting an AI session.

Clone once, then follow the appropriate platform block:

```sh
git clone https://github.com/audio-use/audio-use.git
cd audio-use
```

### macOS: native desktop calls

macOS 14.2+ and Xcode command line tools are required for this route. From the
repository root:

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[macos]"
[ -f gateway/.env ] || cp gateway/.env.example gateway/.env
# Edit gateway/.env privately and configure a provider key.
(cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh)
python gateway/server.py
```

Installation restarts CoreAudio; end calls first and reopen the call app after
installation. Build output is locally ad-hoc signed, not notarized. Grant macOS
capture/microphone permissions when requested. In WeChat choose **AudioUse
Virtual Mic** as the microphone and keep its speaker on the normal output.
Route gateway playback to **AudioUse Virtual Sink**. The Mac's default audio
devices need not change. For Phone/Continuity, target `avconferenced` with the
`phone` preset and use Standard microphone mode. See
[macOS setup](SETUP-MACOS.md) and the [HAL driver guide](../drivers/macos-virtual-mic/README.md).

### Windows: native desktop calls

Use Windows 11 build 20348+ and PowerShell, from the repository root:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[windows]"
if (-not (Test-Path gateway/.env)) { Copy-Item gateway/.env.example gateway/.env }
notepad gateway/.env
python gateway/server.py
```

Install **VB-CABLE** separately using its administrator installer, reboot if
requested, and reopen the call app. Send AI output to **CABLE Input** (playback)
and select **CABLE Output** (recording) as the app mic. Capture the remote party
with the official per-process WASAPI backend. Never route remote party audio
into CABLE Input. `--allow-system-loopback` is an explicit Windows-only opt-in
to capture the default output's system-wide audio; leave it off for normal use.
See [Windows setup](SETUP-WINDOWS.md) and [desktop routing](DESKTOP-WECHAT.md).

### Linux and modular installations

Gateway/CLI/MCP plus StickS3 need no desktop virtual microphone package:

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[gateway,mcp]"
[ -f gateway/.env ] || cp gateway/.env.example gateway/.env
# Edit gateway/.env privately.
python gateway/server.py
```

The browser microphone test needs browser permission and a secure context
(localhost is suitable). It is distinct from the planned Web Voice Bridge.
On Linux use StickS3 for app/phone calls; `desktop-start` does not provide Linux
process capture. The board may plug into the Linux computer as a USB headset,
or into a phone while the gateway runs on Linux.

Existing modular extras remain supported: `pip install -e .` for CLI,
`.[mcp]` for the MCP SDK, `.[gateway]` for runtime dependencies, `.[desktop]`
for sounddevice playback, `.[macos-capture]` for pinned
`catap==0.6.1`, and `.[windows-capture]` for `comtypes`. The `macos` / `windows`
convenience extras combine the applicable components. HAL and VB-CABLE drivers
are separate from pip installation. Native desktop playback requires a working
PortAudio/sounddevice installation.

### Optional StickS3 hardware

Hardware is optional for native desktop calls. For iOS compatibility or a USB
headset host, use the [USB / Mobile Endpoint guide](https://github.com/audio-use/audio-use-esp32).
The standalone repository owns firmware builds, flashing, provisioning and
platform-specific checks. Hardware audio remains 16 kHz PCM16 / 20 ms over
UDP 8766; hardware WebSocket 8765 remains JSON control/status.

### Complete gateway environment reference

Copy [gateway/.env.example](../gateway/.env.example) to `gateway/.env`.
`server.py` loads that file; existing process environment variables take
precedence. Restart the gateway after changing configuration. Provider defaults
below are the repository's configured defaults, not an external model-availability
claim. Console/session requests can override model and voice.

| Variable | Example/default | Purpose and constraints |
| --- | --- | --- |
| `GEMINI_API_KEY` | Empty | Gemini Live credential. Set this and/or the OpenAI key privately. |
| `GEMINI_LIVE_MODEL` | `gemini-3.8-live` | Default Gemini model ID. |
| `GEMINI_VOICE` | `Puck` | Default Gemini voice. |
| `OPENAI_API_KEY` | Empty | OpenAI Realtime credential. |
| `OPENAI_REALTIME_MODEL` | `gpt-realtime-2.1` | Default OpenAI model ID. |
| `OPENAI_VOICE` | `marin` | Default OpenAI voice. |
| `GEMINI_BASE_URL` / `GEMINI_LIVE_URL` | Empty | Optional compatible Gemini server base/direct WebSocket URL; direct URL takes precedence. |
| `OPENAI_BASE_URL` / `OPENAI_REALTIME_URL` | Empty | Optional compatible OpenAI server base/direct WebSocket URL; direct URL takes precedence. |
| `GATEWAY_HOST` | `0.0.0.0` | Console/device TCP and hardware UDP bind host. For desktop-only local use, prefer `127.0.0.1`; StickS3 needs a reachable LAN interface. |
| `GATEWAY_PORT` | `8765` | Console/WebSocket TCP port; UDP is this port + 1. |
| `GATEWAY_TOKEN` | Empty | Optional `/ws/device` token; match board provisioning. Does not authenticate UDP or the console. Independent from the Agent token. |
| `AGENT_API_HOST` | `127.0.0.1` | Loopback only (`127.0.0.1`, `localhost`, `::1` accepted). Doctor and MCP use numeric IPv4; keep the default for turnkey setup. |
| `AGENT_API_PORT` | Example: `8767`; unset: `GATEWAY_PORT + 2` | Separate Agent HTTP/SSE port. CLI can use `--port` or its environment. MCP fixes the upstream gateway at `127.0.0.1:8767`; retain defaults when using MCP. |
| `AGENT_API_TOKEN` | Empty → generated token file | Independent printable ASCII Bearer token without whitespace. Empty uses private user state outside the repo: `~/.audio-use/agent_token`, or `%LOCALAPPDATA%\audio-use\agent_token` on Windows (home fallback if unavailable). |
| `GEMINI_VAD_START_SENSITIVITY` | `START_SENSITIVITY_LOW` | Accepts `START_SENSITIVITY_LOW`, `START_SENSITIVITY_HIGH`, `START_SENSITIVITY_UNSPECIFIED`; invalid values use default. |
| `GEMINI_VAD_END_SENSITIVITY` | `END_SENSITIVITY_HIGH` | Accepts `END_SENSITIVITY_LOW`, `END_SENSITIVITY_HIGH`, `END_SENSITIVITY_UNSPECIFIED`; invalid values use default. |
| `GEMINI_VAD_SILENCE_MS` | `500` | Integer, clamped to 200–3000 ms; invalid integers use default. |
| `GEMINI_VAD_PREFIX_PADDING_MS` | `200` | Integer, clamped to 0–1000 ms; invalid integers use default. |
| `UPLINK_ECHO_FLOOR_RMS` | `900.0` | Raw uplink RMS floor for playback echo guard; 5% gain below floor. |
| `UPLINK_ECHO_PASS_RMS` | `1300.0` | Gain ramps to 100% at this RMS. Both thresholds must be finite and satisfy `0 <= floor < pass`; invalid configuration resets the pair to defaults. |
| `AUDIO_DEBUG_WAV` | `0` | Optional local 16 kHz mono WAV taps in ignored `gateway/logs/`. `1`, `true`, or `yes` enables; off by default. JSONL telemetry remains enabled unless disabled below. |
| `AUDIO_USE_DISABLE_LOGS` | `0` | Set exactly `1` to disable telemetry JSONL and WAV file creation, including in tests. Does not silence ordinary console logging. |

Custom realtime server URLs require wss:// for public hosts; ws:// is allowed
only for loopback. A URL probe checks the intended realtime WebSocket handshake,
not every feature of a compatible server.

The gateway does not share its `.env` automatically with separately launched
CLI/MCP processes. Prefer the generated token file. If setting an explicit
`AGENT_API_TOKEN`, provide the same value privately to gateway and client
environments; do not put it in command arguments, URLs, screenshots, or committed
MCP configuration. CLI model defaults also read the CLI's own environment.

### Turnkey MCP integration and 15 tools

With the gateway running separately, generate a client snippet:

```sh
audio-use doctor --json
audio-use mcp-config --client codex
audio-use mcp-config --client claude
audio-use mcp-config --client grok
audio-use mcp-config --client antigravity
```

Copy the returned `config_snippet` value into the client settings; the command
only prints configuration. For Codex and Grok Build (stdio), the output also
includes a runnable `cli_command`. `claude` supplies JSON for Claude Desktop or
Claude Code. Grok Build uses `.grok/config.toml`; Antigravity uses the raw MCP
server configuration.
Use `--command /absolute/path/to/audio-use-mcp` (a `.exe` path on Windows) when
the app does not inherit your activated virtual environment. Client file paths
and examples are in [MCP setup](MCP-SETUP.md).

Clients normally launch **`audio-use-mcp --transport stdio`** themselves;
stdout is the protocol channel, diagnostics go to stderr. The backward-compatible
`audio-use mcp --transport stdio` entry point remains available. For compatible
HTTP clients, run `audio-use-mcp --transport streamable-http` separately and
use `audio-use mcp-config --client codex --transport streamable-http` to generate
the default `http://127.0.0.1:8768/mcp` connection. Keep this listener loopback;
Claude Desktop uses stdio.

| Tools | Role |
| --- | --- |
| `audio_doctor`, `audio_devices`, `audio_providers` | Inspect local readiness, endpoints/capabilities, and engine availability/options. |
| `audio_dial_prepare` | Preview validated native handler setup or return manual WeChat instructions. |
| `audio_desktop_targets`, `audio_desktop_start`, `audio_desktop_stop` | Find processes, bind capture/playback, and release streams. |
| `audio_desktop_system_input`, `audio_codex_voice` | Borrow/restore the macOS default microphone and control same-thread Codex Desktop Voice via the host gateway. |
| `audio_start`, `audio_read` | Reserve/start an AI session and page through session state/transcripts. |
| `audio_nudge`, `audio_dtmf` | Redirect speech and send keypad tones with gateway receipts. |
| `audio_stop`, `audio_call_control` | Stop AI participation; optionally send a hook to an endpoint advertising `hardware_hook`. |

`audio_read` covers state and transcripts; there are no separate `audio_status`
or `audio_transcript` tools. CLI `audio-use watch SESSION_ID --format ndjson`
provides continuous transcript streaming. Discovery reports configured credentials,
not a verified connection to a provider. See [Agent API](AGENT-API.md) for
idempotency, bounded transcript pages, SSE resumption, and receipt semantics.

### Safe dialing and WeChat handoff

`audio_dial_prepare(channel, target, launch=False)` previews instructions without
opening an app. CLI example:

```sh
audio-use dial --channel wechat --target 'Contact name' --json
audio-use dial --channel phone --target '+1 (415) 555-0123' --json
```

Supported channels are `phone`, `facetime`, `facetime_audio`, `meeting`, and
`wechat`. Phone/FaceTime handles are validated; meeting URLs require HTTPS.
Explicit `launch=True` / `--launch` hands supported URIs (`tel:`, `facetime:`,
`facetime-audio:`, `https:`) to the OS handler using argument vectors, not a
shell. Native handler availability varies by OS. A successful launch does not
verify a call; confirm the call/join action in the native app.

**WeChat always stays human-in-the-loop**, including when `launch=True` is
requested: `launched` stays false and `anti_bot_risk` is true. Never generate
WeChat UI click scripts or automate dialing, acceptance, or hang-up.

1. Run doctor, configure the virtual mic in the app, and list targets with
   `audio-use desktop-targets --preset wechat --json`.
2. Pre-bind the selected PID with `audio_desktop_start`, choosing **AudioUse
   Virtual Sink** on macOS or **CABLE Input** on Windows. Retain `endpoint_id`.
   If a preset matches multiple processes, select the intended PID explicitly.
3. Start the AI with that endpoint, `wait_for_answer=True`, and
   `gate_mode="auto_smart"`; retain `session_id`. Check session readiness with
   `audio_read`. Answer-gate state is an audio heuristic, not handset call state.
4. Have the user click **Voice Call / Accept** in WeChat. Read transcripts and
   nudge the AI as needed; keep the caller's speaker route separate.
5. Stop AI participation with `audio_stop`, have the user hang up in WeChat,
   then release capture with `audio_desktop_stop`.

Desktop endpoints have no hardware hook. `audio_stop` does not hang up an app
call. `accepted` / `forwarded` / flush receipts report gateway processing,
not proof of remote DTMF recognition, call termination, or AI compliance.

## 4. Development standards and verification

### Invariants to preserve

- Keep live PCM, provider connections, and session ownership in the gateway.
  Preserve request-ID idempotency, bounded queues/transcript retention, cleanup
  of owned tasks/timers/transports, and session conflict behavior.
- Preserve `stream_epoch` output cuts, stale-audio rejection, flush ordering,
  DTMF exclusivity, nudge scope/deadline rules, and backward-compatible imports,
  exported types/constants, CLI commands, and wire contracts.
- Keep Agent control on loopback with independent Bearer authentication and
  strict Host/Origin validation. Console `/api/desktop/*` also requires a real
  loopback client and same-origin checks; forwarded headers do not authorize it.
- Never return or log API keys, bearer tokens, or provider credentials. Doctor
  remains read-only metadata inspection: it does not start capture, request
  permissions, or print token values. Keep `.env`, WAVs, logs, and local secrets
  out of Git. Transcripts/telemetry may contain call content; manage them locally.
- Do not automate WeChat UI controls. Preserve validated native URL handoff and
  explicit system-loopback opt-in; never silently broaden capture scope.
- Register engines through **`ProviderRegistry`** with stable IDs, capabilities,
  factories, and schemas. CLI/MCP forward dynamic provider IDs/options; do not
  add parallel hardcoded engine switches. Planned entries remain unavailable
  until a working adapter is registered. Plugins validate option semantics and
  allowed destinations; discovery must never reveal credentials.

`GATEWAY_TOKEN` only covers `/ws/device`; UDP and the console are not protected
by it. Run the LAN surface on a trusted network. The authenticated Agent API is
a separate boundary, not an authentication layer for the console.

### Exact verification commands

From an activated environment at the repository root, run:

```sh
# macOS only; builds/tests the HAL bundle without installing or restarting audio:
./drivers/macos-virtual-mic/build.sh

python -m unittest discover -s agent/tests -v
# POSIX: disable on-disk call telemetry during gateway tests.
AUDIO_USE_DISABLE_LOGS=1 python -m unittest discover -s gateway/tests -v
node gateway/tests/ui_state_test.js gateway/static/index.html
python -m py_compile agent/*.py gateway/*.py gateway/providers/*.py gateway/endpoints/*.py
git diff --check
```

In PowerShell replace the gateway test line with:

```powershell
$env:AUDIO_USE_DISABLE_LOGS = "1"
python -m unittest discover -s gateway/tests -v
```

The console Python test runs the same JavaScript regression when Node is
available; the explicit Node command prevents an unnoticed skip. HAL tests need
macOS/Xcode. Firmware builds run in [audio-use-esp32](https://github.com/audio-use/audio-use-esp32). Python discovery includes mocked
Windows capture tests and does not require Windows hardware.

Two `test_agent_api.DualServerTests` cases bind real loopback sockets:
`test_same_process_loop_and_registry` and
`test_failed_agent_bind_releases_lan_without_starting_udp`. A sandbox denying
socket binding cannot run them. To run the remaining gateway cases in that
specific environment, set `AUDIO_USE_DISABLE_LOGS=1` (as above), then execute:

```python
import unittest

blocked = {
    "test_agent_api.DualServerTests.test_same_process_loop_and_registry",
    "test_agent_api.DualServerTests.test_failed_agent_bind_releases_lan_without_starting_udp",
}

def runnable(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from runnable(item)
        elif item.id() not in blocked:
            yield item

suite = unittest.defaultTestLoader.discover("gateway/tests")
result = unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite(runnable(suite)))
raise SystemExit(not result.wasSuccessful())
```

Report those exclusions explicitly and rerun the full suite on a host allowing
socket binds before treating integration verification as complete. Local test
passes do not replace a Windows physical call or installed-driver macOS checks.

### v0.5.0 release verification — 2026-12-03

Fresh local host results on `18d9f2a` plus this v0.5.0 release preparation, using the root
`.venv` (Python 3.12) and the installed MCP SDK v2 compatibility path:

| Exact command | Result |
| --- | --- |
| `.venv/bin/python -m unittest discover -s agent/tests -q` | **88 tests in 0.683 s; OK; exit 0**, including the real FastMCP closed-loop test (`agent/tests/test_mcp_e2e.py`). No skips. |
| `.venv/bin/python -m unittest discover -s gateway/tests -q` | **262 tests in 9.727 s; OK; exit 0**, including both real-socket `DualServerTests`. |
| `node gateway/tests/ui_state_test.js gateway/static/index.html` | **Passed; exit 0**. All five reported groups passed, including the `desktop_voice` panel/start options. |
| `./drivers/macos-virtual-mic/build.sh` | **Passed; exit 0**. `test_ring` + `test_driver` (dual-pair isolation) + universal arm64/x86_64 bundle codesign passed. |

`git diff --check` and all local documentation link checks passed.

Doctor reads `importlib.metadata.version("audio-use")`; its missing-package
fallback is `unknown`, not a source-version constant. The local checkout
egg-info and `.venv` editable metadata were refreshed to **0.5.0** and report
**0.5.0** from both the repository root and outside the checkout. The remaining
`0.4.0` references are historical verification/commit records, not runtime constants.

### Historical v0.4.0 hygiene verification snapshot

The v0.4.0 hygiene pass on macOS / Python 3.12 passed **51 agent tests**,
**228 runnable gateway tests**, the explicit Node console regression, Python
compilation, `git diff --check`, and the universal HAL build with both C test
executables. Full gateway discovery found 230 tests; the two socket-binding
cases named above failed with sandbox `PermissionError` before exercising the
server. They remain unverified in this environment.

The audit removed the unused endpoint sequence counter, an obsolete console
defaults variable, and duplicate MCP startup argument initialization. It retained
server wire-constant re-exports, provider hooks, shared schema types, and test
fixtures for compatibility. All local link/image references across both READMEs, root SKILL.md, and
docs/*.md resolved to existing targets. That snapshot predates the later server-URL and installer changes. The current
environment reference includes those URL settings; do not treat the historical
test counts as a fresh run on the current source baseline. The MCP overview
covers all 13 tools.

## 5. Next-phase roadmap

| Workstream | Implementation handoff | Completion evidence |
| --- | --- | --- |
| **TTS / cascaded STT + LLM + TTS** | Implement `tts_pipeline` as `LiveProvider`, including `speak_text()`, bounded streaming queues, resampling to 16 kHz, explicit transcript roles, cancellation, and stale-epoch rejection. Replace the planned registry entry with a runnable factory only when ready. | Unit tests for direct speech, interruption, nudge scopes, queue limits, disconnect/stop cleanup, credential redaction, and endpoint-option validation; audible call verification. |
| **Web Voice Bridge** | Implement `web_chatgpt` / `web_gemini` as authenticated browser audio passthrough into `CallHub` through provider callbacks. Validate exact origins/channel identity; optional DOM transcript sync remains untrusted data. Browser sign-in and permission prompts stay human actions. | Bidirectional 16 kHz audio, interruption/flush/reconnect checks, bounded queues, no exposed cookies/tokens/debug ports, and live browser-to-call evidence. |
| **Windows 11 physical call verification** | Use build 20348+, VB-CABLE, an explicit process PID, Console v2, and the 15-tool MCP workflow. Keep system-loopback fallback off. | Record OS/app versions, input/output routing, caller/AI audibility, echo, barge-in, transcripts, nudge/DTMF, stop/restart, and failures. Update the matrix only after physical results exist. |
| **macOS driver distribution** | Produce signed/notarized universal driver packaging, repeatable installation/removal, and release instructions. | Validate Apple Silicon and Intel hosts, app mic-picker acceptance, permissions, multi-client audio, upgrade/restart behavior, and distribution trust checks. Current local ad-hoc build remains the development path. |

Provider contracts and extension blueprints are in
[PROVIDER-INTERFACE.md](PROVIDER-INTERFACE.md). Keep runnable/planned status and
platform verification claims synchronized across this handoff, both READMEs,
[MCP setup](MCP-SETUP.md), and [SKILL.md](../SKILL.md) as each phase lands.
