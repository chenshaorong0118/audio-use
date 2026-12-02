# Project status and multi-platform handoff — v0.4.0

This is the engineering handoff for the current `0.4.0` package in
[pyproject.toml](../pyproject.toml). It records implemented behavior, reported
live verification, setup, configuration, and remaining work. The
[v0.3 architecture](ARCHITECTURE-v0.3.md) remains the design baseline; use this
page for current release status and [MCP setup](MCP-SETUP.md) for client wiring.

## 1. Current release and platform verification

v0.4.0 brings **Gateway Visual Console v2** at
<http://127.0.0.1:8765/>, a **Unified Voice Engine Registry**, a turnkey
**`audio-use-mcp` server with 13 tools**, client configuration generation, and
safe dialing preparation. Console v2 includes desktop target/playback selection,
driver diagnostics, engine/model/voice discovery, live transcripts, prompt
presets, Whisper Nudge controls, audio levels, and transport telemetry.

Gemini Live and OpenAI Realtime are runnable engines. `tts_pipeline`,
`web_chatgpt`, and `web_gemini` are reserved registry entries with discovery
metadata and option schemas; they remain `available: false`, `status: planned`.
They are extension contracts, not working TTS or browser voice adapters.

| Platform / path | Implemented and verified | Remaining verification / boundary |
| --- | --- | --- |
| **macOS, Apple Silicon / Intel** | Universal arm64+x86_64 AudioUse Virtual Mic/Sink HAL driver; `catap` per-process capture on macOS 14.2+ / Python 3.11+. Reported live **WeChat 4.2 zero-hardware, zero-echo call**, Console v2, 13 MCP tools, and Codex CLI integration. | The live result covers the tested setup, not every Intel/Apple Silicon model or app version. Universal compilation supports both architectures; installed-driver/app checks remain necessary on each new host. Signed/notarized distribution is pending. |
| **Windows 11, build 20348+** | Official WASAPI Application Loopback using COM activation, VB-CABLE playback routing, CLI/MCP/console integration, and mocked unit tests. Per-process capture failure returns `process_capture_unavailable`; no silent system-loopback fallback. | Ready for a **physical Windows call verification**. Desktop WeChat/meeting audio, interruption, permissions, and recovery must be heard and checked on a Windows machine. Existing StickS3 enumeration/tone results do not verify the native desktop path. |
| **Linux** | Gateway, CLI, MCP, browser microphone test, and StickS3 hardware transport are ready. The gateway can run on Linux while the board is plugged into another host. | No native Linux per-process capture backend is implemented. Use StickS3 for call audio; Linux USB routing/end-to-end results still need a recorded device check. |
| **ESP32-S3 / M5Stack StickS3** | Optional USB-C UAC 2.0 + HID headset adapter for a phone, PC, Mac, or Linux host. Wi-Fi provisioning, UDP audio, and five firmware variants exist. USB-C iPhone cellular/WeChat calls are reported verified with both live providers; macOS and Windows USB enumeration/tone checks are reported verified. | Host call routing varies. Android, Lightning adapters, and Linux physical calls remain to verify. HID delivery is not proof that the handset answered/hung up; mainland WeChat and iOS cellular hang-up limitations remain. |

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
│   ├── endpoints/               Hardware adapters, macOS and Windows native capture
│   ├── static/index.html        Visual Console v2
│   └── tests/                   Python suites plus ui_state_test.js
├── agent/                       Stateless HTTP/SSE client, CLI, doctor, MCP, safe dialer
│   └── tests/                   Client/CLI/doctor/MCP/dialer regression tests
├── drivers/macos-virtual-mic/    Original HAL driver, ring buffer, C tests, build/install
├── main/                        ESP-IDF StickS3 USB audio/HID, Wi-Fi, provisioning, DSP
└── docs/                        Setup, protocol, API, provider extension and handoff docs
```

One gateway process and asyncio loop own `CallHub`, provider connections, PCM,
endpoint lifecycles, session/transcript registries, and command queues. CLI and
MCP are thin clients; disconnecting them does not stop an active call.

| Default address / transport | Role and configuration |
| --- | --- |
| TCP `0.0.0.0:8765` | HTTP console, `/api/*`, `/ws/ui`, and `/ws/device`; `GATEWAY_HOST` / `GATEWAY_PORT`. |
| UDP `8766` | StickS3 20 ms, 16 kHz mono PCM16 audio; always `GATEWAY_PORT + 1`. Hardware WebSocket carries JSON control/status. Desktop bridges retain binary WebSocket audio fallback. |
| HTTP/SSE `127.0.0.1:8767` | Bearer-authenticated Agent `/v1/*` API; `AGENT_API_HOST` / `AGENT_API_PORT`. |
| stdio, or HTTP `127.0.0.1:8768/mcp` | MCP transport. Streamable HTTP is optional and launched separately. |

Desktop native capture feeds caller audio directly into `CallHub`; generated AI
audio returns to the selected playback device. The macOS Sink→Mic driver joins
only the AI playback and app microphone paths. It does not capture a physical
mic or perform acoustic echo cancellation. Keep remote caller playback out of
the sink to avoid feeding the caller back into the call.

## 3. Installation and configuration

### Common prerequisites

Use Python 3.10+ for gateway/CLI/MCP and **Python 3.11+ for macOS native
capture**. Keep the repository checkout: editable installation packages the
`agent` CLI, while the gateway, console, firmware, and driver run from source.
Install Git; install Node.js if running the console regression test. Configure
at least one live provider key before starting an AI session.

Clone once, then follow the appropriate platform block:

```sh
git clone https://github.com/chenshaorong0118/audio-use.git
cd audio-use
```

### macOS: native desktop calls

macOS 14.2+ and Xcode command line tools are required for this route. From the
repository root:

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[macos]"
cp gateway/.env.example gateway/.env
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
Copy-Item gateway/.env.example gateway/.env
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
cp gateway/.env.example gateway/.env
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
for sounddevice playback/legacy bridging, `.[macos-capture]` for pinned
`catap==0.6.1`, and `.[windows-capture]` for `comtypes`. The `macos` / `windows`
convenience extras combine the applicable components. HAL and VB-CABLE drivers
are separate from pip installation. Native desktop playback requires a working
PortAudio/sounddevice installation.

### Optional StickS3 hardware

Use a data-capable USB-C cable. Download a successful CI firmware artifact;
`bridge48k` is the recommended iPhone VoIP path. `bridge` uses 16 kHz USB,
`bridge48k` uses 48 kHz USB, and `tone440`, `loopback`, `loopback48k` provide
offline checks. Gateway/Wi-Fi audio remains 16 kHz PCM16 in 20 ms frames.

Hold the StickS3 PWR/Reset button for about two seconds until the green LED
blinks to enter ROM download mode. Replace the port and image paths below:

```sh
python -m pip install esptool
python -m esptool --chip esp32s3 --port PORT write_flash 0x0 audio-use-sticks3-bridge48k-merged.bin
# Subsequent app-only update, same partition layout, preserving NVS settings:
python -m esptool --chip esp32s3 --port PORT write_flash 0x10000 esp32_uac_call_poc.bin
```

Ports are typically `/dev/cu.usbmodem…` on macOS, `COM5` on Windows, and
`/dev/ttyACM0` on Linux; Linux may require local serial-device permissions.
Reconnect after flashing. Join **AudioUse-Setup**, open <http://192.168.4.1>,
and save Wi-Fi credentials, `ws://GATEWAY_LAN_IP:8765/ws/device`, and optional
`GATEWAY_TOKEN` to NVS. Use the gateway's reachable LAN IP, not `127.0.0.1`.
Allow TCP 8765 **and UDP 8766** on the gateway's trusted LAN interface.
Plug the board into the call host and confirm **AudioUse Headset** routing.

For source development, activate ESP-IDF **v5.4** in its supported shell
(ESP-IDF PowerShell on Windows), then run from the repository root:

```sh
idf.py set-target esp32s3
idf.py menuconfig
idf.py build
idf.py -p PORT flash
```

Keep Wi-Fi credentials out of committed `sdkconfig` and use portal provisioning.
The [CI workflow](../.github/workflows/build.yml) defines the five build variants;
see [macOS flashing](SETUP-MACOS.md) or [Windows flashing](SETUP-WINDOWS.md)
for recovery and image-layout details.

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

The gateway does not share its `.env` automatically with separately launched
CLI/MCP processes. Prefer the generated token file. If setting an explicit
`AGENT_API_TOKEN`, provide the same value privately to gateway and client
environments; do not put it in command arguments, URLs, screenshots, or committed
MCP configuration. CLI model defaults also read the CLI's own environment.

### Turnkey MCP integration and 13 tools

With the gateway running separately, generate a client snippet:

```sh
audio-use doctor --json
audio-use mcp-config --client codex
audio-use mcp-config --client claude
audio-use mcp-config --client cursor
audio-use mcp-config --client antigravity
```

Copy the returned `config_snippet` value into the client settings; the command
only prints configuration. For Codex, the output also includes a runnable
`cli_command`. `claude` supplies JSON for Claude Desktop or Claude Code. Cursor
uses its MCP JSON settings; Antigravity uses the raw MCP server configuration.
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
macOS/Xcode; firmware builds need ESP-IDF v5.4. Python discovery includes mocked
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

### Final hygiene verification snapshot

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
docs/*.md resolved to existing targets. The environment
table covers all 20 example variables and the MCP overview covers all 13 tools.

## 5. Next-phase roadmap

| Workstream | Implementation handoff | Completion evidence |
| --- | --- | --- |
| **TTS / cascaded STT + LLM + TTS** | Implement `tts_pipeline` as `LiveProvider`, including `speak_text()`, bounded streaming queues, resampling to 16 kHz, explicit transcript roles, cancellation, and stale-epoch rejection. Replace the planned registry entry with a runnable factory only when ready. | Unit tests for direct speech, interruption, nudge scopes, queue limits, disconnect/stop cleanup, credential redaction, and endpoint-option validation; audible call verification. |
| **Web Voice Bridge** | Implement `web_chatgpt` / `web_gemini` as authenticated browser audio passthrough into `CallHub` through provider callbacks. Validate exact origins/channel identity; optional DOM transcript sync remains untrusted data. Browser sign-in and permission prompts stay human actions. | Bidirectional 16 kHz audio, interruption/flush/reconnect checks, bounded queues, no exposed cookies/tokens/debug ports, and live browser-to-call evidence. |
| **Windows 11 physical call verification** | Use build 20348+, VB-CABLE, an explicit process PID, Console v2, and the 13-tool MCP workflow. Keep system-loopback fallback off. | Record OS/app versions, input/output routing, caller/AI audibility, echo, barge-in, transcripts, nudge/DTMF, stop/restart, and failures. Update the matrix only after physical results exist. |
| **macOS driver distribution** | Produce signed/notarized universal driver packaging, repeatable installation/removal, and release instructions. | Validate Apple Silicon and Intel hosts, app mic-picker acceptance, permissions, multi-client audio, upgrade/restart behavior, and distribution trust checks. Current local ad-hoc build remains the development path. |

Provider contracts and extension blueprints are in
[PROVIDER-INTERFACE.md](PROVIDER-INTERFACE.md). Keep runnable/planned status and
platform verification claims synchronized across this handoff, both READMEs,
[MCP setup](MCP-SETUP.md), and [SKILL.md](../SKILL.md) as each phase lands.
