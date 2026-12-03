"""Unified engine discovery, plugin creation, and wire compatibility."""

import asyncio
import json
import os
import sys
import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import protocol
from providers import LiveCallbacks, LiveProvider, ProviderCapabilities, ProviderRegistry, ProviderSpec, SessionConfig
from providers.registry import builtin_registry


class Plugin(LiveProvider):
    async def start(self): pass
    async def stop(self): pass
    async def send_audio_16k(self, pcm16): pass
    async def send_text_nudge(self, text): pass


class ProviderRegistryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.registry = builtin_registry()
        self.callbacks = LiveCallbacks(*(AsyncMock() for _ in range(6)))

    def test_protocol_normalizes_bcp47_language_tags_case_insensitively(self):
        for tag, expected in (("zh-CN", "zh"), ("zh-Hans", "zh"), ("zh-TW", "zh"),
                              ("ZH-hAnT-tW", "zh"), ("en-US", "en"), ("EN-gb", "en"),
                              ("ZH", "zh"), ("EN", "en"), ("AUTO", "auto")):
            with self.subTest(tag=tag):
                command = {"cmd": "start", "provider": "openai", "model": "fake", "language": tag}
                protocol.validate_command(command)
                self.assertEqual(command["language"], expected)
        for tag in ("fr-FR", "es", "zh-", "en--US", "en_US", "en-US!", "zh-中文", "auto-US", " en-US", "english"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                protocol.validate_command({"cmd": "start", "provider": "openai", "model": "fake", "language": tag})

    def test_builtin_catalog_defaults_and_capabilities(self):
        self.assertEqual(self.registry.runnable_provider_ids(), ("gemini", "openai", "desktop_voice"))
        self.assertEqual(len(self.registry.list_providers()), 6)
        self.assertEqual(len(self.registry.list_providers(False)), 3)
        gemini = self.registry.get_provider("gemini")
        self.assertIn("gemini-3.1-flash-live-preview", gemini.models)
        self.assertIn("Puck", gemini.voices)
        self.assertEqual(gemini.capabilities.supported_nudge_scopes, ("session",))
        self.assertIn("marin", self.registry.get_provider("openai").voices)
        desktop = self.registry.get_provider("desktop_voice")
        self.assertEqual(desktop.capabilities.supported_nudge_scopes, ("next_turn",))
        self.assertTrue(desktop.capabilities.supports_nudge)
        self.assertTrue(desktop.capabilities.supports_speak_text)
        self.assertTrue(desktop.capabilities.supports_system_prompt)
        self.assertFalse(desktop.option_schema["additionalProperties"])
        self.assertEqual(desktop.option_schema["properties"]["tts_voice"],
                         {"type": "string", "minLength": 1, "maxLength": 128})
        self.assertEqual(desktop.option_schema["properties"]["tts_rate"],
                         {"type": "integer", "minimum": 80, "maximum": 400})
        self.assertFalse(desktop.option_schema["properties"]["speak_prompt"]["default"])
        with self.assertRaises(FrozenInstanceError):
            gemini.capabilities.requires_api_key = False

    def test_discovery_is_json_and_never_exposes_environment_credentials(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "secret-gemini", "OPENAI_API_KEY": "   "}):
            public = self.registry.list_public_providers()
            serialized = json.dumps(public)
            self.assertNotIn("secret-gemini", serialized)
            self.assertNotIn("factory", serialized)
            self.assertEqual(public[0]["status"], "ready")
            self.assertEqual(public[1]["status"], "unconfigured")
            self.assertFalse(public[1]["configured"])
            self.assertTrue(public[1]["available"])
            self.assertEqual(public[2]["status"], "planned")
            self.assertFalse(public[2]["available"])

    def test_reserved_option_contracts(self):
        pipeline = self.registry.get_provider("tts_pipeline")
        self.assertEqual(set(pipeline.option_schema["properties"]), {"tts_backend", "tts_endpoint", "tts_voice_id", "llm_model"})
        self.assertTrue(pipeline.capabilities.supports_speak_text)
        self.assertFalse(pipeline.capabilities.requires_api_key)
        self.assertEqual(pipeline.capabilities.transport, "tts_pipeline")
        for provider_id in ("web_chatgpt", "web_gemini"):
            spec = self.registry.get_provider(provider_id)
            self.assertEqual(spec.capabilities.transport, "browser_bridge")
            self.assertFalse(spec.capabilities.supports_dtmf_tool)
            self.assertEqual(set(spec.option_schema["properties"]), {"bridge_channel", "browser_origin", "dom_transcript_sync"})
        public = self.registry.list_public_providers()
        public[2]["option_schema"]["properties"].clear()
        self.assertEqual(len(pipeline.option_schema["properties"]), 4)

    def test_custom_pipeline_and_web_plugins_replace_reserved_slots(self):
        for provider_id in ("tts_pipeline", "web_chatgpt", "web_gemini"):
            spec = self.registry.get_provider(provider_id)
            self.registry.register_provider(replace(spec, factory=Plugin, available=True, status="ready"))
            cfg = SessionConfig(provider_id, "custom", "my-voice", "prompt", options={"custom": True})
            provider = self.registry.create_provider(cfg, self.callbacks)
            self.assertIsInstance(provider, Plugin)
            self.assertIs(provider.cfg, cfg)
            self.assertIs(provider.cbs, self.callbacks)
            self.assertEqual(provider.api_key, "")
        self.assertEqual(len(self.registry.runnable_provider_ids()), 6)

    def test_dynamic_wire_acceptance_and_planned_rejection(self):
        self.registry.register_provider(ProviderSpec("custom_voice", "Plugin", factory=Plugin))
        with patch.object(protocol, "registry", self.registry):
            protocol.validate_command({"cmd": "start", "provider": "custom_voice", "model": "custom", "options": {"speaker": "42"}})
            for provider_id in ("tts_pipeline", "web_chatgpt", "web_gemini", "missing"):
                with self.subTest(provider=provider_id), self.assertRaises(ValueError):
                    protocol.validate_command({"cmd": "start", "provider": provider_id, "model": "custom"})

    def test_unavailable_provider_never_calls_factory(self):
        factory = AsyncMock()
        self.registry.register_provider(ProviderSpec("offline", "Offline", factory=factory, available=False))
        for provider_id in ("offline", "web_chatgpt", "missing"):
            with self.assertRaises(ValueError):
                self.registry.create_provider(SessionConfig(provider_id, "m", "", ""), self.callbacks)
        factory.assert_not_called()

    def test_registration_rejects_invalid_and_duplicate_ids(self):
        for value in ("", "../escape", "bad id", "A", "x"*65):
            with self.assertRaises(ValueError):
                self.registry.register_provider(ProviderSpec(value, "Bad"))
        with self.assertRaises(ValueError):
            self.registry.register_provider(self.registry.get_provider("gemini"))
        with self.assertRaises(ValueError):
            self.registry.register_provider(ProviderSpec("bad", "Bad", kind="unknown"))

    def test_factory_gets_environment_key_only_at_creation(self):
        spec = ProviderSpec("test", "Test", factory=Plugin, env_key="TEST_VOICE_KEY")
        self.registry.register_provider(spec)
        with patch.dict(os.environ, {"TEST_VOICE_KEY": " key-at-start "}):
            provider = self.registry.create_provider(SessionConfig("test", "m", "", ""), self.callbacks)
        self.assertEqual(provider.api_key, "key-at-start")

    def test_options_are_independent_and_preserved_by_language_lock(self):
        first = SessionConfig("gemini", "m", "", "")
        second = SessionConfig("gemini", "m", "", "")
        first.options["voice"] = "custom"
        self.assertEqual(second.options, {})
        for language in ("zh", "en", "auto"):
            cfg = replace(first, language=language)
            locked = protocol.apply_language_lock(cfg)
            self.assertEqual(locked.options, {"voice": "custom"})
            self.assertEqual(locked.language, language)

    async def test_speak_text_remains_optional(self):
        provider = Plugin("", SessionConfig("test", "m", "", ""), self.callbacks)
        with self.assertRaises(NotImplementedError):
            await provider.speak_text("Hello")
        self.assertEqual(LiveProvider.CAPABILITIES, ProviderCapabilities())

    async def test_callhub_starts_custom_engine_through_shared_registry(self):
        import server
        self.registry.register_provider(ProviderSpec(
            "custom_voice", "Custom Voice", factory=Plugin,
            capabilities=ProviderCapabilities(requires_api_key=False),
        ))
        with patch.dict(os.environ, {"AUDIO_USE_DISABLE_LOGS": "1"}):
            hub = server.CallHub()
        try:
            with patch.object(server, "registry", self.registry):
                await hub.start_session(SessionConfig(
                    "custom_voice", "custom-model", "custom-speaker", "prompt", options={"backend": "local"},
                ), wait_for_answer=False)
            self.assertIsInstance(hub.provider, Plugin)
            self.assertEqual(hub.provider.cfg.options, {"backend": "local"})
            self.assertEqual(hub.registry.active.provider, "custom_voice")
            self.assertEqual(hub.registry.active.state, "ready")
        finally:
            await hub.stop_session()
            tasks = [task for task in (hub._pacer_task, hub._metrics_task) if task]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            hub.telemetry.close()

    def test_option_validation_is_bounded_flat_json(self):
        protocol.validate_options({"null": None, "bool": False, "int": 42, "float": 0.2, "text": "x"})
        for value in (None, [], "x", {"x": {}}, {"x": []}, {"x": float("nan")}, {"x": float("inf")},
                      {"x": 10**1000}, {"x": "x"*2049}, {"": "a"}, {"k"*65: "a"},
                      {str(i): i for i in range(33)}):
            with self.subTest(value=type(value)), self.assertRaises(ValueError):
                protocol.validate_command({"cmd": "start", "provider": "gemini", "model": "m", "options": value})

    def test_nudge_timing_and_scope_validation(self):
        for timing in ("now", "next_turn"):
            for scope in ("session", "next_turn"):
                protocol.validate_command({"cmd": "nudge", "text": "Hello", "timing": timing, "scope": scope})
        for field in ("timing", "scope"):
            for value in (None, [], "invalid", True):
                with self.assertRaises(ValueError):
                    protocol.validate_command({"cmd": "nudge", field: value})
