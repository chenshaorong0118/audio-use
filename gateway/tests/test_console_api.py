"""Console discovery, strict local desktop boundary, and UI WebSocket contracts."""

import asyncio
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["AUDIO_USE_DISABLE_LOGS"] = "1"

import agent_api
import desktop_control
import server
from endpoints.base import EndpointCapabilities
from endpoints.native_desktop import AmbiguousTarget, CaptureUnavailable, DesktopTarget, TargetNotFound
from endpoints.windows_capture import ProcessCaptureUnavailable
from providers import SessionConfig
from telemetry import CallTelemetry


class ConsoleApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hub = server.CallHub()
        self.patcher = patch.object(server, "hub", self.hub)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app, client=("127.0.0.1", 12345)),
            base_url="http://localhost:8765",
        )
        self.addAsyncCleanup(self.client.aclose)
        self.addAsyncCleanup(self.cleanup_hub)

    async def cleanup_hub(self):
        await self.hub.stop_session()
        await self.hub.stop_native_endpoints()
        tasks = [task for task in (self.hub._pacer_task, self.hub._metrics_task, self.hub._ui_telemetry_task,
                                  *self.hub._ui_audio_tasks.values()) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.hub.telemetry.close()

    async def test_provider_routes_and_defaults_do_not_disclose_keys(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "private-key-value"}):
            response = await self.client.get("/api/providers")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.json()["providers"]), 6)
            self.assertNotIn("private-key-value", response.text)
            defaults = (await self.client.get("/api/defaults")).json()
            self.assertTrue(defaults["desktop_local_allowed"])
            self.assertEqual(defaults["providers"], response.json()["providers"])
            app = agent_api.create_agent_app(self.hub, token="test-token")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8767") as agent:
                self.assertEqual((await agent.get("/v1/providers")).status_code, 401)
                result = await agent.get("/v1/providers", headers={"Authorization": "Bearer test-token"})
                self.assertEqual(result.json(), response.json())

    async def test_desktop_guard_accepts_loopback_hosts_and_exact_origins(self):
        with patch.object(server, "desktop_doctor", return_value={"safe": True}) as doctor:
            for peer, host in (("127.0.0.1", "localhost:8765"), ("127.0.0.1", "127.0.0.1:8765"),
                               ("::1", "[::1]:8765"), ("127.0.0.1", "localhost")):
                for origin in (None, "http://"+host):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=server.app, client=(peer, 123)), base_url="http://"+host,
                    ) as client:
                        headers = {} if origin is None else {"Origin": origin}
                        result = await client.get("/api/desktop/doctor", headers=headers)
                        self.assertEqual(result.status_code, 200, (peer, host, origin, result.text))
            self.assertEqual(doctor.call_count, 8)

    async def test_guard_rejects_remote_bad_host_origin_duplicates_and_spoofed_forwarding(self):
        cases = [
            ("192.168.1.2", [("Host", "localhost:8765")]),
            ("127.0.0.2", [("Host", "localhost:8765")]),
            ("127.0.0.1", [("Host", "attacker.test")]),
            ("127.0.0.1", [("Host", "[::1")]),
            ("127.0.0.1", [("Host", "localhost:bad")]),
            ("127.0.0.1", [("Host", "localhost.attacker.test")]),
            ("127.0.0.1", [("Host", "user@localhost:8765")]),
            ("127.0.0.1", [("Host", "localhost:99999")]),
            ("127.0.0.1", [("Host", "localhost:0")]),
            ("127.0.0.1", [("Host", "localhost:8765"), ("Host", "localhost:8765")]),
            ("127.0.0.1", [("Host", "localhost:8765"), ("Origin", "null")]),
            ("127.0.0.1", [("Host", "localhost:8765"), ("Origin", "https://localhost:8765")]),
            ("127.0.0.1", [("Host", "localhost:8765"), ("Origin", "http://127.0.0.1:8765")]),
            ("127.0.0.1", [("Host", "localhost:8765"), ("Origin", "http://localhost:8765"), ("Origin", "http://localhost:8765")]),
            ("192.168.1.2", [("Host", "localhost:8765"), ("X-Forwarded-For", "127.0.0.1")]),
        ]
        with patch.object(server, "desktop_doctor") as doctor, patch.object(self.hub, "start_native_endpoint") as start:
            for peer, headers in cases:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=server.app, client=(peer, 123)), base_url="http://localhost:8765",
                ) as client:
                    for path in ("doctor", "targets", "start", "stop"):
                        response = await client.request("POST" if path in ("start", "stop") else "GET",
                                                        "/api/desktop/"+path, headers=headers)
                        self.assertEqual(response.status_code, 403, (peer, headers, path))
            doctor.assert_not_called()
            start.assert_not_called()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app, client=("192.168.1.2", 123)), base_url="http://localhost:8765",
        ) as client:
            self.assertFalse((await client.get("/api/defaults")).json()["desktop_local_allowed"])

    async def test_guard_rejects_missing_host_or_client(self):
        for client in (None, ("127.0.0.1", 1)):
            request = httpx.Request("GET", "http://localhost/api/desktop/doctor")
            del request.headers["host"]
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app, client=client)) as http:
                self.assertEqual((await http.send(request)).status_code, 403)

    async def test_targets_doctor_offload_and_safe_errors(self):
        event_thread = threading.get_ident()
        def targets(preset):
            self.assertNotEqual(threading.get_ident(), event_thread)
            self.assertEqual(preset, "wechat")
            return [DesktopTarget(23, "WeChat")]
        with patch.object(server, "platform_targets", side_effect=targets):
            response = await self.client.get("/api/desktop/targets?preset=wechat")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["targets"][0]["pid"], 23)
        self.assertEqual(response.json()["presets"], ["wechat", "phone", "meeting"])
        for error, status in ((ValueError("bad"), 422), (CaptureUnavailable("missing"), 503)):
            with patch.object(server, "platform_targets", side_effect=error):
                self.assertEqual((await self.client.get("/api/desktop/targets")).status_code, status)

    async def test_native_start_and_stop_shared_validation(self):
        endpoint = Mock(endpoint_id="native-test", capabilities=EndpointCapabilities(capture=True, playback=True))
        endpoint.snapshot.return_value = {"id": "native-test", "capture_mode": "process"}
        with patch.object(self.hub, "start_native_endpoint", AsyncMock(return_value=endpoint)) as start, patch.object(
            desktop_control, "windows_capture_platform", return_value=False,
        ):
            for selector in ({"pid": 23}, {"target": "WeChat"}, {"preset": "wechat"}):
                result = await self.client.post("/api/desktop/start", json={**selector, "playback_device": "AudioUse Virtual Sink"})
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.json()["endpoint_id"], "native-test")
                start.assert_awaited_with(next(iter(selector.values())), playback="AudioUse Virtual Sink")
            for body in ({}, {"pid": True}, {"pid": 0}, {"pid": 1,"preset":"wechat"}, {"target": " "},
                         {"preset": "bad"}, {"pid": 1, "playback_device": True}, {"pid":1,"allow_system_loopback":"true"},
                         {"pid":1,"unknown":True}, {"pid":1,"allow_system_loopback":True}):
                self.assertEqual((await self.client.post("/api/desktop/start", json=body)).status_code, 422, body)
        with patch.object(self.hub, "unregister_native_endpoint", AsyncMock(return_value=True)) as stop:
            response = await self.client.post("/api/desktop/stop", json={"endpoint_id":"native-test"})
            self.assertEqual(response.json(), {"endpoint_id":"native-test", "status":"stopped"})
            stop.assert_awaited_once_with("native-test")
        with patch.object(self.hub, "unregister_native_endpoint", AsyncMock(return_value=False)):
            self.assertEqual((await self.client.post("/api/desktop/stop", json={"endpoint_id":"missing"})).status_code, 404)
        for body in ({}, {"endpoint_id":False}, {"endpoint_id":" "}, {"endpoint_id":"x","pid":1}):
            self.assertEqual((await self.client.post("/api/desktop/stop", json=body)).status_code, 422)

    async def test_console_native_lifecycle_registers_real_endpoint_with_fake_audio(self):
        from endpoints.macos_capture import MacOSCaptureEndpoint
        from gateway.tests.test_macos_capture import FakeBackend
        backend = FakeBackend()
        created = []

        def create(target, **kwargs):
            endpoint = MacOSCaptureEndpoint(target, backend=backend, **kwargs)
            created.append(endpoint)
            return endpoint

        with patch.object(server, "MacOSCaptureEndpoint", side_effect=create), patch.object(
            desktop_control, "windows_capture_platform", return_value=False,
        ):
            result = await self.client.post("/api/desktop/start", json={
                "pid": 1, "playback_device": "AudioUse Virtual Sink",
            })
        self.assertEqual(result.status_code, 200, result.text)
        endpoint_id = result.json()["endpoint_id"]
        self.assertIs(self.hub.active_native_endpoint, created[0])
        self.assertTrue(result.json()["capabilities"]["full_duplex"])
        self.assertEqual(result.json()["playback_device"], "AudioUse Virtual Sink")
        stopped = await self.client.post("/api/desktop/stop", json={"endpoint_id": endpoint_id})
        self.assertEqual(stopped.status_code, 200)
        self.assertNotIn(endpoint_id, self.hub.audio_endpoints)
        self.assertTrue(backend.captures[0].stopped)
        backend.playback.stop.assert_called_once()

    async def test_windows_start_registers_and_requires_explicit_loopback_consent(self):
        endpoint = Mock(endpoint_id="win", capabilities=EndpointCapabilities(capture=True))
        endpoint.snapshot.return_value = {"id":"win", "capture_mode":"system_loopback"}
        with patch.object(desktop_control, "windows_capture_platform", return_value=True), patch.object(
            desktop_control, "create_windows_endpoint", return_value=endpoint,
        ) as factory, patch.object(self.hub, "register_native_endpoint", AsyncMock()) as register:
            response = await self.client.post("/api/desktop/start", json={"pid":23, "allow_system_loopback":True})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(factory.call_args.kwargs["allow_system_loopback"])
            register.assert_awaited_once_with(endpoint)
        for error, code in ((TargetNotFound("not found"),404), (AmbiguousTarget("ambiguous"),409),
                            (CaptureUnavailable("missing"),503), (ProcessCaptureUnavailable("unavailable"),503),
                            (RuntimeError("secret internal detail"),503)):
            with patch.object(self.hub, "start_native_endpoint", AsyncMock(side_effect=error)), patch.object(
                desktop_control, "windows_capture_platform", return_value=False,
            ):
                result = await self.client.post("/api/desktop/start", json={"pid":1})
                self.assertEqual(result.status_code, code)
                self.assertNotIn("secret internal detail", result.text)

    async def test_agent_start_options_forwarded_and_invalid_rejected(self):
        app = agent_api.create_agent_app(self.hub, token="test-token")
        async def start(cfg, **kwargs):
            session = self.hub.registry.start(cfg.provider, cfg.model)
            kwargs["on_reserved"](session)
        with patch.object(self.hub, "start_session", AsyncMock(side_effect=start)) as start_session:
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost:8767",
                headers={"Authorization":"Bearer test-token"},
            ) as client:
                options = {"tts_backend":"custom", "dom_transcript_sync":True, "rate":1.0}
                body = {"request_id":"options", "provider":"gemini", "model":"test", "options":options}
                result = await client.post("/v1/sessions", json=body)
                self.assertEqual(result.status_code, 202)
                self.assertEqual(start_session.call_args.args[0].options, options)
                for value in ([], None, {"nested":{}}, {"long":"x"*2049}):
                    self.assertEqual((await client.post("/v1/sessions", json={**body,"options":value})).status_code,422)
                self.assertEqual((await client.post("/v1/sessions", json={**body,"provider":"web_chatgpt"})).status_code,422)

    async def test_ui_init_active_metadata_start_options_and_nudge_timing(self):
        self.hub.provider = Mock(stop=AsyncMock())
        self.hub.active_cfg = SessionConfig("gemini","active-model","Puck","prompt")
        session = self.hub.registry.start("gemini","active-model")
        ws = AsyncMock()
        ws.receive.side_effect = [
            {"text":json.dumps({"cmd":"nudge","text":"later","timing":"next_turn","scope":"session"})},
            {"text":json.dumps({"cmd":"nudge","text":"now"})},
            {"text":json.dumps({"cmd":"start","provider":"openai","model":"test","options":{"speaker":"custom"}})},
            {"type":"websocket.disconnect"},
        ]
        with patch.object(self.hub,"submit_nudge",AsyncMock()) as nudge, patch.object(self.hub,"start_session",AsyncMock()) as start:
            await server.ws_ui(ws)
        init = json.loads(ws.send_text.call_args_list[0].args[0])
        self.assertEqual((init["provider"],init["model"],init["voice"]),("gemini","active-model","Puck"))
        self.assertTrue(init["session_active"])
        self.assertEqual(nudge.call_args_list[0].kwargs,{"timing":"next_turn","scope":"session"})
        self.assertEqual(nudge.call_args_list[1].kwargs,{"timing":"now","scope":"session"})
        self.assertEqual(nudge.call_args_list[0].args[0], session.session_id)
        self.assertEqual(start.call_args.args[0].options,{"speaker":"custom"})
        self.assertFalse(self.hub.telemetry.live_enabled)
        self.assertIsNone(self.hub._ui_telemetry_task)

    async def test_live_telemetry_single_task_and_idle_cleanup(self):
        self.assertIsNone(self.hub._ui_telemetry_task)
        self.assertFalse(self.hub.telemetry.live_enabled)
        ws, second = AsyncMock(), AsyncMock()
        self.hub.register_endpoint(AsyncMock(), "sticks3")
        self.hub.register_ui(ws)
        telemetry_task = self.hub._ui_telemetry_task
        self.hub.register_ui(second)
        self.assertIs(self.hub._ui_telemetry_task, telemetry_task)
        pcm = b"\x00\x20"*320
        self.hub.telemetry.on_uplink_frame("sticks3",pcm,8192)
        self.hub.telemetry.on_downlink_frame_sent("sticks3",pcm,0,640,True)
        self.hub.telemetry.on_downlink_frame_sent("sticks3",pcm,0,640,False)
        self.hub.telemetry.on_flush(0)
        self.hub._out_buf.extend(pcm)
        await asyncio.sleep(1.05)
        payload = next(json.loads(call.args[0]) for call in ws.send_text.call_args_list if json.loads(call.args[0])["type"]=="telemetry")
        self.assertEqual(payload["uplink_rms"],8192)
        self.assertEqual(payload["downlink_rms"],8192)
        self.assertGreater(payload["uplink_fps"],0)
        self.assertEqual((payload["tx_fail"],payload["flushes"],payload["pacer_queue_ms"]),(1,1,20))
        self.assertEqual((payload["active_endpoint_id"],payload["active_endpoint_type"]),("sticks3","hardware"))
        audio_tasks=list(self.hub._ui_audio_tasks.values())
        self.hub.unregister_ui(ws)
        self.assertFalse(telemetry_task.done())
        self.hub.unregister_ui(second)
        await asyncio.gather(telemetry_task,*audio_tasks,return_exceptions=True)
        self.assertTrue(telemetry_task.cancelled())
        self.assertFalse(self.hub.telemetry.live_enabled)


class DesktopDoctorTests(unittest.TestCase):
    def test_missing_optional_dependencies_never_crash(self):
        with patch.dict(sys.modules,{"sounddevice":None,"catap":None,"comtypes":None}), patch("agent.doctor._audio_devices",return_value="unknown"):
            result=desktop_control.desktop_doctor()
        self.assertEqual(result["playback_devices"],[])
        self.assertFalse(result["native_capture_ready"])
        self.assertIsNone(result["recommended_playback_device"])
        json.dumps(result)

    def test_driver_pair_fallbacks_and_playback_recommendation(self):
        from agent.doctor import _AudioDevice
        devices=[_AudioDevice("AudioUse Virtual Mic","AudioUseVirtualMic_UID","recording"),
                 _AudioDevice("AudioUse Virtual Sink","AudioUseVirtualSink_UID","playback"),
                 _AudioDevice("BlackHole 2ch","blackhole","duplex")]
        audio=SimpleNamespace(query_devices=lambda:[{"name":"Speakers","max_output_channels":2},
                                                    {"name":"AudioUse Virtual Sink","max_output_channels":2}])
        with patch("platform.system",return_value="Darwin"), patch.dict(sys.modules,{"sounddevice":audio}), patch("agent.doctor._audio_devices",return_value=devices), patch(
            "agent.doctor._os_status", return_value={"platform":"Darwin","native_process_capture_supported":True},
        ), patch("agent.doctor._has_module",return_value=True):
            result=desktop_control.desktop_doctor()
        self.assertTrue(result["audiouse_pair_ready"])
        self.assertEqual(result["fallback_drivers"],["blackhole"])
        self.assertEqual(result["recommended_playback_device"],1)
        self.assertTrue(result["native_capture_ready"])
        self.assertEqual(result["install_hint"].splitlines(), [
            "在仓库根目录执行：", "cd drivers/macos-virtual-mic && ./build.sh && sudo ./install.sh",
        ])

    def test_windows_cable_recommendation_and_secret_redaction(self):
        from agent.doctor import _AudioDevice
        devices = [_AudioDevice("CABLE Input (VB-Audio Virtual Cable)", "render", "playback"),
                   _AudioDevice("CABLE Output (VB-Audio Virtual Cable)", "record", "recording")]
        audio = SimpleNamespace(query_devices=lambda: [
            {"name": "CABLE Input (VB-Audio Virtual Cable)", "max_output_channels": 2},
            {"name": "device-private-key", "max_output_channels": 2},
        ])
        with patch("platform.system",return_value="Windows"), patch.dict(sys.modules, {"sounddevice": audio}), patch.dict(os.environ, {"OPENAI_API_KEY": "private-key"}), patch(
            "agent.doctor._audio_devices", return_value=devices,
        ), patch("agent.doctor._os_status", return_value={"platform": "Windows", "native_process_capture_supported": True}), patch(
            "agent.doctor._has_module", return_value=True,
        ):
            result = desktop_control.desktop_doctor()
        self.assertFalse(result["audiouse_pair_ready"])
        self.assertEqual(result["fallback_drivers"], ["vb_cable"])
        self.assertEqual(result["recommended_playback_device"], 0)
        self.assertNotIn("private-key", json.dumps(result))
        self.assertEqual(result["install_hint"].splitlines(), [
            "安装 VB-CABLE：https://vb-audio.com/Cable/", "安装后重启音频 App。",
        ])

    def test_live_meter_does_no_extra_audio_work_without_console(self):
        with tempfile.TemporaryDirectory() as directory:
            telemetry = CallTelemetry(Path(directory), enabled=False)
            with patch("telemetry.pcm16_rms") as rms:
                telemetry.on_live_downlink(b"\x00\x20" * 320)
            rms.assert_not_called()
            # Session diagnostics and window metrics sample successful sends
            # even when the optional live console meter is disabled.
            with patch("telemetry.pcm16_rms", return_value=8192) as rms:
                telemetry.on_downlink_frame_sent("test", b"\x00\x20" * 320, 0, 0, True)
            rms.assert_called_once_with(b"\x00\x20" * 320)
            self.assertEqual(telemetry.recent_downlink_rms(), 8192)

    def test_live_meter_silence_expires_independent_of_metrics_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            telemetry=CallTelemetry(Path(directory),enabled=False)
            with patch("telemetry.time.monotonic",return_value=10):
                telemetry.start_live()
                telemetry.on_uplink_frame("test",b"\x00\x20"*320,8192)
            with patch("telemetry.time.monotonic",return_value=12):
                result=telemetry.live_snapshot()
        self.assertEqual(result["uplink_rms"],0)
        self.assertEqual(result["uplink_fps"],0.5)
