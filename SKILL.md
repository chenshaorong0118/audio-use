---
name: audio-use
description: Prepare local call audio, take over a desktop call with Audio Use, read live transcripts, and redirect the AI during the call.
---

# Audio Use

## Preflight

Run `audio-use doctor --json` before the call. From the project checkout, run the applicable `next_actions` commands marked `agent_executable`, rerun doctor, and pause at each applicable `human_required` action so the user can complete it. Examples include installing the optional MCP SDK with `pip install -e ".[mcp]"` and installing BlackHole with `brew install --cask blackhole-2ch` when Homebrew is available. The user approves driver administrator prompts, grants macOS privacy permissions, reboots if requested, and selects the microphone inside the call app. `unknown` indicates that doctor could not establish a result.

Doctor connects directly to `127.0.0.1`. Set `--port` if the Agent API uses a port other than `8767` and `AGENT_API_PORT` is unset.

Use `audio-use devices --json` or `audio_devices` to confirm that the intended gateway endpoint is online. Start the desktop bridge as needed using [Desktop WeChat setup](docs/DESKTOP-WECHAT.md). For AI output on Windows, send gateway audio to **CABLE Input** (playback) and select **CABLE Output** (recording) in the call app. On macOS use the same BlackHole device for AI playback and the app microphone. Keep the caller's audio on a separate path. Prefer the gateway's local token file and keep credentials out of commands and transcripts.

## Run the call

On macOS 14.2+ with Python 3.11+, install native capture with `pip install -e ".[gateway,macos-capture]"`. Include the `desktop` extra for playback. Open the call app, then list candidate processes with `audio-use desktop-targets --preset wechat --json` (also accepts `phone` or `meeting`).

Run `audio-use desktop-start --pid PID --playback-device "BlackHole 2ch" --json`. Select BlackHole as the microphone in the call app. Omit `--playback-device` for capture only. Use the returned endpoint ID with `audio-use start --endpoint ENDPOINT_ID --provider openai --no-wait-for-answer --json` if the call is already connected. After stopping the AI session, release the streams with `audio-use desktop-stop --endpoint ENDPOINT_ID --json`.

On Windows 11, Application Loopback requires build 20348 or newer. Install with `pip install -e ".[gateway,windows-capture]"` and add the `desktop` extra for playback. Open the call app and run `audio-use desktop-targets --preset wechat --json` or use `--preset meeting`. Start capture with `audio-use desktop-start --pid PID --json` and verify `capture_mode` is `process`. For playback, add `--playback-device "CABLE Input"` using the installed output device name, then select **CABLE Output** as the call app's microphone. Bind the AI session to the returned endpoint and release it using the same commands above.

If Windows reports `process_capture_unavailable`, run `audio-use doctor --json` to check the build and `comtypes`, then reopen the app and list its current PID. If a running app exits, the endpoint waits for the same executable and retains the AI session and transcript cursor. Check the endpoint's `capture_error` with `audio-use devices --json`. System loopback requires explicit consent via `--allow-system-loopback` and can capture unrelated audio on the default output. It is considered only at endpoint startup and is reported as `capture_mode: system_loopback`.

1. Use native Computer Use to answer or dial in desktop WeChat or the meeting app. Verify the app's call state in its UI and keep the app microphone routed to the selected virtual input.
2. Start the AI session with `audio_start` or `audio-use start --provider openai --prompt "<call brief>" --json`. Choose a provider with `key_configured` set to `true` in doctor and save the returned `session_id` and `next_cursor`. Check `audio_read` for `ready` and follow the gate state. Use `--no-wait-for-answer` when the call is already connected and the AI should start immediately.
3. Poll `audio_read` with `after_seq` set to the last `next_cursor`, or run `audio-use watch SESSION_ID --after-seq CURSOR --format ndjson` for live subtitles. Continue through `has_more` pages and surface transcript gaps. On SSE reconnect, resume with the most recent transcript event ID.
4. To change direction mid-call, use Whisper Nudge with `audio_nudge` and `timing="now"`, or `audio-use nudge --session SESSION_ID --timing now --text "Ask for the order number" --json`. Use `audio_dtmf` or `audio-use dtmf --session SESSION_ID --digits '12#' --json` when navigating a keypad menu. Check the receipt and listen for independent confirmation where the result matters.
5. End AI participation with `audio_stop` or `audio-use stop --session SESSION_ID --json`. If the call itself should end, use Computer Use to hang up in the app and verify the call ended there.

## Read command receipts

| Status | Meaning |
| --- | --- |
| `accepted` | The command was admitted for processing. Replay the same request ID and parameters to retrieve its receipt without a second execution. |
| `forwarded` | The gateway sent the command onward or emitted the DTMF waveform to the output. |
| `flush_sent` | The flush was sent without a completion acknowledgement. |
| `flush_completed` | The gateway received completion evidence from the endpoint. |
| `outcome_unknown` | The gateway could not establish the operation's outcome. |

Confirm observable effects through the call app or audio. Receipts alone cannot confirm AI compliance, remote DTMF recognition, or the remote call state. The API has no `effect_observed` status.

## Install the skill

Use this root file as the source of truth. Copy or link it to `SKILL.md` in the project-relative directory for your agent, and invoke `audio-use` by name or ask the agent to use this skill for a desktop call. Resolve repository documentation links against the Audio Use checkout.

| Agent | Skill directory |
| --- | --- |
| Claude Code | `.claude/skills/audio-use/` |
| Codex | `.agents/skills/audio-use/` |
| Cursor | `.cursor/skills/audio-use/` |

Install the CLI with `pip install -e .`. For MCP, install `pip install -e ".[mcp]"` and configure the local stdio command `audio-use mcp --transport stdio`. See [Local Agent API](docs/AGENT-API.md) for command parameters and MCP configuration.
