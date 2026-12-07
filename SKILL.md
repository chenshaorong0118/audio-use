---
name: audio-use
description: Use the cross-platform Audio Runtime and Agent Control Plane to capture desktop process audio, inject speech, manage live sessions, read transcripts, and redirect the AI.
---

# Audio Use

Audio Use is a cross-platform **Audio Runtime and Agent Control Plane**, the audio
execution layer alongside Computer Use and Browser Use. Prefer native desktop
process capture and virtual microphone injection. StickS3 is an optional USB
Audio Class endpoint, primarily the tested iOS compatibility route; it is not
required for desktop sessions.

Priority: Runtime → CLI/MCP/HTTP/SSE/Skill → desktop native endpoints → virtual
audio → live voice engines → mobile compatibility. The gateway owns PCM,
providers and sessions; stateless agent clients do not own the audio loop.

Evidence: macOS WeChat 4.2 / Phone and tested iPhone USB paths have reported
real-device results. Windows native capture is implemented and CI/unit-tested,
with live calls pending. Android USB routing and Linux physical USB calls remain
unverified; Linux/Android native capture is planned. Do not extrapolate USB tone
tests to native desktop call verification. See [project status](docs/PROJECT-STATUS.md).

## Installation and client registration

From the Audio Use checkout use `bash install.sh` (macOS/Linux) or `.\install.ps1`
(Windows 11); the installers create a Python 3.12 environment and explicitly
register detected project clients. Activate the root `.venv`, run
`audio-use gateway`, then configure/test a voice key and optional server URL at
<http://127.0.0.1:8765>. Do not overwrite an existing gateway/.env.

Standalone `install-agent` defaults to user scope; always specify the intended
scope. Preview with `audio-use install-agent --client codex --scope project --dry-run`,
then apply without `--dry-run`. Existing config gets a .bak. Client detection,
user scope and manual config generation are described in [MCP setup](docs/MCP-SETUP.md).
Driver administrator prompts, permissions and reboot decisions remain user
actions; macOS driver installation restarts CoreAudio, so end calls first.

## Preflight

Run `audio-use doctor --json` before the call. From the project checkout, run the applicable `next_actions` commands marked `agent_executable`, rerun doctor, and pause at each applicable `human_required` action so the user can complete it. Examples include installing the optional MCP SDK with `pip install -e ".[mcp]"`. The user approves driver administrator prompts, grants macOS privacy permissions, reboots if requested, and selects the microphone inside the call app. `unknown` indicates that doctor could not establish a result.

Doctor connects directly to `127.0.0.1`. Set `--port` if the Agent API uses a port other than `8767` and `AGENT_API_PORT` is unset.

Use `audio-use devices --json` or `audio_devices` to confirm that the intended gateway endpoint is online. Start the desktop endpoint as needed using [Desktop WeChat setup](docs/DESKTOP-WECHAT.md). For AI output on Windows, send gateway audio to **CABLE Input** (playback) and select **CABLE Output** (recording) in the call app. On macOS, send AI playback to **AudioUse Virtual Sink** and select **AudioUse Virtual Mic** in the call app. Doctor lists them in `desktop.virtual_devices` with `driver: "audiouse"` and directions `output` / `input`; when both are present, `desktop.routing_hint` describes this route. Keep the caller's audio on a separate path. Prefer the gateway's local token file and keep credentials out of commands and transcripts.

Discover engines with `audio_providers`, `audio-use providers --json`, or authenticated `GET /v1/providers`. Inspect availability, capabilities, and `option_schema`: reserved TTS pipeline / Web Voice Bridge slots remain planned until implemented. Provider IDs are dynamic strings. `audio_start(..., options={...})`, CLI `start --options-json '{"voice_id":"42"}'`, and `POST /v1/sessions` forward an optional engine-specific `options` object; use only options accepted by the selected runnable engine.

## Run the call

On macOS 14.2+ with Python 3.11+, install native capture with `pip install -e ".[gateway,macos-capture]"`. Include the `desktop` extra for playback. Open the call app, then list candidate processes with `audio-use desktop-targets --preset wechat --json` (also accepts `phone` or `meeting`).

For the verified zero-hardware, zero-echo macOS setup, install from the repository root with `(cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh)` (Xcode command line tools required). This builds the universal arm64+x86_64 CoreAudio HAL plugin **AudioUseVirtualAudio.driver**: four USB-transport devices in two independent pairs: **AudioUse Virtual Mic** / **AudioUse Virtual Sink** for calls and **AudioUse Voice Mic** / **AudioUse Voice Sink** for desktop voice apps. Each pair uses a lock-free ring buffer with a mono input and stereo output at 48 kHz. Installation restarts CoreAudio with SIP-compatible `sudo killall coreaudiod`; end active calls first and reopen the call app afterward.

Select AudioUse Virtual Mic inside the call app and send AI playback to AudioUse Virtual Sink. Capture the caller per process, keep the app speaker on its normal output, and send only AI voice to the sink. Leave the system default speaker/microphone unchanged for realtime API providers; the Desktop Voice Bridge workflow below explicitly borrows and restores the default input. The driver does not perform acoustic echo cancellation.

Run `audio-use desktop-start --pid PID --playback-device "AudioUse Virtual Sink" --json` (MCP: `audio_desktop_start` with `playback_device="AudioUse Virtual Sink"`). Select **AudioUse Virtual Mic** as the microphone inside WeChat / Phone / the meeting app. Omit `--playback-device` for capture only. Use the returned endpoint ID with `audio-use start --endpoint ENDPOINT_ID --provider openai --no-wait-for-answer --json` if the call is already connected. After stopping the AI session, release the streams with `audio-use desktop-stop --endpoint ENDPOINT_ID --json`.

Real-device verified for macOS Phone / iPhone Continuity calls (`--preset phone`): capture `avconferenced`. Changing only **System Settings → Sound → Input** is insufficient; explicitly select **AudioUse Virtual Mic** in the app's microphone picker (including **FaceTime → Video → Microphone** where available). During an active macOS Phone call, open the menu-bar orange **Microphone Mode** and switch **Voice Isolation** to **Standard** so Apple's noise suppressor does not mute virtual-mic AI speech after 1–2 seconds.

On Windows 11, Application Loopback requires build 20348 or newer. Install with `pip install -e ".[gateway,windows-capture]"` and add the `desktop` extra for playback. Open the call app and run `audio-use desktop-targets --preset wechat --json` or use `--preset meeting`. Start capture with `audio-use desktop-start --pid PID --json` and verify `capture_mode` is `process`. For playback, add `--playback-device "CABLE Input"` using the installed output device name, then select **CABLE Output** as the call app's microphone. Bind the AI session to the returned endpoint and release it using the same commands above.

If Windows reports `process_capture_unavailable`, run `audio-use doctor --json` to check the build and `comtypes`, then reopen the app and list its current PID. If a running app exits, the endpoint waits for the same executable and retains the AI session and transcript cursor. Check the endpoint's `capture_error` with `audio-use devices --json`. System loopback requires explicit consent via `--allow-system-loopback` and can capture unrelated audio on the default output. It is considered only at endpoint startup and is reported as `capture_mode: system_loopback`.

Audio Use handles real-time capture, AI voice injection, live transcripts, and mid-call Whisper Nudge through CLI/MCP. Desktop endpoints report `hardware_hook: false`; `audio_call_control` cannot dial, accept, or hang up these app calls.

Use `audio_dial_prepare(channel, target, launch=False)` or `audio-use dial --channel phone --target '+14155550123' --json` to preview safe call setup. `launch=True` / `--launch` opens the native handler for phone / FaceTime / HTTPS meetings. On macOS, phone / FaceTime launches spawn a **system-level confirmation banner outside the Phone.app (`com.apple.mobilephone`) accessibility tree**. Pick **ONLY ONE dial path**: use `launch=True` and let the user click that system banner, OR use `launch=False` and click Call in the native app UI. **Never mix handler launch with Phone.app UI dialing, and never use Computer Use to probe `Notification Center` (`com.apple.notificationcenterui`), `FaceTime`, or `Phone` windows looking for that banner.** Repeated launches of the same channel and URI within 60 seconds are suppressed in the same agent process (`launched=False`, `already_launched=True`, `duplicate_launch_suppressed=True`); CLI processes do not share this in-memory guard. Inspect the existing prompt/call instead of retrying or switching paths. **Do not re-dial once `audio_read` shows `gate_state=='open'` or live audio.**

Once a contact's phone number or Apple ID is found, prefer `audio_dial_prepare(channel="facetime_audio", target=..., launch=True)` or `audio_dial_prepare(channel="phone", target=..., launch=True)` over repeatedly clicking Phone.app. On macOS 27, dialing does **not** change the Phone.app or FaceTime main-window AX tree: active calls run in `avconferenced`, `callservicesd`, and `MacInCallService`. Verify dialing/connection with `audio_read` (`diagnostics.call_activity`, `diagnostics.call_endpoint.capture_rms`, `gate_state`) or `audio_desktop_targets(preset="phone")` (`is_running` / `is_outputting`) instead of re-dialing because the window looks unchanged.

WeChat always returns human-in-the-loop guidance with `anti_bot_risk=True` and never launches or clicks its UI, even when launch is requested. Pre-bind `audio_desktop_start` with `preset="wechat"` and the recommended playback device, start the AI session on that endpoint with `wait_for_answer=True` and `gate_mode="auto_smart"`, then ask the user to manually click Voice Call / Accept with the virtual microphone selected. WeChat enforces anti-automation risk controls.

1. For apps with anti-automation risk controls, especially WeChat, have the user manually click dial/accept in the app UI; do not automate WeChat UI clicks. Verify the app's call state in its UI and keep the app microphone routed to the selected virtual input.
2. Start the AI session with `audio_start` or `audio-use start --provider openai --prompt "<call brief>" --json`. Choose a provider with `key_configured` set to `true` in doctor and save the returned `session_id` and `next_cursor`. Check `audio_read` for `ready` and follow the gate state. Use `--no-wait-for-answer` when the call is already connected and the AI should start immediately.
3. Poll `audio_read` with `after_seq` set to the last `next_cursor`, or run `audio-use watch SESSION_ID --after-seq CURSOR --format ndjson` for live subtitles. Continue through `has_more` pages and surface transcript gaps. On SSE reconnect, resume with the most recent transcript event ID.
4. To change direction mid-call, use Whisper Nudge with `audio_nudge` and `timing="now"`, or `audio-use nudge --session SESSION_ID --timing now --text "Ask for the order number" --json`. Use `audio_dtmf` or `audio-use dtmf --session SESSION_ID --digits '12#' --json` when navigating a keypad menu. Check the receipt and listen for independent confirmation where the result matters.
5. End AI participation with `audio_stop` or `audio-use stop --session SESSION_ID --json`. If the call itself should end, have the user hang up in WeChat (or another app with anti-automation controls) and verify it ended in the app UI.

## Desktop Voice Bridge (Codex self-Voice into Phone)

Use `desktop_voice` to bridge a Phone or WeChat call with a local desktop voice app such as ChatGPT/Codex Voice or Doubao. This provider uses the app's audio directly and needs no realtime API key. Spoken briefings and Whisper Nudge use local OS TTS (macOS `say` or Windows System.Speech), with no external API keys; gateway-generated transcripts are unavailable. Install the current macOS HAL driver with both independent pairs: **AudioUse Virtual Sink → AudioUse Virtual Mic** for the call app and **AudioUse Voice Sink → AudioUse Voice Mic** for the desktop voice app.

When `desktop_voice` is requested without naming a specific third-party app, default to **Codex Desktop (ChatGPT)** via `audio_codex_voice` and `target='ChatGPT'`. Never launch, focus, or click third-party desktop voice apps (such as `Doubao.app`) unless the user explicitly named them. If `audio_codex_voice` returns `trusted=false` or fails, stop and report the Accessibility permission gap; never fall back to another desktop app.

`audio_codex_voice` executes on the host gateway through authenticated `POST /v1/desktop/codex-voice`, so MCP clients share the host gateway's macOS Accessibility trust and CoreAudio permission context. Native helpers must not be launched inside sandboxed MCP client subprocesses.

### macOS Codex Desktop: same-thread Voice self-start

Build the native helper once with `./drivers/macos-codex-voice/build.sh` (Xcode command line tools required), and grant the helper Accessibility access in macOS System Settings. Use `audio_codex_voice(action='status')` to inspect trust, window, and Voice state. For a self-start from the current Codex text thread, follow these exact four steps:

1. Bind the call-side endpoint with `audio_desktop_start(preset='phone', playback_device='AudioUse Virtual Sink')` and retain `endpoint_id`. Select **AudioUse Virtual Mic** inside the call app (on macOS FaceTime/Phone, set **FaceTime → Video → Microphone → AudioUse Virtual Mic** and switch the menu-bar orange **Microphone Mode** to **Standard** instead of Voice Isolation so remote parties hear AI speech clearly). For WeChat use `preset='wechat'`; the user starts/accepts its call manually.
2. Reserve the bridge with `audio_start(provider='desktop_voice', endpoint_id=endpoint_id, wait_for_answer=True, ai_speak_first=True, gate_mode='auto_smart', options={'target': 'ChatGPT', 'playback_device': 'AudioUse Voice Sink', 'mute_capture': True, 'wait_for_target_s': 15})` and retain `session_id` (omit `wait_for_answer` / `ai_speak_first` only if the call is already answered and connected). Passing `ai_speak_first=True` with `wait_for_answer=True` makes the gateway automatically inject a local-TTS connection cue into **AudioUse Voice Sink** the moment the call answers, so Codex Voice immediately knows the call is live instead of continuing the prior text conversation. Default `target` to `ChatGPT`; if discovery identifies a different installed Codex audio-process name, use that name.
3. Schedule `audio_codex_voice(action='start', thread_id=CURRENT_THREAD_UUID, detach=True)`. Supply the actual current thread UUID. The helper opens `codex://threads/<UUID>`, waits for the composer to become idle, focuses Codex, borrows **AudioUse Voice Mic** only when the start button is ready, and clicks it. No microphone is borrowed while the text turn is running or on timeout.
4. **End the current text turn immediately.** Do not keep polling or making tool calls in that turn: the composer must return to idle before its start button appears. Voice then starts in the existing thread and inherits its context.

**Fast-path latency rule**: To connect within seconds instead of minutes, do **not** read repo READMEs/docs/source files once this skill is loaded, and minimize Computer Use calls. As soon as you have the phone number or Apple ID, run `audio_desktop_start(...)` and `audio_dial_prepare(channel='facetime_audio'|'phone', target=..., launch=True)` together in one batch, then immediately call `audio_start(provider='desktop_voice', ...)` and `audio_codex_voice(action='start', thread_id=..., detach=True)` and end the turn. Never call `audio_dial_prepare(..., launch=False)` only to click Phone.app via CUA, and never run extra CUA checks on `InCallService`, `Phone`, `Notification Center`, or screenshots before `audio_codex_voice(action='start')` — let Voice arm while the call rings.

Hang up with `audio_codex_voice(action='stop')`, then `audio_stop(session_id=session_id)`, and release the endpoint with `audio_desktop_stop(endpoint_id=endpoint_id)`. The stop helper restores the physical microphone even if Voice is already idle. Inspect `verified_active`, `verified_idle`, and `mic_restored` on synchronous results; `status='scheduled'` only confirms that the background helper was spawned. `audio_codex_voice(action='start', detach=False)` is suitable when another controller owns the idle target thread.

**As soon as Voice ends**, including upon `transcript_tail_flush` or a user-ended realtime session, immediately run `audio_stop(session_id)`, `audio_desktop_stop(endpoint_id)`, and `audio_desktop_system_input(mode="restore")`. Always perform all three cleanup steps so neither sessions nor the borrowed **AudioUse Voice Mic** leak. If the remote party cannot hear AI speech, check `audio_read`: `diagnostics.provider_bridge.targets` and `diagnostics.provider_bridge.capture_rms` show the tapped Voice processes and captured level; `diagnostics.downlink_rms` shows the level sent toward the call.

Never use **Ctrl+Shift+V to start same-thread Voice**: it always creates a new Voice thread. The helper uses that shortcut only to hang up after confirming an active Voice stop button. `codex://threads/<UUID>?prompt=...` only prefills text; it does not submit it or start Voice. See [source findings and live verification](docs/VOICE-SESSION-AUTOMATION.md#6-macos-codex-desktop-同线程-voice-自启动).

CLI: `audio-use codex-voice status --json`, `audio-use codex-voice start --thread-id UUID --timeout-s 15 --json`, and `audio-use codex-voice stop --json` all use the host gateway by default. `--local` runs the helper directly for debugging without gateway dispatch. Start detaches and borrows the mic by default; `--no-detach`, `--no-borrow-mic`, and `--no-restore-mic` opt out. The gateway passes its configured credential to the helper only through `AUDIO_USE_AGENT_TOKEN`, never argv or logs. The helper accepts only an HTTP loopback gateway and refuses redirects.

### Other desktop voice apps

Use this workflow only when the user explicitly named the third-party app.

1. Select **AudioUse Virtual Mic** in Phone/WeChat and bind the call-side endpoint with `audio_desktop_start(preset='phone', playback_device='AudioUse Virtual Sink')` (use `preset='wechat'` for WeChat). Retain its `endpoint_id`. Follow the single-path dialing rule for Phone; the user manually starts/accepts WeChat calls.
2. Inspect the default microphone with `audio_desktop_system_input()` and borrow it with `audio_desktop_system_input(mode='voice_mic')`. Apps without a microphone picker, including ChatGPT/Codex Voice or Doubao, will use **AudioUse Voice Mic**. Then activate Voice in that desktop app so its audio process becomes active.
3. Start `audio_start(provider='desktop_voice', endpoint_id=endpoint_id, options={'target': 'ChatGPT', 'playback_device': 'AudioUse Voice Sink', 'mute_capture': True, 'wait_for_target_s': 8})`. Set `target` to the actual application name (for example `Codex` or `Doubao`) when appropriate. The gateway retries missing audio-process discovery every 0.25 seconds for up to `wait_for_target_s` (0–15 seconds, default 0). Caller audio feeds Voice Sink/Voice Mic; the app's captured response feeds Virtual Sink/Virtual Mic into the call. `mute_capture=True` mutes the captured voice-app output on macOS. Use `wait_for_answer=True` if arming before the call connects; the bridge defaults to immediate audio routing.
4. Check session state with `audio_read`. End the bridge using `audio_stop(session_id)`; provider stop automatically calls `restore_if_borrowed()`. Explicitly call `audio_desktop_system_input(mode='restore')` afterward to ensure the physical microphone is restored, including if startup failed. Release the call-side streams with `audio_desktop_stop(endpoint_id)` and end the native call as needed.

CLI equivalents are `audio-use desktop-system-input --mode status|voice_mic|restore --json` and `audio-use start --provider desktop_voice --endpoint ENDPOINT_ID --options-json '{"target":"ChatGPT","playback_device":"AudioUse Voice Sink","mute_capture":true,"wait_for_target_s":8}' --json`. The authenticated loopback Agent API exposes `GET /v1/desktop/system-input` for status and `POST /v1/desktop/system-input` with exactly `{"mode":"voice_mic"}` or `{"mode":"restore"}`.

To brief the voice app **before dialing**, start with `audio_start(provider='desktop_voice', endpoint_id=endpoint_id, prompt='You will help with a phone call. Ask for the order number, then wait for the caller.', wait_for_answer=True, gate_mode='auto_smart', options={'target': 'ChatGPT', 'playback_device': 'AudioUse Voice Sink', 'mute_capture': True, 'speak_prompt': True})`. `prompt` maps to `system_prompt` in `POST /v1/sessions`; it is spoken only with `options.speak_prompt=true`. The bridge starts quickly and synthesizes the brief in the background. While the gate is armed, the voice app hears the brief and its captured reply is withheld from the phone. Let that reply finish before dialing; `gate_mode='auto_smart'` opens the gate when caller audio indicates an answer. Always pass `wait_for_answer=True` for pre-dial briefing: desktop bridges otherwise default to `False` (immediate routing).

To brief an already-started bridge or redirect it mid-call, use `audio_nudge(session_id, text='Ask for the order number', timing='now', scope='next_turn')`, or `audio-use nudge --session SESSION_ID --timing now --scope next_turn --text 'Ask for the order number' --json`. This speaks the text into the configured provider playback device, for example **AudioUse Voice Sink**, which feeds the desktop app's microphone. Only `scope='next_turn'` is supported; persistent session instructions are unavailable. `timing='next_turn'` delivers the next microphone utterance as soon as the bridge is running because desktop apps expose no reliable turn-boundary events. A new nudge preempts and flushes the previous spoken injection. Caller uplink audio is dropped during synthesis and speech, then automatically resumes after 200 ms of trailing silence. During a live call the desktop app's response follows normal routing to the caller.

Keep each brief/nudge to 1–1000 characters. Optional `options.tts_voice` selects an installed local voice (1–128 characters) and `options.tts_rate` sets 80–400 words/minute (an approximation on Windows). Speech is paced in 20 ms PCM frames to avoid overflowing the native playback queue. A receipt confirms admission or injection start, not completed playback or voice-app compliance; OS synthesis failures are logged and leave the session running.

## Optional USB / mobile endpoint

Use `audio-use devices --json` to discover the actual USB endpoint and its
capabilities; choose its returned ID for `start --endpoint`. A gateway host is
still required. Firmware downloads, five variants, flashing, SoftAP, LAN ports
and retained test evidence are maintained in the standalone [audio-use-esp32 repository](https://github.com/audio-use/audio-use-esp32).
Do not flash firmware or change phone routing merely because this Skill is
available. A USB endpoint or HID receipt does not prove a remote call connected
or hung up; iOS cellular/mainland WeChat hang-up remains unestablished.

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
| Grok Build | `.grok/skills/audio-use/` |

Install the CLI with `pip install -e .`. For MCP, install `pip install -e ".[mcp]"` (or the `macos` / `windows` convenience extra) and configure `audio-use-mcp --transport stdio`; the existing `audio-use mcp` command remains supported. Generate client configuration with `audio-use mcp-config --client codex` (also `claude`, `grok`, `antigravity`, or `generic`). The 15 registered tools are `audio_doctor`, `audio_devices`, `audio_providers`, `audio_dial_prepare`, `audio_desktop_targets`, `audio_desktop_system_input`, `audio_codex_voice`, `audio_desktop_start`, `audio_desktop_stop`, `audio_start`, `audio_read`, `audio_nudge`, `audio_dtmf`, `audio_stop`, and `audio_call_control`. `audio_read` returns session status and transcripts; there are no separate `audio_status` or `audio_transcript` tools. See [MCP setup](docs/MCP-SETUP.md) and [Local Agent API](docs/AGENT-API.md).
