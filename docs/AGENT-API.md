# Local Agent API

Run `python gateway/server.py` to start the LAN UI and the Agent API in one process. Agent HTTP defaults to `http://127.0.0.1:8767` (`GATEWAY_PORT + 2` unless `AGENT_API_PORT` is set). Use `Authorization: Bearer <token>` on every request. If `AGENT_API_TOKEN` is blank, the gateway creates or reuses `~/.audio-use/agent_token` on Unix or `%LOCALAPPDATA%\audio-use\agent_token` on Windows. Keep the token out of URLs. The exact `Host` must be `127.0.0.1:<port>`, `localhost:<port>` or `[::1]:<port>`. CLI requests can omit `Origin`. Browsers must send the exact HTTP origin for the request host if an `Origin` header is present.

| Method and path | Parameters and result |
| --- | --- |
| `GET /v1/endpoints` | Online endpoints, per-endpoint capability flags and `active_endpoint_id`. |
| `GET /v1/providers` | Registered engines, including runnable realtime providers and reserved TTS / Web Voice Bridge slots. Each entry includes `id`, `kind`, models, voices, `available`, `configured`, `status`, capabilities, and `option_schema`. Planned entries cannot run yet. |
| `POST /v1/sessions` | Dynamic `provider` ID (currently runnable: `gemini`, `openai`), `model`, optional `voice`, `system_prompt`, `language`, `wait_for_answer`, `ai_speak_first`, `gate_mode`, `endpoint_id`, and engine-specific `options` object. Returns `202` with a `session_id`, `state=starting`, the initial `gate_state`, `remote_call_state=unknown` and `next_cursor=0`. A competing active or pending start returns `409`. |
| `GET /v1/sessions/{id}` | `after_seq=0`, `limit=50`, `byte_budget=32768`. Returns session state, provider and model, `provider_sleeping`, transcript events, `next_cursor`, `has_more`, `gap_detected` and `text_truncated`. Advance by `next_cursor`. If text is shortened or the budget prevents advancement, reread the original cursor with a larger budget. |
| `POST /v1/sessions/{id}/nudges` | `text`, optional `timing` (`now` by default or `next_turn`), `scope` (`next_turn` or `session`), and `ttl_ms` (default 10000). Gemini supports `session`. Unsupported provider scopes return `422` with `supported_scopes`. |
| `POST /v1/sessions/{id}/dtmf` | `digits`. A `forwarded` receipt means the waveform was emitted to the output. |
| `POST /v1/sessions/{id}/stop` | Stops the AI session and flushes audio. Use hardware call control separately for a phone hook action. |
| `POST /v1/endpoints/{id}/call-control` | `action` (`answer`, `hangup`, `center`, `drop`, `pulse`, `mute`). Requires `hardware_hook`, otherwise returns `422`. |
| `GET /v1/sessions/{id}/events` | Authenticated `text/event-stream`. Send `Last-Event-ID` or `?after_seq=` to resume. |

Every POST takes a JSON body with a `request_id`. Replay the same request ID and parameters to recover the original receipt. Reusing an admitted ID with different parameters returns `409`. IDs are scoped to session creation, an individual session's commands, or an endpoint's hook actions. Receipts are held in memory. If a session command is still running after one second, the API returns `202 accepted`. Replay that ID to retrieve its final receipt without repeating the action. Unknown session IDs return `404`.

SSE sends retained events first and then live transcript updates. Each transcript's SSE `id` is its session-local `seq`. Use the last processed ID after a disconnect. A `gap` event gives `first_available_seq` when old history has expired. The stream sends `: keepalive` during idle periods and disconnects stalled consumers. Reconnect or read the retained events over HTTP with the same cursor.

Receipts describe observable gateway actions (`accepted`, `forwarded`, `flush_sent`, `flush_completed`, `outcome_unknown`). They do not establish model understanding, handset receipt of DTMF, or handset execution of a hook. `gate_state` describes local audio gating. `remote_call_state` stays `unknown` without independent telephony evidence.

## CLI

Install from the repository root with `pip install -e .`, then start the gateway and run:

```sh
audio-use devices --json
audio-use providers --json
audio-use start --provider openai --prompt "Wait for my instructions." --json
audio-use read --session SESSION_ID --after-seq 0 --json
audio-use watch SESSION_ID --after-seq 0 --format ndjson
audio-use nudge --session SESSION_ID --text "Ask for the order number." --request-id nudge-1 --json
audio-use dtmf --session SESSION_ID --digits "12#" --json
audio-use stop --session SESSION_ID --json
audio-use call-control --endpoint ENDPOINT_ID --action hangup --json
```

Substitute the IDs returned by `start` and `devices`. The CLI uses `AGENT_API_HOST` and `AGENT_API_PORT` with defaults of `127.0.0.1:8767`. Use `--host`, `--port` and `--token` to override the corresponding environment variables. The token file fallback is read-only. Prefer the state file or `AGENT_API_TOKEN` to keep credentials out of shell history and command lines.

When `--model` is omitted, the client reads `OPENAI_REALTIME_MODEL` or `GEMINI_LIVE_MODEL` from its own environment. The respective defaults are `gpt-realtime-2.1` and `gemini-3.8-live`. For call control, `toggle` sends the gateway's `pulse` action and the receipt reports `pulse`.

`start --provider` accepts any non-empty provider ID; custom providers must be registered by the gateway. Unknown IDs have no client model default: an explicit `--model` is passed through, otherwise model selection is left to the gateway. `--options-json '{"voice_id":"42"}'` must parse as a JSON object and is sent as `options`; consult discovery's `option_schema` and availability before starting. Python clients expose `await client.providers()` and `await client.start(provider, options={...})`.

`audio-use dial --channel phone --target '+14155550123' --json` previews a sanitized native URI. Channels are `phone`, `facetime`, `facetime_audio`, `meeting` (HTTPS only), and `wechat`. Add `--launch` to open a native URL handler, then confirm the call/join button once. WeChat always returns manual steps, `automation_mode: "human_in_the_loop"`, `anti_bot_risk: true`, and `launched: false`, even with `--launch`; WeChat enforces anti-automation risk controls. Pre-bind desktop audio, start the AI with `wait_for_answer=True` / `gate_mode="auto_smart"`, and have the user manually click Voice Call / Accept with the virtual microphone selected. No WeChat UI scripts or automated clicks are generated.

`--json` emits one JSON object per command and exits nonzero for errors. A write generates a request ID unless supplied. The response includes that ID, as does an HTTP, timeout, or transport error after dispatch. Replay the same ID and parameters to retrieve the gateway receipt. The client sends writes once per invocation.

`watch` emits one object per SSE event with `id`, `event`, and `data`. The cursor is the last emitted transcript ID. A `gap` object has a null `id` and reports the first retained sequence in `data.first_available_seq`. The client reconnects after a disconnect using `Last-Event-ID` and skips transcripts already emitted. Press Ctrl+C to stop watching.

## MCP

Install the official SDK extra with `pip install -e ".[mcp]"` and start the gateway at `127.0.0.1:8767`. MCP forwards requests to that address and uses the same token sources as the CLI.

Use `audio-use mcp-config --client codex` (or `claude`, `grok`, `antigravity`, `generic`) to generate a ready-to-use snippet and notes. It detects `audio-use-mcp`, falling back to `audio-use mcp`; `--command` overrides the executable and `--transport` selects stdio or Streamable HTTP. See [turnkey MCP setup](MCP-SETUP.md). For a stdio client, configure the executable and arguments in its MCP settings. Use an absolute executable path if it is outside the application's PATH.

```json
{
  "mcpServers": {
    "audio-use": {
      "command": "audio-use-mcp",
      "args": ["--transport", "stdio"]
    }
  }
}
```

For a local client that supports Streamable HTTP, run the following and configure its server URL as `http://127.0.0.1:8768/mcp`.

```sh
audio-use-mcp --transport streamable-http --mcp-host 127.0.0.1 --mcp-port 8768
```

The 15 tools are `audio_devices`, `audio_doctor`, `audio_providers`, `audio_dial_prepare`, `audio_desktop_targets`, `audio_desktop_system_input`, `audio_codex_voice`, `audio_desktop_start`, `audio_desktop_stop`, `audio_start`, `audio_read`, `audio_nudge`, `audio_dtmf`, `audio_stop`, and `audio_call_control`. They return gateway data, local setup/dialing guidance, or a structured error. `audio_providers` is read-only discovery; `audio_start` accepts a dynamic provider string and optional `options` object. `audio_dial_prepare(channel, target, launch=False)` previews safe URIs/steps; `launch=True` opens the native URL handler, while WeChat always stays human-in-the-loop. Use `audio_doctor` to check the local setup and `audio_desktop_targets` to find a process. `audio_desktop_system_input` inspects/borrows/restores the macOS default microphone, and `audio_codex_voice` controls same-thread Voice in macOS Codex Desktop via the host gateway. `audio_desktop_start` creates a desktop endpoint; pass its `endpoint_id` to `audio_start` to select it for an AI session. Its `allow_system_loopback` parameter defaults to `False` and is a Windows-only opt-in to system-wide audio capture. `audio_desktop_stop` releases the desktop endpoint's audio streams. The legacy `audio-use mcp` entry point remains supported.

Use `audio_read` to check session state and transcript progress. `audio_stop` ends the AI session. To hang up the phone, use `audio_call_control` with `action: "hangup"` on an endpoint that advertises `hardware_hook`.
