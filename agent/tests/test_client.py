import json
import os
import tempfile
import unittest
from contextlib import aclosing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx

from agent.client import AgentClient, AgentError, resolve_agent_token


class TokenTests(unittest.TestCase):
    def test_local_state_paths(self):
        cases = [
            ("Windows", "nt", True, "local/audio-use"),
            ("Windows without LOCALAPPDATA", "nt", False, "home/.audio-use"),
            ("macOS", "posix", True, "home/.audio-use"),
            ("Linux", "posix", False, "home/.audio-use"),
        ]
        for platform, os_name, local_app_data, relative in cases:
            with self.subTest(platform=platform), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                env = {"LOCALAPPDATA": str(root / "local")} if local_app_data else {}
                state = root / relative
                state.mkdir(parents=True)
                target = state / "agent_token"
                target.write_bytes(b" test-token\r\n")
                fake_os = SimpleNamespace(name=os_name, getenv=env.get)
                with patch("agent.client.os", fake_os), patch("agent.client.Path.home", return_value=root / "home"):
                    self.assertEqual(resolve_agent_token(), "test-token")
                self.assertEqual(target.read_bytes(), b" test-token\r\n")

    def test_precedence_validation_and_read_only_fallback(self):
        with patch.dict(os.environ, {"AGENT_API_TOKEN": " env-token "}, clear=True):
            self.assertEqual(resolve_agent_token(" explicit-token "), "explicit-token")
            self.assertEqual(resolve_agent_token(" "), "env-token")
            with self.assertRaises(AgentError):
                resolve_agent_token("invalid\ncredential")

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            state = home / ".audio-use"
            target = state / "agent_token"
            with patch.dict(os.environ, {}, clear=True), patch("agent.client.Path.home", return_value=home):
                with self.assertRaises(AgentError):
                    resolve_agent_token()
                self.assertFalse(state.exists())
                state.mkdir()
                for invalid in (b"", b"a b", b"a\xff"):
                    target.write_bytes(invalid)
                    with self.assertRaises(AgentError):
                        resolve_agent_token()
                with patch("agent.client.Path.is_symlink", return_value=True):
                    with self.assertRaises(AgentError):
                        resolve_agent_token()
                target.unlink()
                target.mkdir()
                with self.assertRaises(AgentError):
                    resolve_agent_token()


class _Stream(httpx.AsyncByteStream):
    def __init__(self, content, *, disconnect=False):
        self.content = content
        self.disconnect = disconnect

    async def __aiter__(self):
        yield self.content
        if self.disconnect:
            raise httpx.ReadError("connection closed")


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def transport(self, handler):
        original = httpx.AsyncClient
        transport = httpx.MockTransport(handler)
        return patch("agent.client.httpx.AsyncClient", side_effect=lambda **options: original(
            transport=transport, **options,
        ))

    async def test_read_and_desktop_targets_preserve_diagnostics_and_activity(self):
        diagnostics = {"downlink_rms": 123, "call_activity": "active", "provider_bridge": {
            "targets": [{"pid": 10}], "capture_rms": 321,
            "silence_warning": False, "waiting_for_audio": False,
        }}
        targets = [{"pid": 1, "is_running": True, "is_inputting": False, "is_outputting": True}]
        def handle(request):
            result = {"targets": targets} if request.url.path.endswith("/targets") else {"diagnostics": diagnostics}
            return httpx.Response(200, json=result)
        with self.transport(handle):
            client = AgentClient(token="test-token")
            self.assertEqual(await client.read("session"), {"diagnostics": diagnostics})
            self.assertEqual(await client.desktop_targets(preset="phone"), {"targets": targets})

    async def test_codex_voice_sends_only_action_fields_without_request_id(self):
        calls = []

        def respond(request):
            self.assertEqual(request.headers["authorization"], "Bearer test")
            calls.append((request.method, request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={"trusted": True})

        with self.transport(respond):
            client = AgentClient(token="test")
            for action in ("status", "start", "stop"):
                self.assertEqual(await client.codex_voice(action), {"trusted": True})
            await client.codex_voice("status", thread_id="unused", timeout_s=20, detach=False,
                                    borrow_voice_mic=False, restore_mic=False)
            await client.codex_voice("start", thread_id="thread", timeout_s=20, detach=False,
                                    borrow_voice_mic=False, restore_mic=False)
            await client.codex_voice("stop", restore_mic=False, thread_id="unused", timeout_s=20, detach=False)
            for action in ("invalid", "", None, True, [], {}):
                with self.subTest(action=action), self.assertRaises(AgentError) as raised:
                    await client.codex_voice(action)
                self.assertEqual(raised.exception.payload["type"], "arguments")
        self.assertEqual(calls, [("POST", "/v1/desktop/codex-voice", body) for body in (
            {"action": "status"},
            {"action": "start", "thread_id": None, "timeout_s": 15.0, "detach": True, "borrow_voice_mic": True},
            {"action": "stop", "restore_mic": True},
            {"action": "status"},
            {"action": "start", "thread_id": "thread", "timeout_s": 20, "detach": False, "borrow_voice_mic": False},
            {"action": "stop", "restore_mic": False},
        )])

    async def test_codex_voice_preserves_gateway_error_details(self):
        with self.transport(lambda request: httpx.Response(503, json={"detail": "Check Accessibility permission"})):
            with self.assertRaises(AgentError) as raised:
                await AgentClient(token="test").codex_voice("status")
        self.assertEqual(raised.exception.payload, {
            "type": "http", "detail": "Check Accessibility permission", "status_code": 503,
        })

    async def test_codex_voice_request_timeout_covers_synchronous_native_operations(self):
        timeouts = []

        def respond(request):
            timeouts.append(request.extensions["timeout"]["read"])
            return httpx.Response(200, json={"trusted": False})

        with self.transport(respond):
            client = AgentClient(token="test")
            self.assertEqual(await client.codex_voice("status"), {"trusted": False})
            await client.codex_voice("start")
            await client.codex_voice("start", detach=False)
            await client.codex_voice("start", detach=False, timeout_s=60)
            await client.codex_voice("stop")
            await AgentClient(token="test", timeout=100).codex_voice("start", detach=False)
        self.assertEqual(timeouts, [10.0, 10.0, 35.0, 80.0, 15.0, 100])

    async def test_desktop_system_input_strict_requests_and_invalid_modes(self):
        calls = []

        def respond(request):
            self.assertEqual(request.headers["authorization"], "Bearer test")
            calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
            return httpx.Response(200, json={"borrowed": request.method == "POST"})

        with self.transport(respond):
            client = AgentClient(token="test")
            for args in ((), ("status",), ("voice_mic",), ("restore",)):
                result = await client.desktop_system_input(*args)
                self.assertNotIn("request_id", result)
            for mode in ("bogus", "", None, True, [], {}):
                with self.subTest(mode=mode), self.assertRaises(AgentError):
                    await client.desktop_system_input(mode)
        self.assertEqual(calls, [
            ("GET", "/v1/desktop/system-input", None), ("GET", "/v1/desktop/system-input", None),
            ("POST", "/v1/desktop/system-input", {"mode": "voice_mic"}),
            ("POST", "/v1/desktop/system-input", {"mode": "restore"}),
        ])

    async def test_provider_discovery_custom_engines_and_options(self):
        calls = []
        discovery = {"providers": [{"id": "custom_voice", "option_schema": {"type": "object"}}]}

        def respond(request):
            calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
            return httpx.Response(200, json=discovery if request.method == "GET" else {})

        options = {"backend": "local", "settings": {"voice": "Alice"}}
        with self.transport(respond):
            client = AgentClient(token="test")
            self.assertEqual(await client.providers(), discovery)
            await client.start("custom_voice", options=options, request_id="custom")
            await client.start("custom_voice", model="custom-model", options={}, request_id="model")
            await client.start("openai", options=options, request_id="builtin")
            for value in ([], "{}", True, 3):
                with self.subTest(value=value), self.assertRaisesRegex(AgentError, "options must"):
                    await client.start("custom_voice", options=value)
            for provider in ("", "  ", None):
                with self.subTest(provider=provider), self.assertRaises(AgentError):
                    await client.start(provider)
        self.assertEqual(calls[0], ("GET", "/v1/providers", None))
        self.assertEqual(calls[1], ("POST", "/v1/sessions", {
            "provider": "custom_voice", "options": options, "request_id": "custom",
        }))
        self.assertEqual(calls[2][2], {"provider": "custom_voice", "model": "custom-model", "options": {}, "request_id": "model"})
        self.assertEqual(calls[3][2]["options"], options)
        self.assertEqual(len(calls), 4)

    async def test_desktop_routes_and_endpoint_binding(self):
        calls = []

        def respond(request):
            body = json.loads(request.content) if request.content else None
            calls.append((request.method, request.url.path, dict(request.url.params), body))
            return httpx.Response(200, json={"endpoint_id": "native-1"})

        with self.transport(respond):
            client = AgentClient(token="test")
            await client.desktop_targets()
            await client.desktop_targets(preset="wechat")
            await client.desktop_start(pid=9, playback_device=0, request_id="create")
            await client.desktop_start(target="WeChat", request_id="capture-only")
            await client.desktop_stop("native-1", request_id="release")
            await client.start("openai", model="fake", endpoint_id="native-1", request_id="bind")
        self.assertEqual(calls, [
            ("GET", "/v1/desktop/targets", {}, None),
            ("GET", "/v1/desktop/targets", {"preset": "wechat"}, None),
            ("POST", "/v1/desktop/endpoints", {}, {"pid": 9, "playback_device": 0, "request_id": "create"}),
            ("POST", "/v1/desktop/endpoints", {}, {"target": "WeChat", "request_id": "capture-only"}),
            ("POST", "/v1/desktop/endpoints/native-1/stop", {}, {"request_id": "release"}),
            ("POST", "/v1/sessions", {}, {"provider": "openai", "model": "fake", "endpoint_id": "native-1",
                                         "request_id": "bind"}),
        ])

    async def test_desktop_consent_and_structured_capture_error(self):
        bodies = []

        def respond(request):
            bodies.append(json.loads(request.content))
            if bodies[-1].get("allow_system_loopback") is True:
                return httpx.Response(201, json={"capture_mode": "system_loopback"})
            return httpx.Response(503, json={"code": "process_capture_unavailable", "detail": "Unavailable"})

        with self.transport(respond):
            client = AgentClient(token="test")
            with self.assertRaises(AgentError) as rejected:
                await client.desktop_start(pid=9, allow_system_loopback="true")
            self.assertEqual(rejected.exception.payload["type"], "configuration")
            self.assertEqual(bodies, [])
            with self.assertRaises(AgentError) as unavailable:
                await client.desktop_start(pid=9)
            self.assertEqual(unavailable.exception.payload["code"], "process_capture_unavailable")
            self.assertNotIn("allow_system_loopback", bodies[-1])
            endpoint = await client.desktop_start(pid=9, allow_system_loopback=True)
            self.assertIs(bodies[-1]["allow_system_loopback"], True)
            self.assertEqual(endpoint["capture_mode"], "system_loopback")

    async def test_loopback_precedence_no_proxy_redirects_or_token_in_url(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(307, headers={"Location": "http://example.invalid/"})

        env = {"AGENT_API_HOST": "localhost", "AGENT_API_PORT": "9876", "HTTP_PROXY": "http://example.invalid/"}
        with patch.dict(os.environ, env, clear=True), self.transport(respond) as factory:
            for host, port in ((None, None), ("::1", 80)):
                with self.assertRaises(AgentError) as caught:
                    await AgentClient(host=host, port=port, token="private-token").devices()
                self.assertEqual(caught.exception.payload["status_code"], 307)
                self.assertIs(factory.call_args.kwargs["trust_env"], False)
                self.assertIs(factory.call_args.kwargs["follow_redirects"], False)
        self.assertEqual([r.headers["host"] for r in requests], ["localhost:9876", "[::1]:80"])
        self.assertTrue(all(r.headers["authorization"] == "Bearer private-token" for r in requests))
        self.assertTrue(all("private-token" not in str(r.url) for r in requests))
        with patch.dict(os.environ, {}, clear=True), self.transport(respond):
            with self.assertRaises(AgentError):
                await AgentClient(token="private-token").devices()
        self.assertEqual(requests[-1].headers["host"], "127.0.0.1:8767")
        for options in ({"host": "127.0.0.2"}, {"host": "localhost.example"}, {"port": 0}, {"port": 65536}):
            with self.subTest(options=options), self.assertRaises(AgentError):
                AgentClient(token="test", **options)

    async def test_every_endpoint_and_body(self):
        calls = []

        def respond(request):
            body = json.loads(request.content) if request.content else None
            calls.append((request.method, request.url.path, dict(request.url.params), body))
            return httpx.Response(202 if body else 200, json={"status": "accepted"})

        with self.transport(respond), patch.dict(os.environ, {}, clear=True):
            client = AgentClient(token="test")
            await client.devices()
            start = await client.start(
                "openai", voice="marin", prompt="hello", language="en", wait_for_answer=False,
                ai_speak_first=True, gate_mode="manual",
            )
            await client.start("gemini", request_id="gemini-default")
            with patch.dict(os.environ, {"GEMINI_LIVE_MODEL": "gemini-custom", "OPENAI_REALTIME_MODEL": "openai-custom"}):
                await client.start("gemini", request_id="gemini-env")
                await client.start("openai", request_id="openai-env")
                await client.start("openai", model="explicit", request_id="explicit")
            await client.read("session", after_seq=2, limit=4, byte_budget=500)
            await client.nudge("session", "hello", timing="next_turn", scope="session", ttl_ms=200, request_id="n")
            await client.nudge("session", "default")
            await client.dtmf("session", "12#", request_id="d")
            await client.stop("session", request_id="s")
            await client.call_control("endpoint", "toggle", request_id="c")

        self.assertEqual(UUID(start["request_id"]).version, 4)
        default_nudge_id = calls[8][3]["request_id"]
        self.assertEqual(UUID(default_nudge_id).version, 4)
        self.assertNotEqual(default_nudge_id, start["request_id"])
        self.assertEqual(calls, [
            ("GET", "/v1/endpoints", {}, None),
            ("POST", "/v1/sessions", {}, {
                "provider": "openai", "model": "gpt-realtime-2.1", "voice": "marin",
                "system_prompt": "hello", "language": "en", "wait_for_answer": False,
                "ai_speak_first": True, "gate_mode": "manual", "request_id": start["request_id"],
            }),
            ("POST", "/v1/sessions", {}, {"provider": "gemini", "model": "gemini-3.8-live", "request_id": "gemini-default"}),
            ("POST", "/v1/sessions", {}, {"provider": "gemini", "model": "gemini-custom", "request_id": "gemini-env"}),
            ("POST", "/v1/sessions", {}, {"provider": "openai", "model": "openai-custom", "request_id": "openai-env"}),
            ("POST", "/v1/sessions", {}, {"provider": "openai", "model": "explicit", "request_id": "explicit"}),
            ("GET", "/v1/sessions/session", {"after_seq": "2", "limit": "4", "byte_budget": "500"}, None),
            ("POST", "/v1/sessions/session/nudges", {}, {
                "text": "hello", "timing": "next_turn", "scope": "session", "ttl_ms": 200, "request_id": "n",
            }),
            ("POST", "/v1/sessions/session/nudges", {}, {
                "text": "default", "timing": "now", "ttl_ms": 10000, "request_id": default_nudge_id,
            }),
            ("POST", "/v1/sessions/session/dtmf", {}, {"digits": "12#", "request_id": "d"}),
            ("POST", "/v1/sessions/session/stop", {}, {"request_id": "s"}),
            ("POST", "/v1/endpoints/endpoint/call-control", {}, {"action": "pulse", "request_id": "c"}),
        ])

    async def test_retry_is_explicit_and_errors_preserve_gateway_fields(self):
        attempts = []

        def respond(request):
            attempts.append(json.loads(request.content))
            index = len(attempts)
            if index == 1:
                raise httpx.ReadTimeout("internal transport detail")
            if index == 2:
                return httpx.Response(200, json={"status": "forwarded"})
            if index == 3:
                return httpx.Response(409, json={"detail": "Request ID already used"})
            if index == 4:
                return httpx.Response(422, json={"detail": "Unsupported scope", "supported_scopes": ["next_turn"]})
            raise httpx.ConnectError("internal transport detail")

        with self.transport(respond):
            client = AgentClient(token="test")
            with self.assertRaises(AgentError) as caught:
                await client.dtmf("session", "1")
            original = caught.exception.payload["request_id"]
            self.assertEqual(caught.exception.payload["type"], "timeout")
            self.assertEqual(attempts, [{"digits": "1", "request_id": original}])
            self.assertEqual((await client.dtmf("session", "1", request_id=original))["status"], "forwarded")
            self.assertEqual(attempts[0], attempts[1])
            with self.assertRaises(AgentError) as caught:
                await client.dtmf("session", "2", request_id=original)
            self.assertEqual(caught.exception.payload, {
                "type": "http", "status_code": 409, "detail": "Request ID already used", "request_id": original,
            })
            with self.assertRaises(AgentError) as caught:
                await client.nudge("session", "test", scope="session", request_id="scope-test")
            self.assertEqual(caught.exception.payload, {
                "type": "http", "status_code": 422, "detail": "Unsupported scope",
                "request_id": "scope-test", "supported_scopes": ["next_turn"],
            })
            with self.assertRaises(AgentError) as caught:
                await client.stop("session", request_id="stop-test")
            self.assertEqual(caught.exception.payload, {
                "type": "transport", "detail": "Gateway request failed", "request_id": "stop-test",
            })
            self.assertEqual(len(attempts), 5)

    async def test_watch_reconnects_deduplicates_and_keeps_gap_events(self):
        requests = []
        first = b': keepalive\n\nid: 3\nevent: transcript\ndata: {"seq":3}\n\nid: 4\ndata: {"seq":4}'
        second = (
            b'id: 3\nevent: transcript\ndata: {"seq":3}\n\n'
            b'event: gap\ndata: {"first_available_seq":5}\n\n'
        )
        third = second + b'id: 5\r\nevent: transcript\r\ndata: {"seq":5,\r\ndata: "text":"hi"}\r\n\r\n'
        streams = iter([_Stream(first, disconnect=True), _Stream(second), _Stream(third)])

        def respond(request):
            requests.append(request)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=next(streams))

        with self.transport(respond), patch("agent.client.asyncio.sleep", new_callable=AsyncMock) as sleep:
            client = AgentClient(token="test")
            async with aclosing(client.watch("session", after_seq=2)) as events:
                received = [await anext(events) for _ in range(3)]
        self.assertEqual(received, [
            {"id": 3, "event": "transcript", "data": {"seq": 3}},
            {"id": None, "event": "gap", "data": {"first_available_seq": 5}},
            {"id": 5, "event": "transcript", "data": {"seq": 5, "text": "hi"}},
        ])
        self.assertEqual([r.headers.get("last-event-id") for r in requests], [None, "3", "3"])
        self.assertEqual([r.url.params["after_seq"] for r in requests], ["2", "2", "2"])
        self.assertTrue(all(r.url.path == "/v1/sessions/session/events" for r in requests))
        self.assertEqual([call.args for call in sleep.await_args_list], [(0.25,), (0.5,)])

    async def test_watch_surfaces_http_errors_without_reconnect(self):
        with self.transport(lambda _: httpx.Response(404, json={"detail": "Session not found"})):
            client = AgentClient(token="test")
            async with aclosing(client.watch("missing")) as events:
                with self.assertRaises(AgentError) as caught:
                    await anext(events)
        self.assertEqual(caught.exception.payload, {
            "type": "http", "status_code": 404, "detail": "Session not found",
        })
