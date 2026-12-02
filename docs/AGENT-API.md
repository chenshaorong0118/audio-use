# Local Agent API

Run `python gateway/server.py` to start the LAN UI and the Agent API in one process. Agent HTTP defaults to `http://127.0.0.1:8767` (`GATEWAY_PORT + 2` unless `AGENT_API_PORT` is set). Use `Authorization: Bearer <token>` on every request. If `AGENT_API_TOKEN` is blank, the gateway creates or reuses `~/.audio-use/agent_token` on Unix or `%LOCALAPPDATA%\audio-use\agent_token` on Windows. Keep the token out of URLs. The exact `Host` must be `127.0.0.1:<port>`, `localhost:<port>` or `[::1]:<port>`. CLI requests can omit `Origin`. Browsers must send the exact HTTP origin for the request host if an `Origin` header is present.

| Method and path | Parameters and result |
| --- | --- |
| `GET /v1/endpoints` | Online endpoints, per-endpoint capability flags and `active_endpoint_id`. |
| `POST /v1/sessions` | `provider` (`gemini` or `openai`), `model`, optional `voice`, `system_prompt`, `language`, `wait_for_answer`, `ai_speak_first` and `gate_mode`. Returns `202` with a `session_id`, `state=starting`, the initial `gate_state`, `remote_call_state=unknown` and `next_cursor=0`. A competing active or pending start returns `409`. |
| `GET /v1/sessions/{id}` | `after_seq=0`, `limit=50`, `byte_budget=32768`. Returns session state, provider and model, `provider_sleeping`, transcript events, `next_cursor`, `has_more`, `gap_detected` and `text_truncated`. Advance by `next_cursor`. If text is shortened or the budget prevents advancement, reread the original cursor with a larger budget. |
| `POST /v1/sessions/{id}/nudges` | `text`, optional `timing` (`now` by default or `next_turn`), `scope` (`next_turn` or `session`), and `ttl_ms` (default 10000). Gemini supports `session`. Unsupported provider scopes return `422` with `supported_scopes`. |
| `POST /v1/sessions/{id}/dtmf` | `digits`. A `forwarded` receipt means the waveform was emitted to the output. |
| `POST /v1/sessions/{id}/stop` | Stops the AI session and flushes audio. Use hardware call control separately for a phone hook action. |
| `POST /v1/endpoints/{id}/call-control` | `action` (`answer`, `hangup`, `center`, `drop`, `pulse`, `mute`). Requires `hardware_hook`, otherwise returns `422`. |
| `GET /v1/sessions/{id}/events` | Authenticated `text/event-stream`. Send `Last-Event-ID` or `?after_seq=` to resume. |

Every POST takes a JSON body with a `request_id`. Replay the same request ID and parameters to recover the original receipt. Reusing an admitted ID with different parameters returns `409`. IDs are scoped to session creation, an individual session's commands, or an endpoint's hook actions. Receipts are held in memory. If a session command is still running after one second, the API returns `202 accepted`. Replay that ID to retrieve its final receipt without repeating the action. Unknown session IDs return `404`.

SSE sends retained events first and then live transcript updates. Each transcript's SSE `id` is its session-local `seq`. Use the last processed ID after a disconnect. A `gap` event gives `first_available_seq` when old history has expired. The stream sends `: keepalive` during idle periods and disconnects stalled consumers. Reconnect or read the retained events over HTTP with the same cursor.

Receipts describe observable gateway actions (`accepted`, `forwarded`, `flush_sent`, `flush_completed`, `outcome_unknown`). They do not establish model understanding, handset receipt of DTMF, or handset execution of a hook. `gate_state` describes local audio gating. `remote_call_state` stays `unknown` without independent telephony evidence.
