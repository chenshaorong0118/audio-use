# MCP setup

Audio Use is a cross-platform Audio Runtime and Agent Control Plane. MCP is a
stateless client of the resident gateway; native desktop endpoints are the default
route and the optional USB endpoint is a mobile compatibility path. See the
[v0.5 architecture](ARCHITECTURE-v0.5.md), [desktop walkthrough](QUICKSTART-DESKTOP-AGENT.md)
and [platform evidence](PROJECT-STATUS.md). This documentation alignment does
not change the package version or tool behavior.

## Quick install and client registration

- **macOS / Linux** `curl -fsSL https://raw.githubusercontent.com/audio-use/audio-use/main/install.sh | bash`
- **Windows 11 PowerShell** `irm https://raw.githubusercontent.com/audio-use/audio-use/main/install.ps1 | iex`

From a checkout, use `bash install.sh` or `.\install.ps1`. The scripts use `uv` with Python 3.12 when available and register the detected project clients. Use `bash install.sh --skip-agent` or `.\install.ps1 -SkipAgent` to skip registration, and `bash install.sh --skip-driver` to skip the macOS virtual driver.

With the `.venv` activated, run `audio-use gateway` and open <http://127.0.0.1:8765> to configure and test your voice provider key and optional custom server URL. `audio-use gateway --host 127.0.0.1 --port 8765 --agent-port 8767` shows the available overrides.

```sh
audio-use install-agent --client auto --scope user --dry-run
audio-use install-agent --client codex --scope project
```

`--scope user` is the command default and covers Claude Desktop and Antigravity. Project scope supports Codex, Claude Code, and Grok Build in the current directory. Open that directory as the client's project to load its configuration. Use `--command PATH` to supply the full MCP executable path. Existing configurations get a `.bak` before any change. `--dry-run --json` previews the paths and new content for automation. Use `--transport streamable-http` with a compatible client and start the MCP listener separately.

## Manual installation

From the repository root, choose a convenience extra:

```sh
python -m pip install -e ".[macos]"    # macOS native capture requires Python 3.11+ and macOS 14.2+
python -m pip install -e ".[windows]"  # Windows capture requires Windows 11 build 20348+
```

For MCP alone use `python -m pip install -e ".[mcp]"`. Existing extras remain supported. The macOS AudioUse virtual audio driver and Windows VB-CABLE are separate installations; see [desktop setup](DESKTOP-WECHAT.md).

Start `audio-use gateway` (or `python gateway/server.py` from the checkout), configure your voice provider in the local web UI, and run `audio-use doctor --json`. MCP connects to the gateway at `127.0.0.1:8767` and reads its existing local token file or `AGENT_API_TOKEN`. Keep the token out of client command lines. `audio-use-mcp --transport stdio` is the standalone server. `audio-use mcp --transport stdio` also starts it.

## Register a client

Generate configuration with one of these commands:

```sh
audio-use mcp-config --client codex
audio-use mcp-config --client claude
audio-use mcp-config --client grok
audio-use mcp-config --client antigravity
audio-use mcp-config --client generic
```

The result contains `client`, detected `command`, `args`, `transport`, `config_snippet`, and `notes`. Codex and Grok Build (stdio) also get `cli_command`. Copy the **config_snippet value**, not the entire output envelope. Configuration generation does not modify settings. Set `--command /absolute/path/to/audio-use-mcp` if a desktop client cannot see your virtual environment's PATH; use `--command /absolute/path/to/audio-use` for the legacy executable (the generator adds `mcp`). On Windows, pass the installed `.exe` path.

| Client | Registration |
| --- | --- |
| Codex | Run the returned `cli_command`, or merge the TOML `config_snippet` into `~/.codex/config.toml`. Example: `codex mcp add audio-use -- /absolute/path/to/audio-use-mcp --transport stdio`. See [Codex MCP configuration](https://learn.chatgpt.com/docs/extend/mcp?surface=cli). |
| Claude Desktop | Merge the returned `mcpServers` JSON into `claude_desktop_config.json` (macOS: `~/Library/Application Support/Claude/`; Windows: `%APPDATA%\Claude\`), then restart the app. Use stdio. |
| Claude Code | Merge the same stdio JSON into project `.mcp.json`, or run `claude mcp add --transport stdio audio-use -- /absolute/path/to/audio-use-mcp --transport stdio`. See [Claude MCP setup](https://code.claude.com/docs/en/mcp). |
| Grok Build | Run the returned `cli_command` (`grok mcp add audio-use -- /absolute/path/to/audio-use-mcp --transport stdio`), or merge the TOML `config_snippet` into `.grok/config.toml` or `~/.grok/config.toml`. |
| Antigravity | Open **MCP Servers → Manage MCP Servers → View raw config** and merge the returned JSON into `mcp_config.json`. See [Antigravity MCP configuration](https://antigravity.google/docs/mcp/). |
| Generic | Use the returned `mcpServers` entry in a compatible client's settings. |

A typical stdio snippet is:

```json
{
  "mcpServers": {
    "audio-use": {
      "command": "/absolute/path/to/audio-use-mcp",
      "args": ["--transport", "stdio"]
    }
  }
}
```

For clients supporting Streamable HTTP, run `audio-use-mcp --transport streamable-http --mcp-host 127.0.0.1 --mcp-port 8768` separately and keep it running. Generate the corresponding URL configuration with `audio-use mcp-config --client codex --transport streamable-http` (replace the client as needed). The default URL is `http://127.0.0.1:8768/mcp`; the generator uses `serverUrl` for Antigravity and `url` for the other clients, with `type: "http"` for Claude Code. MCP listener host/port are separate from the fixed gateway address. Use stdio for Claude Desktop. The server accepts only loopback listener addresses and reports startup errors to stderr.

## All 15 tools

| Tool | Purpose |
| --- | --- |
| `audio_doctor` | Diagnose the gateway, provider keys, and local audio setup. |
| `audio_devices` | List endpoints and capabilities. |
| `audio_providers` | Discover engines, availability, capabilities, models, voices, and option schemas. |
| `audio_dial_prepare` | Preview safe dialing guidance or open a supported native URL handler. |
| `audio_desktop_targets` | Find call-app audio processes. |
| `audio_desktop_system_input` | Inspect, borrow (`voice_mic`), or restore the macOS default microphone. |
| `audio_codex_voice` | Inspect, start, or stop same-thread Voice in macOS Codex Desktop via the host gateway. |
| `audio_desktop_start` | Bind desktop capture and AI playback; return an endpoint ID. |
| `audio_desktop_stop` | Release desktop audio streams. |
| `audio_start` | Start an AI session with a dynamic provider ID and optional `options` object. |
| `audio_read` | Read session state and transcript pages. |
| `audio_nudge` | Redirect the AI during a session. |
| `audio_dtmf` | Send keypad tones. |
| `audio_stop` | End AI participation. |
| `audio_call_control` | Send hook actions to endpoints advertising `hardware_hook`. |

## Unified engine discovery

Call `audio_providers`, `audio-use providers --json`, or authenticated `GET /v1/providers` before choosing an engine. OpenAI and Gemini realtime engines are implemented. Reserved `tts_pipeline`, `web_chatgpt`, and `web_gemini` entries advertise future TTS / Web Voice Bridge capabilities and `option_schema`; `available: false` / `status: "planned"` means they cannot run yet. Discovery is not a promise of a runnable engine or an authenticated browser session.

`audio_start(provider="custom_voice", options={"voice_id": "42"})` forwards an engine-specific object when that provider is registered by the gateway. The CLI equivalent is `audio-use start --provider custom_voice --options-json '{"voice_id":"42"}' --json`. `POST /v1/sessions` accepts the same `options` object. Custom IDs pass through without a hardcoded model default; OpenAI and Gemini retain their existing environment/default model behavior. Options must match the selected engine's schema and gateway validation.

## Safe call initiation and WeChat

`audio_dial_prepare(channel, target, launch=False)` and `audio-use dial --channel phone --target '+1 (415) 555-0123' --json` preview setup without launching anything. Supported channels are `phone`, `facetime`, `facetime_audio`, `meeting`, and `wechat`. Phone/FaceTime targets are validated and sanitized (FaceTime also accepts email handles); meetings accept HTTPS URLs only. With `launch=True` / `--launch`, supported channels open `tel:`, `facetime:`, `facetime-audio:`, or `https:` through the OS URL handler using argument vectors, never a shell. Confirm the call/join button once in the native app. Successful launch does not establish call state.

For WeChat, **always keep initiation and acceptance human-in-the-loop**. Even `launch=True` returns `launched: false`, `anti_bot_risk: true`, and manual steps: pre-bind `audio_desktop_start(preset="wechat", playback_device=...)`, start the AI on its endpoint with `wait_for_answer=True` and `gate_mode="auto_smart"`, then have the user click **Voice Call / Accept** for the contact. On macOS use **AudioUse Virtual Sink** for AI playback and **AudioUse Virtual Mic** in WeChat; on Windows use **CABLE Input** and **CABLE Output**. Other platforms receive no playback-device recommendation. WeChat enforces anti-automation risk controls: Audio Use never generates a WeChat automation script, launches its UI, or clicks call controls. The user also hangs up in the app; desktop endpoints do not support hardware hook control.
