# Unified Voice Engine Interface (v0.4 Phase 1)

`gateway/providers/base.py` defines the engine contract. `providers.registry.registry`
is the shared process registry used by the gateway, console, and authenticated Agent
API. `CallHub.registry` remains the separate session/transcript registry.

## Engine contract

- `SessionConfig(provider, model, voice, system_prompt, language="zh", options={})`
  remains compatible with existing callers. Each instance gets its own options dict;
  language locking preserves it. Options travel through UI `start` and
  `POST /v1/sessions` unchanged. They are a flat JSON object: at most 32 keys
  (1–64 characters), strings up to 2,048 characters, finite numbers with absolute
  value at most 1e15, booleans, or null. Nested objects/arrays are rejected.
- `LiveProvider(api_key, cfg, cbs)` implements `start`, `stop`,
  `send_audio_16k`, and `send_text_nudge`. Audio is mono PCM16, little endian,
  16 kHz in both directions. Providers resample their upstream formats.
- `CAPABILITIES: ProviderCapabilities` declares duplex audio, barge-in, nudge
  support/scopes, direct text speech, DTMF tools, system prompts, credential
  requirements, and transport. Gemini supports session nudges; OpenAI also
  supports next-turn scope. Timing (`now` / `next_turn`) is separate from scope.
- `speak_text(text) -> bool` is optional and raises `NotImplementedError` by
  default. Advertise `supports_speak_text=True` only when implemented. Phase 1
  does not add a public direct-speech command.
- Use callbacks for audio, transcripts/metadata, status, tool calls, and
  disconnects. Honor `AudioStream.stream_epoch`, `begin_output_cut`,
  `cancel_output`, and `reconcile_output` so late audio cannot escape an
  interrupt. Deferred nudges must honor their scope, deadline, and receipts.
  Stop must close transports and cancel owned tasks, timers, and pending work.

## Registry and discovery

`ProviderSpec` holds a stable ID, display name, kind (`realtime_api`,
`tts_pipeline`, or `web_bridge`), factory, environment key name, model/voice
catalogs and defaults, capability declaration, and JSON option schema.
Factories receive `(api_key, cfg, cbs)`; optional-key engines receive `""`.
Credentials are read at creation time and never returned by discovery.

- `register_provider(spec)` adds a plugin. Duplicate runnable IDs are rejected;
  reserved planned slots can be replaced. Explicit `replace=True` is available
  for trusted application composition. Registration is trusted Python code,
  not a network-accessible plugin loader.
- `get_provider(id)` returns its spec; unknown IDs raise `ValueError`.
- `list_providers(include_planned=True)` returns descriptors;
  `.to_public_dict()` produces JSON-safe metadata without factories or keys.
- `list_public_providers()` returns those dictionaries directly.
- `runnable_provider_ids()` includes available factories, independent of key
  configuration. Planned or unavailable engines cannot be instantiated or
  accepted by wire command validation.
- `create_provider(cfg, cbs)` invokes the registered factory.

`GET /api/providers` and bearer-protected `GET /v1/providers` return
`{"providers": [...]}`. Each entry exposes `configured`, `available`, and
`status` (`ready`, `unconfigured`, `planned`). `configured` means credentials
are present or unnecessary, not that a network connection was tested.
Schemas are discovery metadata; plugins must enforce their own allowed options,
value semantics, and endpoint policy after the common flat-object validation.
Do not put secrets in schemas, labels, options, or provider status messages.

## Extension blueprint: TTS / cascaded STT + LLM + TTS

Reserved ID: `tts_pipeline`, transport: `tts_pipeline`. Options:
`tts_backend`, `tts_endpoint`, `tts_voice_id`, `llm_model` (all strings).
Capabilities reserve `supports_speak_text=True`, `requires_api_key=False`.

Implement a `LiveProvider` adapter with bounded ingress/STT queues, streaming
LLM context, and streamed TTS output resampled to 16 kHz. `speak_text` bypasses
STT/LLM and returns whether speech was accepted. Barge-in must cancel synthesis,
clear queued audio, and discard stale epochs. Keep transcript roles and nudge
scope explicit. Validate endpoint schemes and allowed destinations; user options
must never become arbitrary filesystem paths, shell commands, or unrestricted
server-side network requests. Keep backend credentials in server configuration.

Example registration once an adapter actually exists:

```python
from dataclasses import replace
from providers import registry

reserved = registry.get_provider("tts_pipeline")
registry.register_provider(replace(
    reserved, factory=MyPipelineProvider, available=True, status="ready",
    capabilities=MyPipelineProvider.CAPABILITIES,
))
```

## Extension blueprint: Web ChatGPT / Web Gemini Live passthrough

Reserved IDs: `web_chatgpt`, `web_gemini`; transport: `browser_bridge`.
Options: `bridge_channel` (string), `browser_origin` (string),
`dom_transcript_sync` (boolean). API keys are unnecessary for the bridge;
`supports_dtmf_tool=False`. Website subscriptions or usage costs are separate.

Implement an explicit, authenticated local bridge between a user-selected browser
voice session and the provider adapter. Browser input/output audio becomes the
same 16 kHz PCM callbacks and epoch-controlled output used by other engines.
Use bounded queues and supervised disconnect/reconnect handling. Optional DOM
transcript synchronization supplies transcript callbacks only; page text is
untrusted data and cannot authorize tools or change server policy. Validate exact
origins and channel identity; never expose cookies, browser credentials, tokens,
or unrestricted browser debugging ports. Browser sign-in, permission prompts,
and calls in WeChat or similar apps remain human actions. Only advertise system
prompts, nudge scopes, or cancellation once the bridge really supports them.

All three reserved entries remain unavailable in Phase 1. There is no browser
automation, TTS network client, or bypass of app controls in this release.

## Console-only desktop and telemetry boundary

The gateway's `/api/desktop/doctor`, `/targets`, `/start`, and `/stop` require an
actual `127.0.0.1` or `::1` client, exactly one loopback Host, and either no Origin
or the exact same origin. Forwarded client headers are not used by this guard.
These routes share start validation and native endpoint lifecycle with the Agent
API; its bearer authentication stays on the separate loopback listener.

`/ws/ui` keeps existing message types and adds one `telemetry` message per second
while consoles are connected: raw PCM16 `uplink_rms` / `downlink_rms`,
`uplink_fps` / `downlink_fps`, `pacer_queue_ms`, `tx_fail`, `flushes`,
`active_endpoint_id`, and `active_endpoint_type` (`desktop_native`, `desktop`,
`hardware`, or `browser`). Failure/flush counters cover the connected-console
interval; frame rates cover the latest interval. RMS returns to zero after idle.
No additional broadcast task runs without UI clients. UI `init` also carries
active `provider`, `model`, and `voice` metadata, excluding prompt/options.
