import asyncio
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import unittest
from contextlib import AsyncExitStack, ExitStack
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["AUDIO_USE_DISABLE_LOGS"] = "1"

import agent_api
import server
from agent.client import AgentError
from endpoints.macos_capture import MacOSCaptureEndpoint, list_targets
from endpoints.native_desktop import DesktopTarget
from endpoints.windows_capture import WindowsCaptureEndpoint
from events import TranscriptUpdate
from gateway.tests.test_macos_capture import FakeBackend, wait_until
from gateway.tests.test_windows_capture import FakeWindowsBackend, RESTARTED, REUSED, WECHAT


TOKEN = "agent-test-token"
HOST = "127.0.0.1:8767"


async def asgi_request(app, path, *, body=None, host=HOST, token=TOKEN, headers=(), send=None, method=None):
    path, _, query = path.partition("?")
    request_headers = [] if host is None else [(b"host", host.encode())]
    if token is not None:
        request_headers.append((b"authorization", f"Bearer {token}".encode()))
    if body is not None:
        request_headers.append((b"content-type", b"application/json"))
    request_headers.extend(headers)
    messages = []
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": json.dumps(body).encode() if body is not None else b""}
        await asyncio.Future()

    async def capture(message):
        messages.append(message)

    await app({
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1", "scheme": "http", "method": method or ("POST" if body is not None else "GET"),
        "path": path, "query_string": query.encode(), "headers": request_headers,
    }, receive, send or capture)
    if send is None:
        return messages[0]["status"], json.loads(b"".join(msg["body"] for msg in messages[1:]))


class Provider:
    def __init__(self, start_gate):
        self.start_gate = start_gate
        self.defer_nudge = AsyncMock(return_value="accepted")
        self.stop = AsyncMock()

    async def start(self):
        await self.start_gate.wait()


class TokenTests(unittest.TestCase):
    def test_configured_token_and_persistent_private_fallback(self):
        with patch.dict(os.environ, {"AGENT_API_TOKEN": TOKEN}):
            self.assertEqual(agent_api.resolve_agent_token(), TOKEN)
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "AGENT_API_TOKEN": "", "LOCALAPPDATA": directory,
        }), patch.object(Path, "home", return_value=Path(directory)):
            token = agent_api.resolve_agent_token()
            self.assertGreaterEqual(len(token), 43)
            self.assertEqual(agent_api.resolve_agent_token(), token)
            files = list(Path(directory).glob("*/agent_token"))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].read_text().strip(), token)
            self.assertEqual(list(files[0].parent.iterdir()), files)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)


class AgentApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hub = server.CallHub()
        self.app = agent_api.create_agent_app(self.hub, token=TOKEN)

    async def test_read_diagnostics_activity_sources_and_ended_session(self):
        session = self.hub.registry.start("desktop_voice", "")
        self.hub.registry.set_ready(session.session_id)
        path = f"/v1/sessions/{session.session_id}"
        target = DesktopTarget(12, "avconferenced")
        endpoint = SimpleNamespace(endpoint_id="native-test", capture_rms=0,
                                   silence_warning=False, target=target)
        self.hub._native_endpoints[endpoint.endpoint_id] = endpoint
        self.hub.active_endpoint_id = endpoint.endpoint_id
        bridge = {"targets": [{"pid": 99, "name": "AudioService"}], "capture_rms": 321,
                  "silence_warning": False, "waiting_for_audio": False}
        self.hub.provider = SimpleNamespace(bridge_diagnostics=lambda: bridge)
        self.hub.telemetry.on_downlink_frame_sent("native-test", b"\x64\x00" * 320, 0, 0, True)
        loop_thread = threading.get_ident()
        processes = []
        def probe():
            self.assertNotEqual(threading.get_ident(), loop_thread)
            return {"telephony_processes": list(processes)}
        with patch.object(agent_api, "probe_macos_call_processes", side_effect=probe) as native_probe:
            code, result = await asgi_request(self.app, path)
            self.assertEqual(code, 200)
            self.assertEqual(result["session_id"], session.session_id)
            self.assertEqual(result["events"], [])
            self.assertEqual(result["diagnostics"], {
                "downlink_rms": 100, "call_activity": "idle", "provider_bridge": bridge,
                "call_endpoint": {"id": "native-test", "capture_rms": 0,
                                  "silence_warning": False, "target": target.snapshot()},
            })
            for flag in ("is_running", "is_inputting", "is_outputting"):
                processes[:] = [{"pid": 12, "name": "avconferenced", flag: True}]
                _, result = await asgi_request(self.app, path)
                self.assertEqual(result["diagnostics"]["call_activity"], "active")
                self.assertEqual(result["diagnostics"]["telephony_processes"], processes)
            processes.clear()
            endpoint.capture_rms = 1
            _, result = await asgi_request(self.app, path)
            self.assertEqual(result["diagnostics"]["call_activity"], "active")
            endpoint.capture_rms = 0
            self.hub.registry.set_gate("open")
            _, result = await asgi_request(self.app, path)
            self.assertEqual(result["diagnostics"]["call_activity"], "active")
            self.hub.registry.finish(session.session_id)
            native_probe.reset_mock()
            _, ended = await asgi_request(self.app, path)
            self.assertEqual(ended["diagnostics"], {})
            self.assertEqual(ended["state"], "stopped")
            native_probe.assert_not_called()

    async def test_read_diagnostics_probe_timeout_and_error_are_safe(self):
        session = self.hub.registry.start("openai", "model")
        path = f"/v1/sessions/{session.session_id}"
        release = threading.Event()
        entered = threading.Event()
        def slow_probe():
            entered.set()
            release.wait(2)
            return {"telephony_processes": [{"is_running": True}]}
        with patch.object(agent_api, "probe_macos_call_processes", side_effect=slow_probe):
            try:
                request = asyncio.create_task(asgi_request(self.app, path))
                while not entered.is_set():
                    await asyncio.sleep(0.001)
                # The loop can keep executing while the native query is blocked.
                code, result = await asyncio.wait_for(request, 0.6)
                self.assertEqual(code, 200)
                self.assertEqual(result["diagnostics"], {"downlink_rms": 0, "call_activity": "idle"})
            finally:
                release.set()
        with patch.object(agent_api, "probe_macos_call_processes", side_effect=OSError("unavailable")):
            self.assertEqual((await asgi_request(self.app, path))[1]["diagnostics"]["call_activity"], "idle")

    async def test_codex_voice_actions_run_on_host_worker_with_gateway_connection(self):
        path = "/v1/desktop/codex-voice"
        loop_thread = threading.get_ident()
        app = agent_api.create_agent_app(self.hub, token=TOKEN, port=9876)

        def native(**options):
            self.assertNotEqual(threading.get_ident(), loop_thread)
            return {"trusted": True}

        with (
            patch.dict(os.environ, {"AGENT_API_TOKEN": "different-env-token", "AGENT_API_PORT": "9999"}),
            patch.object(agent_api.codex_voice, "codex_voice_status", side_effect=native) as status,
            patch.object(agent_api.codex_voice, "start_codex_voice", side_effect=native) as start,
            patch.object(agent_api.codex_voice, "stop_codex_voice", side_effect=native) as stop,
        ):
            for host in ("127.0.0.1:9876", "localhost:9876", "[::1]:9876"):
                for action in ("status", "start", "stop"):
                    self.assertEqual(await asgi_request(app, path, body={"action": action}, host=host),
                                     (200, {"trusted": True}))
                status.assert_called_with()
                start.assert_called_with(thread_id=None, timeout_s=15.0, detach=True, borrow_voice_mic=True,
                                         gateway_url="http://127.0.0.1:9876", token=TOKEN)
                stop.assert_called_with(restore_mic=True, gateway_url="http://127.0.0.1:9876", token=TOKEN)
            for thread_id in (None, "12345678-1234-1234-1234-123456789abc"):
                body = {"action": "start", "thread_id": thread_id, "timeout_s": 20,
                        "detach": False, "borrow_voice_mic": False}
                self.assertEqual((await asgi_request(self.app, path, body=body))[0], 200)
                start.assert_called_with(thread_id=thread_id, timeout_s=20, detach=False, borrow_voice_mic=False,
                                         gateway_url="http://127.0.0.1:8767", token=TOKEN)
            self.assertEqual((await asgi_request(self.app, path, body={"action": "stop", "restore_mic": False}))[0], 200)
            stop.assert_called_with(restore_mic=False, gateway_url="http://127.0.0.1:8767", token=TOKEN)

    async def test_codex_voice_rejects_invalid_json_fields_and_types_before_native_execution(self):
        path = "/v1/desktop/codex-voice"
        invalid = [None, [], [["action", "status"]], True, 1, "status", {},
                   *({"action": action} for action in (None, "", "invalid", 1, True, [], {}))]
        fields = {"thread_id": None, "timeout_s": 15.0, "detach": True,
                  "borrow_voice_mic": True, "restore_mic": True, "request_id": "r", "unknown": True,
                  "token": "ignored", "gateway_url": "http://remote.invalid"}
        allowed = {"status": set(), "start": {"thread_id", "timeout_s", "detach", "borrow_voice_mic"},
                   "stop": {"restore_mic"}}
        for action in allowed:
            invalid.extend({"action": action, key: value} for key, value in fields.items() if key not in allowed[action])
        invalid.extend({"action": "start", "thread_id": value} for value in (1, True, [], {}))
        invalid.extend({"action": "start", "timeout_s": value}
                       for value in (True, None, "15", [], {}, float("nan"), float("inf"), -float("inf")))
        for action, field in (("start", "detach"), ("start", "borrow_voice_mic"), ("stop", "restore_mic")):
            invalid.extend({"action": action, field: value} for value in (None, 0, 1, "true", "false", [], {}))
        with (
            patch.object(agent_api.codex_voice, "codex_voice_status") as status,
            patch.object(agent_api.codex_voice, "start_codex_voice") as start,
            patch.object(agent_api.codex_voice, "stop_codex_voice") as stop,
        ):
            for body in invalid:
                with self.subTest(body=body):
                    code, result = await asgi_request(self.app, path, body=body, method="POST")
                    self.assertEqual(code, 422)
                    self.assertNotIn(TOKEN, json.dumps(result))
            status.assert_not_called()
            start.assert_not_called()
            stop.assert_not_called()

    async def test_codex_voice_security_and_agent_errors(self):
        path = "/v1/desktop/codex-voice"
        for action, name in (("status", "codex_voice_status"), ("start", "start_codex_voice"), ("stop", "stop_codex_voice")):
            body = {"action": action}
            with patch.object(agent_api.codex_voice, name) as native:
                self.assertEqual((await asgi_request(self.app, path, body=body, token=None))[0], 401)
                self.assertEqual((await asgi_request(self.app, path, body=body, token="wrong"))[0], 401)
                self.assertEqual((await asgi_request(self.app, path, body=body, host="evil:8767"))[0], 400)
                self.assertEqual((await asgi_request(self.app, path, body=body,
                                  headers=[(b"origin", b"http://evil:8767")]))[0], 403)
                native.assert_not_called()
                for kind in ("arguments", "platform", "configuration", "codex_voice", "transport", "timeout", "response"):
                    native.side_effect = AgentError(kind, "Safe native failure")
                    self.assertEqual(await asgi_request(self.app, path, body=body),
                                     (422 if kind == "arguments" else 503, {"detail": "Safe native failure"}))

    async def test_system_input_routes_strict_validation_security_and_worker_thread(self):
        from fastapi import HTTPException

        path = "/v1/desktop/system-input"
        loop_thread = threading.get_ident()

        def status():
            self.assertNotEqual(threading.get_ident(), loop_thread)
            return {"supported": True, "borrowed": False}

        def set_mode(mode):
            self.assertNotEqual(threading.get_ident(), loop_thread)
            return {"supported": True, "borrowed": mode == "voice_mic"}

        with patch.object(agent_api, "system_input_manager") as manager:
            manager.status.side_effect = status
            manager.set_mode.side_effect = set_mode
            for body in (None, {"mode": "voice_mic"}):
                self.assertEqual((await asgi_request(self.app, path, body=body, token=None))[0], 401)
                self.assertEqual((await asgi_request(self.app, path, body=body, host="evil:8767"))[0], 400)
                self.assertEqual((await asgi_request(self.app, path, body=body,
                                  headers=[(b"origin", b"http://evil:8767")]))[0], 403)
            manager.status.assert_not_called()
            manager.set_mode.assert_not_called()
            self.assertEqual(await asgi_request(self.app, path), (200, {"supported": True, "borrowed": False}))
            for mode in ("voice_mic", "restore"):
                self.assertEqual(await asgi_request(self.app, path, body={"mode": mode}),
                                 (200, {"supported": True, "borrowed": mode == "voice_mic"}))
            self.assertEqual(manager.set_mode.call_count, 2)
            for body in ({}, {"mode": "status"}, {"mode": "bogus"}, {"mode": None}, {"mode": 1},
                         {"mode": []}, {"mode": {}}, {"mode": "voice_mic", "request_id": "r"}, [], True):
                self.assertEqual((await asgi_request(self.app, path, body=body))[0], 422, body)
            self.assertEqual(manager.set_mode.call_count, 2)
            for code in (422, 404, 503):
                manager.set_mode.side_effect = HTTPException(code, "unavailable")
                self.assertEqual(await asgi_request(self.app, path, body={"mode": "voice_mic"}),
                                 (code, {"detail": "unavailable"}))

    async def test_start_accepts_and_propagates_normalized_language_tags(self):
        gate = asyncio.Event()
        gate.set()
        self.addAsyncCleanup(self.hub.stop_session)
        self.hub._ensure_pacer = Mock()
        with patch.object(server, "GeminiLiveProvider", return_value=Provider(gate)) as factory:
            async with self.app.router.lifespan_context(self.app):
                for tag, expected in (("zh-CN", "zh"), ("ZH-hAnS", "zh"), ("zh-TW", "zh"),
                                      ("en-US", "en"), ("EN-gb", "en")):
                    body = {"request_id": tag, "provider": "gemini", "model": "fake", "language": tag}
                    code, started = await asgi_request(self.app, "/v1/sessions", body=body)
                    self.assertEqual(code, 202)
                    await wait_until(lambda: self.hub.registry.get(started["session_id"]).state == "ready")
                    self.assertEqual(factory.call_args.args[1].language, expected)
                    self.assertEqual(self.hub.active_cfg.language, expected)
                    # Equivalent tags have the same idempotency fingerprint.
                    replay = await asgi_request(self.app, "/v1/sessions", body={**body, "language": expected})
                    self.assertEqual(replay, (code, started))
                    await self.hub.stop_session()

    async def test_desktop_targets_and_idempotent_start_stop(self):
        backend = FakeBackend()
        self.addAsyncCleanup(self.hub.stop_native_endpoints)
        targets_path = "/v1/desktop/targets?preset=wechat"
        start_path = "/v1/desktop/endpoints"
        start = {"request_id": "create-desktop", "pid": 1, "playback_device": 0}
        with patch.object(agent_api, "list_targets", partial(list_targets, backend=backend)), patch.object(
            server, "MacOSCaptureEndpoint", partial(MacOSCaptureEndpoint, backend=backend),
        ), patch.object(agent_api, "windows_capture_platform", return_value=False):
            self.assertEqual((await asgi_request(self.app, targets_path, token=None))[0], 401)
            self.assertEqual((await asgi_request(self.app, start_path, body=start, token=None))[0], 401)
            code, result = await asgi_request(self.app, targets_path)
            self.assertEqual((code, result), (200, {"targets": [backend.targets[0].snapshot()]}))
            self.assertEqual((await asgi_request(self.app, targets_path + "x"))[0], 422)
            self.assertEqual((await asgi_request(self.app, start_path, body={"pid": 1}))[0], 422)
            self.assertEqual((await asgi_request(self.app, start_path, body={**start, "preset": "wechat"}))[0], 422)
            backend.targets.append(DesktopTarget(2, "Weixin"))
            ambiguous = {"request_id": "ambiguous", "preset": "wechat"}
            self.assertEqual((await asgi_request(self.app, start_path, body=ambiguous))[0], 409)
            first, replay = await asyncio.gather(*(asgi_request(self.app, start_path, body=start) for _ in range(2)))
            self.assertEqual(first, replay)
            code, result = first
            self.assertEqual(code, 201)
            self.assertEqual(len(backend.captures), 1)
            endpoint_id = result["endpoint_id"]
            self.assertTrue(result["capabilities"]["process_isolated"])
            self.assertTrue(result["capabilities"]["playback"])
            self.assertEqual(self.hub.active_endpoint_id, endpoint_id)
            self.assertEqual(self.hub._target_lead_ms(), 90)
            with patch.object(server, "TARGET_LEAD_MS", 12):
                self.assertEqual(self.hub._target_lead_ms(), 12)
            self.assertEqual((await asgi_request(self.app, start_path, body={**start, "pid": 2}))[0], 409)
            _, snapshot = await asgi_request(self.app, "/v1/endpoints")
            self.assertEqual(snapshot["endpoints"][0]["capture_mode"], "process")

            stop_path = f"{start_path}/{endpoint_id}/stop"
            stop = {"request_id": "stop-desktop"}
            self.assertEqual((await asgi_request(self.app, stop_path, body=stop, token=None))[0], 401)
            self.assertEqual((await asgi_request(self.app, stop_path, body=start))[0], 422)
            first, replay = await asyncio.gather(*(asgi_request(self.app, stop_path, body=stop) for _ in range(2)))
            self.assertEqual(first, replay)
            self.assertEqual((first[0], first[1]["status"]), (200, "stopped"))
            self.assertEqual((await asgi_request(self.app, start_path, body={**start, **stop}))[0], 409)
            self.assertTrue(backend.captures[0].stopped)
            backend.playback.stop.assert_called_once()
            self.assertNotIn(endpoint_id, self.hub.audio_endpoints)

    async def test_windows_desktop_consent_is_strict_idempotent_and_reported(self):
        backend = FakeWindowsBackend()
        backend.activate_process.side_effect = OSError("Activation failed")
        self.addAsyncCleanup(self.hub.stop_native_endpoints)
        path = "/v1/desktop/endpoints"
        body = {"request_id": "windows-desktop", "pid": WECHAT.pid}
        with patch.object(agent_api, "windows_capture_platform", return_value=True), patch.object(
            agent_api, "create_windows_endpoint", partial(WindowsCaptureEndpoint, backend=backend),
        ):
            for invalid in ("true", "false", None, 1, 0, [], {}):
                with self.subTest(invalid=invalid):
                    status, _ = await asgi_request(self.app, path, body={**body, "allow_system_loopback": invalid})
                    self.assertEqual(status, 422)
            backend.activate_process.assert_not_called()
            status, error = await asgi_request(self.app, path, body=body)
            self.assertEqual(status, 503)
            self.assertEqual(error["code"], "process_capture_unavailable")
            backend.activate_system.assert_not_called()
            status, _ = await asgi_request(self.app, path, body={**body, "allow_system_loopback": True})
            self.assertEqual(status, 409)
            status, error = await asgi_request(
                self.app, path, body={**body, "request_id": "false", "allow_system_loopback": False},
            )
            self.assertEqual((status, error["code"]), (503, "process_capture_unavailable"))
            backend.activate_system.assert_not_called()
            status, endpoint = await asgi_request(
                self.app, path, body={**body, "request_id": "opted-in", "allow_system_loopback": True},
            )
            self.assertEqual((status, endpoint["capture_mode"]), (201, "system_loopback"))
            self.assertFalse(endpoint["capabilities"]["process_isolated"])
            _, devices = await asgi_request(self.app, "/v1/endpoints")
            self.assertEqual(devices["endpoints"][0]["capture_mode"], "system_loopback")
            backend.activate_system.assert_called_once()

    async def test_windows_reconnect_keeps_session_and_transcript_cursor(self):
        backend = FakeWindowsBackend()
        self.addAsyncCleanup(self.hub.stop_native_endpoints)

        def create_endpoint(*args, **kwargs):
            endpoint = WindowsCaptureEndpoint(*args, **kwargs, backend=backend)
            endpoint.POLL_SECONDS = 0.015
            return endpoint

        with patch.object(agent_api, "windows_capture_platform", return_value=True), patch.object(
            agent_api, "create_windows_endpoint", create_endpoint,
        ):
            code, created = await asgi_request(self.app, "/v1/desktop/endpoints", body={
                "pid": WECHAT.pid, "request_id": "windows-process",
            })
        self.assertEqual((code, created["capture_mode"]), (201, "process"))
        endpoint = self.hub.audio_endpoints[created["endpoint_id"]]
        gate = asyncio.Event()
        gate.set()
        provider = Provider(gate)
        provider.send_audio_16k = AsyncMock()
        async with self.app.router.lifespan_context(self.app):
            with patch.object(server, "GeminiLiveProvider", return_value=provider) as factory:
                code, started = await asgi_request(self.app, "/v1/sessions", body={
                    "request_id": "windows-bind", "provider": "gemini", "endpoint_id": endpoint.endpoint_id,
                    "model": "fake", "wait_for_answer": False,
                })
                self.assertEqual(code, 202)
                session_id = started["session_id"]
                await wait_until(lambda: self.hub.registry.get(session_id).state == "ready")
                callbacks = factory.call_args.args[2]
                await callbacks.on_transcript_metadata(TranscriptUpdate("caller", "before", final=True))
                path = f"/v1/sessions/{session_id}"
                _, before = await asgi_request(self.app, path)
                original = backend.captures[0]
                original.emit(0.5)
                await wait_until(lambda: provider.send_audio_16k.await_count == 1)

                backend.targets = [REUSED]
                await wait_until(lambda: endpoint.snapshot().get("capture_error") is not None)
                _, devices = await asgi_request(self.app, "/v1/endpoints")
                failed = devices["endpoints"][0]
                self.assertEqual(failed["capture_error"]["code"], "process_capture_unavailable")
                self.assertEqual(failed["capture_mode"], "process")
                backend.activate_process.assert_called_once()
                backend.targets = [REUSED, RESTARTED]
                await wait_until(lambda: endpoint.target == RESTARTED)
                original.emit(0.25)
                backend.captures[-1].emit(0.5)
                await wait_until(lambda: provider.send_audio_16k.await_count == 2)
                self.assertTrue(original.stopped)
                self.assertIs(self.hub.provider, provider)
                self.assertEqual(self.hub.registry.active.session_id, session_id)
                backend.activate_system.assert_not_called()
                await callbacks.on_transcript_metadata(TranscriptUpdate("assistant", "after", final=True))
                _, after = await asgi_request(self.app, f"{path}?after_seq={before['next_cursor']}")
                self.assertEqual([event["text"] for event in after["events"]], ["after"])
                self.assertGreater(after["next_cursor"], before["next_cursor"])
                code, _ = await asgi_request(self.app, f"{path}/stop", body={"request_id": "windows-stop"})
                self.assertEqual(code, 200)

    async def test_native_binding_routes_pcm_and_preserves_session_and_cursor_on_restart(self):
        backend = FakeBackend()
        self.addAsyncCleanup(self.hub.stop_native_endpoints)
        ws = AsyncMock()
        self.hub.register_endpoint(ws, "sticks3")
        with patch.object(server, "MacOSCaptureEndpoint", partial(MacOSCaptureEndpoint, backend=backend)):
            endpoint = await self.hub.start_native_endpoint(1, playback="virtual")
        self.assertEqual(self.hub.active_endpoint_id, "sticks3")
        body = {"request_id": "bind", "provider": "gemini", "model": "fake", "wait_for_answer": False}
        self.assertEqual((await asgi_request(self.app, "/v1/sessions", body={**body, "endpoint_id": "missing"}))[0], 404)
        start_gate = asyncio.Event()
        start_gate.set()
        provider = Provider(start_gate)
        provider.send_audio_16k = AsyncMock()
        async with AsyncExitStack() as resources:
            await resources.enter_async_context(self.app.router.lifespan_context(self.app))
            factory = resources.enter_context(patch.object(server, "GeminiLiveProvider", return_value=provider))
            code, started = await asgi_request(self.app, "/v1/sessions", body={**body, "endpoint_id": endpoint.endpoint_id})
            self.assertEqual(code, 202)
            session_id = started["session_id"]
            await wait_until(lambda: self.hub.registry.get(session_id).state == "ready")
            self.assertFalse(await self.hub.set_active_endpoint("sticks3"))
            self.hub.register_endpoint(AsyncMock(), "another")
            self.assertEqual(self.hub.active_endpoint_id, endpoint.endpoint_id)
            stream = backend.captures[0]
            stream.emit(0.5)
            await wait_until(lambda: provider.send_audio_16k.await_count == 1)
            self.assertEqual(len(provider.send_audio_16k.await_args.args[0]), 640)
            callbacks = factory.call_args.args[2]
            await callbacks.on_transcript_metadata(TranscriptUpdate("caller", "before", final=True))
            path = f"/v1/sessions/{session_id}"
            _, before = await asgi_request(self.app, path)

            async with self.hub._lock:
                stream.emit(0.25)
                await wait_until(self.hub._uplink_lock.locked)
                backend.targets = [DesktopTarget(42, "WeChat", "com.tencent.xinWeChat", 202)]
                await wait_until(lambda: endpoint.target.pid == 42 and backend.captures[-1].started)
            stream.emit(0.25)
            backend.captures[-1].emit(0.5)
            await wait_until(lambda: provider.send_audio_16k.await_count == 2)
            self.assertTrue(stream.stopped)
            self.assertIs(self.hub.provider, provider)
            self.assertEqual(self.hub.registry.active.session_id, session_id)
            await callbacks.on_transcript_metadata(TranscriptUpdate("assistant", "after", final=True))
            _, after = await asgi_request(self.app, f"{path}?after_seq={before['next_cursor']}")
            self.assertEqual([event["text"] for event in after["events"]], ["after"])

            await self.hub.broadcast_audio_downlink(b"\x00\x40" * 320)
            await wait_until(lambda: endpoint._playback.queued_frames > 0)
            ws.send_bytes.assert_not_awaited()
            code, stopped = await asgi_request(self.app, f"{path}/stop", body={"request_id": "stop"})
            self.assertEqual((code, stopped["status"]), (200, "flush_completed"))
            self.assertEqual(endpoint._playback.queued_frames, 0)
        for task in (self.hub._pacer_task, self.hub._metrics_task):
            task.cancel()
        await asyncio.gather(self.hub._pacer_task, self.hub._metrics_task, return_exceptions=True)

    async def test_gateway_shutdown_releases_native_streams(self):
        backend = FakeBackend()
        transport = Mock()
        consumer = asyncio.create_task(asyncio.sleep(60))
        protocol = Mock(_consumer=consumer)
        with patch.object(server, "hub", self.hub), patch.object(
            server, "MacOSCaptureEndpoint", partial(MacOSCaptureEndpoint, backend=backend),
        ), patch.object(
            asyncio.get_running_loop(), "create_datagram_endpoint",
            AsyncMock(return_value=(transport, protocol)),
        ):
            async with server.lifespan(server.app):
                await self.hub.start_native_endpoint(1, playback="virtual")
        transport.close.assert_called_once()
        self.assertTrue(consumer.cancelled())
        self.assertTrue(backend.captures[0].stopped)
        backend.playback.stop.assert_called_once()
        self.assertEqual(self.hub.audio_endpoints, {})

    async def test_diagnostics_requires_auth_and_only_reports_key_presence(self):
        path = "/v1/diagnostics"
        secrets = {"OPENAI_API_KEY": "sentinel-openai-real-key", "GEMINI_API_KEY": "sentinel-gemini-real-key"}
        with patch.dict(os.environ, secrets):
            for token in (None, "wrong"):
                code, body = await asgi_request(self.app, path, token=token)
                self.assertEqual(code, 401)
                self.assertFalse(any(secret in json.dumps(body) for secret in (*secrets.values(), TOKEN)))
            code, body = await asgi_request(self.app, path)
            self.assertEqual(code, 200)
            self.assertEqual(body, {"models": {
                "openai": {"key_configured": True}, "gemini": {"key_configured": True},
            }, "any_voice_ready": True})
            self.assertFalse(any(secret in json.dumps(body) for secret in (*secrets.values(), TOKEN)))
            with patch.dict(os.environ, {"GEMINI_API_KEY": "  "}):
                _, body = await asgi_request(self.app, path)
                self.assertIs(body["models"]["gemini"]["key_configured"], False)

    async def test_auth_and_exact_host_origin(self):
        path = "/v1/endpoints"
        for token in (None, "wrong"):
            self.assertEqual((await asgi_request(self.app, path, token=token))[0], 401)
        for host in (None, "rebind.invalid:8767", "127.0.0.1", "127.0.0.1:8765"):
            self.assertEqual((await asgi_request(self.app, path, host=host))[0], 400)
        self.assertEqual((await asgi_request(self.app, path, headers=[(b"host", HOST.encode())]))[0], 400)
        for origin in (b"null", b"http://attacker.invalid", b"http://localhost:8767", b"https://127.0.0.1:8767"):
            self.assertEqual((await asgi_request(self.app, path, headers=[(b"origin", origin)]))[0], 403)
        self.assertEqual((await asgi_request(self.app, path))[0], 200)
        for host in (HOST, "localhost:8767", "[::1]:8767"):
            self.assertEqual((await asgi_request(
                self.app, path, host=host, headers=[(b"origin", f"http://{host}".encode())],
            ))[0], 200)
        with self.assertRaises(ValueError):
            agent_api.create_agent_app(self.hub, token=TOKEN, host="0.0.0.0")

    async def test_session_lifecycle_and_receipts(self):
        desktop = AsyncMock()
        sticks3 = AsyncMock()
        self.hub.register_endpoint(desktop, "desktop")
        self.hub.register_endpoint(sticks3, "sticks3")
        code, endpoints = await asgi_request(self.app, "/v1/endpoints")
        self.assertEqual(code, 200)
        self.assertEqual(endpoints["active_endpoint_id"], "sticks3")
        flags = {ep["id"]: ep["capabilities"] for ep in endpoints["endpoints"]}
        self.assertEqual(set(flags["desktop"]), {
            "full_duplex", "capture", "playback", "process_isolated", "hardware_hook", "dtmf_inband", "flush_ack",
        })
        self.assertFalse(flags["desktop"]["hardware_hook"])
        self.assertTrue(flags["sticks3"]["hardware_hook"])

        start_gate = asyncio.Event()
        provider = Provider(start_gate)
        body = {
            "request_id": "start", "provider": "gemini", "model": "fake", "wait_for_answer": False,
        }
        async with self.app.router.lifespan_context(self.app):
            with patch.object(server, "GeminiLiveProvider", return_value=provider) as factory:
                code, starting = await asyncio.wait_for(asgi_request(self.app, "/v1/sessions", body=body), 2)
                self.assertEqual(code, 202)
                self.assertEqual(starting["state"], "starting")
                self.assertEqual(starting["remote_call_state"], "unknown")
                self.assertEqual(starting["next_cursor"], 0)
                self.assertIn("gate_state", starting)
                self.assertFalse(start_gate.is_set())
                results = await asyncio.gather(*(
                    asgi_request(self.app, "/v1/sessions", body=params)
                    for params in (body, {**body, "request_id": "second"}, {**body, "model": "other"})
                ))
                self.assertEqual(results[0], (202, starting))
                self.assertEqual([code for code, _ in results[1:]], [409, 409])
                session_id = starting["session_id"]
                path = f"/v1/sessions/{session_id}"
                start_gate.set()
                async def wait_ready():
                    while self.hub.registry.get(session_id).state != "ready":
                        await asyncio.sleep(0)
                await asyncio.wait_for(wait_ready(), 2)
                callbacks = factory.call_args.args[2]
                for text in ("first", "second"):
                    await callbacks.on_transcript_metadata(TranscriptUpdate("caller", text, final=True))
                code, first = await asgi_request(self.app, f"{path}?limit=1")
                self.assertEqual(code, 200)
                self.assertEqual((first["state"], first["gate_state"], first["remote_call_state"]), ("ready", "open", "unknown"))
                self.assertFalse(first["provider_sleeping"])
                self.assertEqual((first["provider"], first["model"]), ("gemini", "fake"))
                self.assertTrue(first["has_more"])
                self.assertFalse(first["gap_detected"] or first["text_truncated"])
                _, second = await asgi_request(self.app, f"{path}?after_seq={first['next_cursor']}")
                self.assertEqual([event["text"] for event in second["events"]], ["second"])
                self.assertFalse(second["has_more"])
                self.assertEqual((await asgi_request(self.app, "/v1/sessions/missing"))[0], 404)

                nudge = {"request_id": "n", "text": "verify", "timing": "next_turn"}
                code, unsupported = await asgi_request(self.app, f"{path}/nudges", body={**nudge, "scope": "next_turn"})
                self.assertEqual(code, 422)
                self.assertEqual(unsupported["supported_scopes"], ["session"])
                receipt = await asgi_request(self.app, f"{path}/nudges", body=nudge)
                self.assertEqual((receipt[0], receipt[1]["status"]), (200, "accepted"))
                self.assertEqual(await asgi_request(self.app, f"{path}/nudges", body=nudge), receipt)
                self.assertEqual((await asgi_request(self.app, f"{path}/nudges", body={**nudge, "text": "different"}))[0], 409)
                provider.defer_nudge.assert_awaited_once()

                # Complete the DTMF output boundary without a physical audio endpoint.
                with patch.object(self.hub, "_start_dtmf") as start_dtmf:
                    completion = asyncio.get_running_loop().create_future()
                    start_dtmf.return_value = completion
                    dtmf = {"request_id": "d", "digits": "2#"}
                    with patch.object(agent_api, "_COMMAND_WAIT", 0.05):
                        code, pending = await asgi_request(self.app, f"{path}/dtmf", body=dtmf)
                    self.assertEqual((code, pending["status"]), (202, "accepted"))
                    completion.set_result("forwarded")
                    code, tone = await asgi_request(self.app, f"{path}/dtmf", body=dtmf)
                    start_dtmf.assert_called_once()
                self.assertEqual((code, tone["status"]), (200, "forwarded"))
                code, stopped = await asgi_request(self.app, f"{path}/stop", body={"request_id": "end"})
                self.assertEqual((code, stopped["status"]), (200, "flush_sent"))
                self.assertEqual(self.hub.registry.get(session_id).state, "stopped")
                self.assertEqual(self.hub.registry.get(session_id).remote_call_state, "unknown")
                provider.stop.assert_awaited_once()
                self.assertFalse(any('"type": "hook"' in call.args[0] for call in sticks3.send_text.await_args_list))

                hook = {"request_id": "h", "action": "pulse"}
                self.assertEqual((await asgi_request(self.app, "/v1/endpoints/desktop/call-control", body=hook))[0], 422)
                result = await asgi_request(self.app, "/v1/endpoints/sticks3/call-control", body=hook)
                self.assertEqual((result[0], result[1]["status"]), (200, "forwarded"))
                self.assertEqual(await asgi_request(self.app, "/v1/endpoints/sticks3/call-control", body=hook), result)
                self.assertEqual((await asgi_request(self.app, "/v1/endpoints/sticks3/call-control", body={**hook, "action": "answer"}))[0], 409)
                self.assertEqual(sum('"type": "hook"' in call.args[0] for call in sticks3.send_text.await_args_list), 1)

    async def test_sse_history_live_replay_and_keepalive(self):
        session = self.hub.registry.start("openai", "fake")
        path = f"/v1/sessions/{session.session_id}/events?after_seq=0"
        store = self.hub.registry.transcripts(session.session_id)
        store.ingest(TranscriptUpdate("caller", "past", final=True))
        chunks = asyncio.Queue()

        async def send(message):
            await chunks.put(message)

        async def next_frame():
            return (await asyncio.wait_for(chunks.get(), 2))["body"].decode()

        with patch.object(agent_api, "_SSE_KEEPALIVE", 0.02):
            task = asyncio.create_task(asgi_request(self.app, path, send=send))
            try:
                response = await asyncio.wait_for(chunks.get(), 2)
                self.assertIn((b"content-type", b"text/event-stream; charset=utf-8"), response["headers"])
                self.assertIn("id: 1\nevent: transcript", await next_frame())
                store.ingest(TranscriptUpdate("assistant", "实时", final=True))
                self.assertIn('"text":"实时"', await next_frame())
                self.assertEqual(await next_frame(), ": keepalive\n\n")
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            task = asyncio.create_task(asgi_request(
                self.app, path, headers=[(b"last-event-id", b"1")], send=send,
            ))
            try:
                self.assertEqual((await asyncio.wait_for(chunks.get(), 2))["status"], 200)
                self.assertIn("id: 2\n", await next_frame())
            finally:
                self.app.state.close_event_streams()
                await asyncio.wait_for(task, 2)

    async def test_sse_overflow_disconnect_preserves_store(self):
        session = self.hub.registry.start("openai", "fake")
        path = f"/v1/sessions/{session.session_id}"
        store = self.hub.registry.transcripts(session.session_id)
        store.ingest(TranscriptUpdate("caller", "first", final=True))
        sending = asyncio.Event()
        release = asyncio.Event()
        sent = []

        async def send(message):
            if message.get("body"):
                sending.set()
                await release.wait()
                sent.append(message["body"])

        with patch.object(agent_api, "_SSE_QUEUE_SIZE", 2):
            task = asyncio.create_task(asgi_request(self.app, f"{path}/events", send=send))
            try:
                await asyncio.wait_for(sending.wait(), 2)
                for number in range(2, 6):
                    store.ingest(TranscriptUpdate("caller", str(number), final=True))
                release.set()
                await asyncio.wait_for(task, 2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(len(sent), 1)
        _, replay = await asgi_request(self.app, f"{path}?after_seq=1")
        self.assertEqual([event["seq"] for event in replay["events"]], [2, 3, 4, 5])

    async def test_sse_send_deadline_releases_subscription(self):
        session = self.hub.registry.start("openai", "fake")
        store = self.hub.registry.transcripts(session.session_id)
        store.ingest(TranscriptUpdate("caller", "first", final=True))
        sent_headers = asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.start":
                sent_headers.set()
            else:
                await asyncio.Future()

        with patch.object(agent_api, "_SSE_SEND_TIMEOUT", 0.02):
            await asyncio.wait_for(asgi_request(
                self.app, f"/v1/sessions/{session.session_id}/events", send=send,
            ), 2)
        self.assertTrue(sent_headers.is_set())
        self.assertFalse(store._subscribers)


def available_ports():
    # Reserve LAN TCP/UDP and a distinct Agent TCP while choosing the numbers.
    with ExitStack() as stack:
        for _ in range(30):
            lan = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
            lan_port = lan.getsockname()[1]
            udp = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            try:
                udp.bind(("127.0.0.1", lan_port + 1))
            except OSError:
                continue
            agent = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
            return lan_port, agent.getsockname()[1]
    raise RuntimeError("No pair of temporary gateway ports available")


async def http_get(port, path):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write((
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Authorization: Bearer {TOKEN}\r\nConnection: close\r\n\r\n"
        ).encode())
        await writer.drain()
        headers, content = (await reader.read()).split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(content)
    finally:
        writer.close()
        await writer.wait_closed()


class DualServerTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def config(lan, agent):
        return {
            "GATEWAY_HOST": "127.0.0.1", "GATEWAY_PORT": str(lan), "AGENT_API_HOST": "127.0.0.1",
            "AGENT_API_PORT": str(agent), "AGENT_API_TOKEN": TOKEN,
        }

    async def test_same_process_loop_and_registry(self):
        lan, agent = available_ports()
        hub = server.CallHub()
        session = hub.registry.start("openai", "shared-model")
        hub.register_endpoint(AsyncMock(), "shared-endpoint")
        loop = asyncio.get_running_loop()
        observed_apps = []
        create = agent_api.create_agent_app

        def capture(hub_arg, **kwargs):
            self.assertIs(hub_arg, hub)
            self.assertIs(asyncio.get_running_loop(), loop)
            app = create(hub_arg, **kwargs)
            observed_apps.append(app)
            return app

        stop = asyncio.Event()
        with patch.dict(os.environ, self.config(lan, agent)), patch.object(server, "hub", hub), patch.object(
            agent_api, "create_agent_app", side_effect=capture,
        ):
            task = asyncio.create_task(server.serve_gateway(shutdown_event=stop))

            async def read_agent():
                while not task.done():
                    try:
                        return await http_get(agent, "/v1/endpoints")
                    except OSError:
                        await asyncio.sleep(0.01)
                await task
                self.fail("Gateway exited before listening")

            try:
                code, endpoints = await asyncio.wait_for(read_agent(), 5)
                self.assertEqual(code, 200)
                self.assertEqual(endpoints["active_endpoint_id"], "shared-endpoint")
                self.assertIs(observed_apps[0].state.registry, hub.registry)
                self.assertIs(hub.udp_transport._loop, loop)
                self.assertEqual((await http_get(lan, "/v1/endpoints"))[0], 404)
                self.assertEqual((await http_get(agent, f"/v1/sessions/{session.session_id}"))[1]["model"], "shared-model")
            finally:
                stop.set()
                await asyncio.wait_for(task, 5)
            self.assertIsNone(hub.udp_transport)
            for port in (lan, agent):
                with self.assertRaises(OSError):
                    await asyncio.open_connection("127.0.0.1", port)

    async def test_failed_agent_bind_releases_lan_without_starting_udp(self):
        lan, agent = available_ports()
        with socket.create_server(("127.0.0.1", agent)), patch.dict(os.environ, self.config(lan, agent)):
            with self.assertRaises(OSError):
                await server.serve_gateway()
        with socket.create_server(("127.0.0.1", lan)), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.bind(("127.0.0.1", lan + 1))
