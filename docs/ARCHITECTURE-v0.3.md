# Audio Use Architecture v0.3 (Engineering Baseline)

> Historical engineering baseline. [Product architecture v0.5](ARCHITECTURE-v0.5.md)
> defines current positioning and endpoint priorities; the runtime invariants and
> wire-protocol compatibility rules below remain relevant. Package version is unchanged.

> **Positioning:** Cross-platform **Audio Runtime + Agent Control Plane** (the Playwright of live audio) for AI Agents (Claude Code, Codex, Cursor, OpenClaw, Computer/Phone Use).
> **Non-goal:** Not an all-in-one Agent Framework; not SIP, Bluetooth HFP, MCP Tasks (yet), custom macOS HAL plugins, or custom Windows kernel drivers.

---

## 1. Core Invariants (Hard Rules)

1. **Zero regression on verified hardware path:** Never break StickS3 (`bridge48k`) UDP `8766` + WS `8765` (`/ws/device`) or existing Web UI (`:8765`). M1–M3 MUST NOT modify `main/` firmware or UDP `8766` packet formats.
2. **Audio never enters MCP/CLI:** All live PCM loops, Live API WebSockets, pacer buffers, and session state stay inside the long-lived `gateway` process. CLI exit or MCP disconnect never interrupts an active call.
3. **Single-process, dual-port isolation:**
   - **LAN Data Plane & Human UI (`0.0.0.0:8765` + UDP `8766`)**: ESP32 hardware, desktop bridge, human Web UI (`GATEWAY_TOKEN` protects `/ws/device`).
   - **Local Agent Control Plane (`127.0.0.1:8767`, default `GATEWAY_PORT + 2`)**: `/v1/*` HTTP + SSE for CLI/MCP.
   - **Mandatory constraint:** Both `8765` and `127.0.0.1:8767` MUST run in the **same Python process and same `asyncio` event loop** via two `uvicorn.Server` instances sharing in-memory `SessionRegistry` (no second process, no Redis/IPC).
   - **Local security:** Independent `AGENT_API_TOKEN` (auto-generated to a local state file if unset; never printed to logs or `doctor --json`), strict `Host` / `Origin` check against DNS rebinding and browser CSRF.
4. **Honest engineering status only (no `effect_observed`):** Gateway reports only objective engineering states: `accepted` / `forwarded` / `flush_sent` / `flush_completed` / `outcome_unknown`. Whether the model "understood" a nudge is judged by the upper-layer Agent via `audio_read`.
5. **Idempotency & no blind retries:** All mutating calls require `request_id` (same ID + same params → replay original result; same ID + different params → `HTTP 409`). Ambiguous DTMF/HID outcomes return `outcome_unknown` and never auto-retry.
6. **Strict privacy redlines:**
   - Windows process capture failure MUST return `process_capture_unavailable` — **never** silently fall back to system-wide loopback (system loopback requires explicit opt-in flag).
   - Never silently change OS default microphone; any explicit temporary switch must record prior value and restore only if still owned by `audio-use`.
   - No third-party driver binaries (BlackHole / VB-CABLE) in repo.
7. **Compatibility over abstraction purity:** Wrap existing `CallHub`, `LiveProvider`, `EndpointConn`, `UdpAudioProtocol`, `Pacer`, and `CallGateMixin` incrementally; never rewrite working media hot paths for aesthetic symmetry.
8. **Control plane never blocks media loops:** Media queues (low-latency, bounded, drop-stale), session transcript event store (bounded, cursor-readable), and SSE subscriber queues (disconnect slow consumers) MUST remain separate.

---

## 2. Repository Layout (Monorepo, 3 Layers)

```text
audio-use/
├── LICENSE                      # MIT (added in M1)
├── THIRD_PARTY_NOTICES.md       # External-only notice for BlackHole (GPLv3) / VB-CABLE (added in M1)
├── pyproject.toml               # Python package, `audio-use` CLI, optional [mcp] & OS extras (added in M2)
├── SKILL.md                     # Agent SOP & setup guide (added in M3; source of truth)
├── agent/                       # Stateless control-plane clients (M2): cli.py, client.py, mcp_server.py, schemas.py
├── gateway/                     # Long-lived Audio Runtime + Control Plane API
│   ├── server.py                # Existing FastAPI (:8765) + dual-server startup (+ 127.0.0.1:8767)
│   ├── session_registry.py      # M1: Session lifecycle & single active session alignment with CallHub
│   ├── utterance_assembler.py   # M1: Provider-agnostic transcript normalization & cursor store
│   ├── command_queue.py         # M1: Per-session serial queue (stop > interrupt > nudge > dtmf) + idempotency
│   ├── agent_api.py             # M1: FastAPI app for 127.0.0.1:8767 (/v1/* HTTP + SSE)
│   ├── events.py                # M1: Typed event models
│   ├── endpoints/base.py        # M1: Lightweight AudioEndpoint Protocol + capability flags
│   ├── providers/               # Existing Gemini Live & OpenAI Realtime GA adapters
│   ├── desktop_audio_bridge.py  # Existing bridge (M2-Part2: 100-200ms bounded queues + native rate resampling)
│   └── ...                      # Existing protocol.py, udp_transport.py, pacer.py, call_gate.py, telemetry.py
├── docs/                        # Update only docs directly touched by current milestone
└── main/ (+ ESP-IDF root files) # StickS3 ESP32-S3 firmware (untouched in M1-M3; evolved in M4)
```

---

## 3. Core Abstractions & Contracts

### 3.1 `AudioEndpoint` (Protocol + Capabilities)
Lightweight `typing.Protocol` (`endpoint_id`, `capabilities`, `start`, `stop`, `flush(epoch)`).
Capability flags remain orthogonal: `full_duplex`, `capture`, `playback`, `process_isolated`, `hardware_hook`, `dtmf_inband`, `flush_ack`.
In M1, define the protocol and map existing endpoints via thin adapters without rewriting UDP/WS hot paths.

### 3.2 `SessionRegistry` (3 Orthogonal States)
- `state` (AI engine lifecycle): `starting | ready | stopping | stopped | failed`
- `gate_state` (audio gating): `armed | open | closed`
- `remote_call_state` (remote telephony reality): `unknown | ringing | connected | ended`
- **Hard constraint:** `gate_state=open` MUST NEVER automatically imply `remote_call_state=connected`. Keep `unknown` unless backed by verified telemetry.
- Command priority in per-session serial queue: `stop` > `interrupt` > `nudge` > `dtmf` (reads bypass queue). `stop` cancels queued nudges/dtmf, never claims to undo already-emitted physical HID/DTMF actions.
- M1 keeps `CallHub`'s single-active-session semantics behind stable `session_id`s and shared by both Web UI and `/v1/*`.

### 3.3 `UtteranceAssembler` (Provider-Agnostic Transcripts)
Per-session monotonically increasing `seq` (`session_id + seq` uniquely identifies an event):
```json
{
  "seq": 129,
  "type": "transcript",
  "utterance_id": "u_17",
  "role": "caller | assistant | system",
  "revision": 3,
  "text": "...",
  "final": true,
  "timestamp_ms": 1764652800000
}
```
Supports `after_seq` + `limit` + byte-budget pagination (`audio_read`) and SSE (`Last-Event-ID`). Slow SSE clients are disconnected to re-read via cursor without dropping stored transcript events or stalling media.

### 3.4 Whisper Nudge (`timing=now`) & `stream_epoch`
Parameters: `request_id`, `text`, `timing` (`now | next_turn`), `scope` (`next_turn | session`), `ttl_ms`.
When `timing=now`:
1. Increment `stream_epoch` (invalidate stale provider audio frames & queued packets).
2. Cancel active provider response.
3. Clear gateway output buffer & pacer queue; send endpoint flush.
   - **M1 honesty rule:** Without hardware `flush_ack` (arriving in M4), ESP32 reports `flush_sent` (not `flush_completed`). Local/browser queues with direct clear may report `flush_completed`.
4. Reconcile provider context:
   - **OpenAI Realtime:** Track `current_item_id`, `content_index`, and `generated_audio_ms`. Compute `audio_end_ms = clamp(estimated_played_ms, 0, generated_audio_ms)` (marked `estimated` without device ACK; use conservative truncation if unlocatable) before `conversation.item.truncate`. For `scope=next_turn`, merge base system prompt + nudge in `response.create.instructions`.
   - **Gemini Live:** Report actual supported `scope` honestly; never fake single-turn auto-revert.
5. Inject nudge and trigger response.

### 3.5 Local Agent HTTP API (`127.0.0.1:8767`)
All endpoints return fast (never block until call ends):
- `GET /v1/endpoints`
- `POST /v1/sessions` (returns `session_id`, `state="starting"`, `remote_call_state="unknown"`, `next_cursor=0`)
- `GET /v1/sessions/{id}?after_seq=...&limit=...` (returns summary, `events`, `next_cursor`, `has_more`)
- `POST /v1/sessions/{id}/nudges`
- `POST /v1/sessions/{id}/dtmf` (120ms tone / 80ms gap, exclusive output slice; semantic = "waveform emitted to output")
- `POST /v1/sessions/{id}/stop` (stops AI session & flushes audio; distinct from phone hangup)
- `GET /v1/sessions/{id}/events` (SSE with `Last-Event-ID`)
- Optional `POST /v1/endpoints/{id}/call-control` (only for endpoints with `hardware_hook=true`)

---

## 4. Milestones & Delivery Cadence

- **M1 — Gateway Control Plane [DONE: M1-1 `fcc79aa`, M1-2 `f397ada`, M1-3 `bb8aa38`]**
  - `LICENSE` (MIT) + `THIRD_PARTY_NOTICES.md`.
  - `SessionRegistry`, `UtteranceAssembler`, `CommandQueue`, `AudioEndpoint` Protocol, Nudge full-chain flush, single-process dual-port `127.0.0.1:8767` `/v1/*` + SSE.
  - Only update docs directly tied to M1 APIs. All existing 10 gateway test suites + Web UI + simulated disconnect/reconnect tests must pass with zero regression.
- **M2 — Agent Integration & Desktop Bridge [DONE: M2-Part1 `b314c21`, M2-Part2 `70eaf56`]**
  - **M2-Part1:** `pyproject.toml`, `agent/client.py`, `agent/cli.py` (`audio-use` with `--json`), `agent/mcp_server.py` (thin HTTP wrapper, no MCP Tasks yet).
    **★ Demo 1 Trigger Point:** Record external Agent whispering live instructions during a real iPhone WeChat call via StickS3 + MCP/CLI!
  - **M2-Part2:** `gateway/desktop_audio_bridge.py` bounded 100–200ms `queued_ms`/`age_ms` dual-watermark queues + native sample-rate open & stateful resampling.
- **M3 — `doctor --json`, `SKILL.md` & Native Single-Process Desktop Capture [DONE: M3-1 `e50cf8b`, M3-2 `b437b22`, M3-3 `2e9f44e`]**
  - `audio-use doctor --json` with capability flags + `next_actions` (`agent_executable` vs `human_required`) + root `SKILL.md` (source of truth + Agent-specific skill install notes).
  - macOS native single-process capture (`catap`, zero work inside audio callback, reconnect on target restart/wake, all-zero TCC warning).
  - Windows 11 (build >= 20348) native single-process capture via Microsoft official Application Loopback API (`ProcTap` reference only; automated test enforcing `capture_mode == "process" or error.code == "process_capture_unavailable"`).
- **M4 — Hardware Firmware Evolution (Separate Firmware Branch)**
  - UDP header version negotiation with `stream_epoch` + `flush_ack` (backward-compatible).
  - `usb_descriptors.c` `bAssocTerminal` / Mic Feature Unit fix + Android A/B/C build profiles (preserve verified iOS `bridge48k` artifact).
  - `hid_telephony.c` Apple Flash `0x21` (Report ID 3) + single-profile trigger mode.

---

## 5. Execution Protocol (Human/Architect + Codex)

1. Before any code edits in a milestone, Codex runs in **read-only mode** and outputs a **≤ 1-page file-level plan** (files added/modified, unchanged files, compatibility risks, test plan).
2. Architect & user approve the plan.
3. Codex implements **one scoped sub-task at a time** with unit tests; architect audits diffs and verifies CI green before moving on.
