import io
import json
import logging
import os
import stat
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["AUDIO_USE_DISABLE_LOGS"] = "1"

from providers.gemini_live import GEMINI_WS_PATH, resolve_gemini_live_url
from providers.openai_realtime import resolve_openai_realtime_url
from settings_store import ENGINES, load_gateway_env, registry

PATH = "/api/console/settings"
SECRET = "sentinel-key-v05"
ENVIRONMENT = {
    name: "" for engine in ENGINES.values() for name in (engine.key, engine.url, engine.base)
}


class RealtimeUrlTests(unittest.TestCase):
    def test_normalization_precedence_and_explicit_official(self):
        with patch.dict(os.environ, {**ENVIRONMENT, "OPENAI_BASE_URL": "https://proxy.example/v1",
                                     "GEMINI_BASE_URL": "https://proxy.example"}):
            self.assertEqual(resolve_openai_realtime_url(), "wss://proxy.example/v1/realtime")
            self.assertEqual(resolve_openai_realtime_url("https://proxy.example"), "wss://proxy.example/v1/realtime")
            self.assertEqual(resolve_gemini_live_url(), "wss://proxy.example" + GEMINI_WS_PATH)
            with patch.dict(os.environ, {"OPENAI_REALTIME_URL": "wss://second.example/custom",
                                         "GEMINI_LIVE_URL": "wss://second.example/custom"}):
                self.assertEqual(resolve_openai_realtime_url(), "wss://second.example/custom")
                self.assertEqual(resolve_gemini_live_url(), "wss://second.example/custom")
                self.assertEqual(resolve_openai_realtime_url(""), "wss://api.openai.com/v1/realtime")
                self.assertEqual(resolve_gemini_live_url(""), "wss://generativelanguage.googleapis.com" + GEMINI_WS_PATH)

    def test_plaintext_is_loopback_only_and_unsafe_input_is_rejected(self):
        for resolver, path in ((resolve_openai_realtime_url, "/v1/realtime"),
                               (resolve_gemini_live_url, GEMINI_WS_PATH)):
            for host in ("localhost", "127.0.0.1", "[::1]"):
                with self.subTest(resolver=resolver.__name__, host=host):
                    self.assertEqual(resolver(f"ws://{host}:8080/custom"), f"ws://{host}:8080/custom")
                    self.assertEqual(resolver(f"http://{host}:8080"), f"ws://{host}:8080" + path)
            for url in ("ws://proxy.example", "http://proxy.example", "ws://127.0.0.2",
                        "ws://localhost.example", "wss://user:pass@proxy.example", "ftp://localhost",
                        "https://proxy.example\n", "ws://[::1]bad", "https://proxy.example:99999",
                        "https://proxy.example/a%0ab", "wss://proxy.example\\bad", "wss://proxy.example/#"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    resolver(url)


class SettingsApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import server

        self.server = server
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[2])
        self.addCleanup(temporary.cleanup)
        self.env = Path(temporary.name) / ".env"
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch.object(server, "ENV_PATH", self.env))
        patches.enter_context(patch.object(registry, "_specs", registry._specs.copy()))
        patches.enter_context(patch.dict(os.environ, ENVIRONMENT))
        self.client = self.client_for()
        self.addAsyncCleanup(self.client.aclose)

    def client_for(self, peer="127.0.0.1", host="127.0.0.1"):
        return httpx.AsyncClient(base_url=f"http://{host}:8765",
                                 transport=httpx.ASGITransport(app=self.server.app, client=(peer, 50000)))

    async def test_guard_checks_peer_host_and_exact_origin_before_validation(self):
        for peer, host, headers in (
            ("192.168.1.20", "127.0.0.1", {"X-Forwarded-For": "127.0.0.1"}),
            ("127.0.0.1", "lan.example", {}),
            ("127.0.0.1", "127.0.0.1", {"Origin": "null"}),
            ("127.0.0.1", "127.0.0.1", {"Origin": "http://localhost:8765"}),
            ("127.0.0.1", "127.0.0.1", {"Origin": "http://127.0.0.1:9999"}),
        ):
            async with self.client_for(peer, host) as client:
                for method, path in (("GET", PATH), ("POST", PATH), ("POST", PATH + "/test")):
                    with self.subTest(peer=peer, host=host, headers=headers, path=path):
                        response = await client.request(method, path, content=SECRET, headers=headers)
                        self.assertEqual(response.status_code, 403)
                        self.assertNotIn(SECRET, response.text)
        self.assertFalse(self.env.exists())
        async with self.client_for("::1", "[::1]") as ipv6:
            response = await ipv6.get(PATH, headers={"Origin": "http://[::1]:8765"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_atomic_save_preserves_other_settings_and_updates_live_defaults(self):
        from agent_api import create_agent_app

        original = b"# existing comment\r\nEXTRA='keep # this'\r\n\r\nGEMINI_API_KEY= # inline note\r\n"
        self.env.write_bytes(original)
        sentinel = SECRET + "${EXTRA}'\\"
        with self.assertLogs("httpx", "INFO") as logs:
            response = await self.client.post(PATH, json={
                "provider": "gemini", "api_key": sentinel, "base_url": "https://proxy.example",
                "model": "custom-model", "voice": "CustomVoice",
            }, headers={"Origin": "http://127.0.0.1:8765"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(SECRET, response.text + str(logs.output))
        content = self.env.read_bytes()
        self.assertTrue(content.startswith(original.split(b"GEMINI_API_KEY")[0]))
        self.assertIn(b" # inline note\r\n", content)
        self.assertEqual(list(self.env.parent.glob(".env.*.tmp")), [])
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o600)
        self.assertEqual(os.environ["GEMINI_API_KEY"], sentinel)
        with patch.dict(os.environ, {}, clear=True):
            load_gateway_env(self.env)
            self.assertEqual(os.environ["GEMINI_API_KEY"], sentinel)
            self.assertEqual(os.environ["EXTRA"], "keep # this")
        body = response.json()
        self.assertTrue(body["any_voice_ready"])
        self.assertEqual(body, {
            "configured": True, "base_url": "wss://proxy.example" + GEMINI_WS_PATH,
            "model": "custom-model", "voice": "CustomVoice", "any_voice_ready": True,
        })
        self.assertFalse((await self.client.get(PATH)).json()["openai"]["configured"])
        defaults = (await self.client.get("/api/defaults")).json()
        self.assertTrue(defaults["any_voice_ready"])
        gemini = next(p for p in defaults["providers"] if p["id"] == "gemini")
        self.assertEqual((gemini["status"], gemini["default_model"], gemini["default_voice"]),
                         ("ready", "custom-model", "CustomVoice"))
        app = create_agent_app(self.server.hub, token=SECRET, host="127.0.0.1", port=8767)
        async with httpx.AsyncClient(base_url="http://127.0.0.1:8767", transport=httpx.ASGITransport(
            app=app, client=("127.0.0.1", 50000)
        )) as agent:
            diag = await agent.get("/v1/diagnostics", headers={"Authorization": f"Bearer {SECRET}"})
            self.assertTrue(diag.json()["any_voice_ready"])
            self.assertFalse(diag.json()["models"]["openai"]["key_configured"])
            self.assertNotIn(SECRET, diag.text)
        with patch.dict(os.environ, {"OPENAI_BASE_URL": "wss://proxy.example/path?token=" + SECRET}):
            status = (await self.client.get(PATH)).json()
            self.assertEqual(status["openai"]["base_url"], "wss://proxy.example/path")
        cleared = await self.client.post(PATH, json={"provider": "gemini", "clear_key": True, "base_url": ""})
        self.assertFalse(cleared.json()["any_voice_ready"])
        self.assertEqual(cleared.json()["base_url"], "")

    async def test_invalid_input_and_failed_replace_do_not_change_storage(self):
        self.env.write_bytes(b"# untouched\n")
        for data in ({"api_key": SECRET + "\nGATEWAY_PORT=88"}, {"api_key": [SECRET]},
                     {"base_url": "ws://internet.example"}, {"model": SECRET + "\x00"},
                     {"voice": SECRET + "\u0085"}, {"base_url": f"https://user:{SECRET}@proxy.example"}):
            result = await self.client.post(PATH, json={"provider": "openai", **data})
            self.assertEqual(result.status_code, 422)
            self.assertNotIn(SECRET, result.text)
        with patch("settings_store.os.replace", side_effect=OSError(SECRET)):
            failed = await self.client.post(PATH, json={"provider": "openai", "api_key": SECRET})
        self.assertEqual(failed.status_code, 500, failed.text)
        self.assertNotIn(SECRET, failed.text)
        self.assertEqual(self.env.read_bytes(), b"# untouched\n")
        self.assertEqual(os.environ["OPENAI_API_KEY"], "")
        self.assertEqual(list(self.env.parent.glob(".env.*.tmp")), [])

    async def test_either_engine_is_enough_for_readiness(self):
        for openai, gemini in (("", ""), (SECRET, ""), ("", SECRET)):
            with patch.dict(os.environ, {"OPENAI_API_KEY": openai, "GEMINI_API_KEY": gemini}):
                status = (await self.client.get(PATH)).json()
                defaults = (await self.client.get("/api/defaults")).json()
                self.assertEqual(status["any_voice_ready"], bool(openai or gemini))
                self.assertEqual(defaults["any_voice_ready"], status["any_voice_ready"])
                self.assertEqual(status["openai"]["configured"], bool(openai))
                self.assertEqual(status["gemini"]["configured"], bool(gemini))
                self.assertNotIn(SECRET, json.dumps(status))

    async def test_probe_only_handshakes_and_never_exposes_remote_errors_or_credentials(self):
        for provider, module, event in (
            ("openai", "openai_realtime", {"type": "session.created"}),
            ("gemini", "gemini_live", {"setupComplete": {}}),
        ):
            socket = AsyncMock()
            socket.recv.return_value = json.dumps(event)
            with patch(f"providers.{module}.websockets.connect", AsyncMock(return_value=socket)) as connect:
                result = await self.client.post(PATH + "/test", json={
                    "provider": provider, "api_key": SECRET, "model": "probe-model",
                    "base_url": "wss://proxy.example/custom?route=voice",
                })
                self.assertEqual(result.json()["code"], "ready")
                self.assertNotIn(SECRET, result.text)
                self.assertIn("/custom?route=voice&", connect.call_args.args[0])
                if provider == "openai":
                    socket.send.assert_not_awaited()
                    self.assertTrue(connect.call_args.args[0].endswith("model=probe-model"))
                else:
                    socket.send.assert_awaited_once()
                    payload = json.loads(socket.send.call_args.args[0])
                    self.assertEqual(set(payload), {"setup"})
                    self.assertEqual(payload["setup"]["model"], "models/probe-model")
                socket.close.assert_awaited_once()
        self.assertFalse(self.env.exists())
        with patch.dict(os.environ, {"GEMINI_API_KEY": SECRET}):
            for error, code in ((TimeoutError(SECRET), "timeout"),
                                (OSError("wss://proxy.example/?key=" + SECRET), "unreachable"),
                                (RuntimeError("wss://proxy.example/?key=" + SECRET), "protocol_error")):
                with patch("providers.gemini_live.websockets.connect", AsyncMock(side_effect=error)) as connect:
                    output = io.StringIO()
                    handler = logging.StreamHandler(output)
                    logging.getLogger().addHandler(handler)
                    try:
                        result = await self.client.post(PATH + "/test", json={"provider": "gemini"})
                    finally:
                        logging.getLogger().removeHandler(handler)
                    self.assertEqual(result.json()["code"], code)
                    self.assertIn("key=" + SECRET, connect.call_args.args[0])
                    self.assertNotIn(SECRET, result.text + output.getvalue())
                    self.assertNotIn("?key=", result.text + output.getvalue())
        socket.recv.return_value = json.dumps({"error": {
            "code": 400, "details": [{"reason": "API_KEY_INVALID"}], "message": "?key=" + SECRET,
        }})
        with patch("providers.gemini_live.websockets.connect", AsyncMock(return_value=socket)):
            result = await self.client.post(PATH + "/test", json={"provider": "gemini", "api_key": SECRET})
            self.assertEqual(result.json()["code"], "auth_failed")
            self.assertNotIn(SECRET, result.text)
        for body, code in (({}, "missing_key"), ({"base_url": "ws://unsafe.example"}, "invalid_url")):
            result = await self.client.post(PATH + "/test", json={"provider": "openai", **body})
            self.assertEqual(result.json()["code"], code)
