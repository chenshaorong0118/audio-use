"""Lifecycle races and hostile transport inputs, using only synthetic data."""
import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

os.environ['AUDIO_USE_DISABLE_LOGS'] = '1'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
from providers import LiveProvider, SessionConfig
from test_call_gate import websocket, command, PCM


class HardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hub = server.CallHub()
        self.hub.telemetry = Mock()
        self.hub._out_event = asyncio.Event()
        self.hub._ensure_pacer = Mock()
        self.provider = Mock(spec=LiveProvider)
        def factory(key, cfg, cbs):
            self.provider.cbs = cbs
            return self.provider
        patches = [patch.object(server, 'hub', self.hub),
                   patch.object(server, 'GeminiLiveProvider', side_effect=factory),
                   patch.dict(os.environ, {'GATEWAY_TOKEN':''})]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.cfg = SessionConfig('gemini','model','','')
        self.addAsyncCleanup(self.cleanup_tasks)

    async def cleanup_tasks(self):
        tasks = [*self.hub._ui_audio_tasks.values(), self.hub._pacer_task, self.hub._metrics_task]
        for task in filter(None, tasks): task.cancel()
        await asyncio.gather(*filter(None,tasks), return_exceptions=True)
        if self.hub._udp_flush_handle: self.hub._udp_flush_handle.cancel()

    async def test_manual_and_auto_reconnect_cannot_release_audio_after_stop_or_rearm(self):
        for trigger in ('manual','auto_speech'):
            for operation in ('stop_session','arm_call'):
                with self.subTest(trigger=trigger, operation=operation):
                    await self.hub.start_session(self.cfg, ai_speak_first=True)
                    await self.provider.cbs.on_disconnect('1008 inactivity')
                    entered, resume = asyncio.Event(), asyncio.Event()
                    async def blocked():
                        entered.set()
                        await resume.wait()
                    self.provider.start.side_effect = blocked
                    activation = asyncio.create_task(self.hub.activate_call(trigger, preroll=PCM))
                    await entered.wait()
                    change = asyncio.create_task(getattr(self.hub, operation)())
                    await asyncio.sleep(0)
                    resume.set()
                    self.assertFalse(await asyncio.wait_for(activation, .5))
                    await asyncio.wait_for(change, .5)
                    self.assertEqual(self.hub.call_state, 'idle' if operation == 'stop_session' else 'armed')
                    self.provider.send_audio_16k.assert_not_awaited()
                    self.provider.send_text_nudge.assert_not_awaited()
                    self.provider.start.side_effect = None

    async def test_stop_during_initial_start_does_not_publish_active_or_nudge(self):
        entered, resume = asyncio.Event(), asyncio.Event()
        async def blocked():
            entered.set()
            await resume.wait()
        self.provider.start.side_effect = blocked
        ui = websocket()
        self.hub.ui_clients.add(ui)
        starting = asyncio.create_task(self.hub.start_session(self.cfg, wait_for_answer=False, ai_speak_first=True))
        await entered.wait()
        stop = asyncio.create_task(self.hub.stop_session())
        await asyncio.sleep(0)
        resume.set()
        await asyncio.wait_for(asyncio.gather(starting, stop), .5)
        self.assertIsNone(self.hub.provider)
        self.provider.send_text_nudge.assert_not_awaited()
        self.assertFalse(any(json.loads(call.args[0]).get('active') for call in ui.send_text.call_args_list))

    async def test_cancelled_start_cleans_provider(self):
        entered = asyncio.Event()
        async def blocked():
            entered.set()
            await asyncio.Event().wait()
        self.provider.start.side_effect = blocked
        task = asyncio.create_task(self.hub.start_session(self.cfg))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertIsNone(self.hub.provider)
        self.assertEqual(self.hub.call_state, 'idle')
        self.provider.stop.assert_awaited_once()

    async def test_concurrent_uplink_is_serial_and_cannot_cross_rearm(self):
        await self.hub.start_session(self.cfg, wait_for_answer=False)
        entered, resume = asyncio.Event(), asyncio.Event()
        async def blocked(_):
            entered.set()
            await resume.wait()
        self.provider.send_audio_16k.side_effect = blocked
        first = asyncio.create_task(self.hub.forward_uplink(PCM))
        await entered.wait()
        second = asyncio.create_task(self.hub.forward_uplink(PCM))
        arm = asyncio.create_task(self.hub.arm_call())
        await asyncio.sleep(0)
        resume.set()
        await asyncio.wait_for(asyncio.gather(first, second, arm), .5)
        self.assertEqual(self.provider.send_audio_16k.await_count, 1)
        self.assertEqual(self.hub.call_state, 'armed')

    async def test_invalid_ui_and_device_frames_do_not_close_handler(self):
        invalid = ['{', 'null','[]','12','"hello"','{"cmd":[]}',
                   '{"cmd":"monitor","enabled":"false"}',
                   '{"cmd":"start","provider":"gemini","model":[]}',
                   '{"cmd":"start","provider":"gemini","model":"m","wait_for_answer":"false"}',
                   '{"cmd":"start","provider":"gemini","model":"m","language":"bogus"}',
                   '{"cmd":"start","provider":"gemini","model":"m","gate_mode":"bogus"}',
                   '{"cmd":"hook","action":"bogus"}', '{"cmd":"dtmf","digits":"1"' ,
                   '{"cmd":"dtmf","digits":"' + ',' * 65 + '"}',
                   '{"cmd":"nudge","text":null}', '{"cmd":"bogus"}',
                   '{"cmd":"monitor","enabled":NaN}']
        ws = websocket([*({'text':raw} for raw in invalid),
                        command('start', provider='gemini', model='m'), command('call_answered')])
        await server.ws_ui(ws)
        self.assertEqual(self.hub.call_state, 'live')
        self.assertGreaterEqual(sum('Error:' in call.args[0] for call in ws.send_text.call_args_list),len(invalid))
        ws = websocket([*({'text':raw} for raw in invalid),
                        {'text':json.dumps({'type':'status','mic_active':'false'})},
                        {'text':json.dumps({'type':'status','mic_active':True})}])
        await server.ws_device(ws, token='', id='sticks3')
        self.hub.telemetry.on_heartbeat.assert_called_once()

    async def test_downlink_buffer_cap_and_invalid_binary_boundaries(self):
        await self.hub.broadcast_audio_downlink(b'\x12\x34' * (server.MAX_OUT_BYTES))
        self.assertEqual(len(self.hub._out_buf), server.MAX_OUT_BYTES)
        expected = bytes(self.hub._out_buf)
        await self.hub.broadcast_audio_downlink(PCM)
        self.assertEqual(self.hub._out_buf, expected)
        await self.hub.start_session(self.cfg, wait_for_answer=False)
        ws = websocket([{'bytes':b'\x01\xff'}, {'bytes':b'\x01'+bytes(server.MAX_WS_PAYLOAD+2)}, {'bytes':b'\x01'+PCM}])
        await server.ws_ui(ws)
        self.provider.send_audio_16k.assert_awaited_once()

    async def test_lifespan_cleanup_survives_provider_stop_failure(self):
        await self.hub.start_session(self.cfg)
        self.provider.stop.side_effect = RuntimeError('broken close')
        self.hub._pacer_task = asyncio.create_task(asyncio.Event().wait())
        self.hub._metrics_task = asyncio.create_task(asyncio.Event().wait())
        self.hub.register_ui(websocket())
        consumer = asyncio.create_task(asyncio.Event().wait())
        tasks = [consumer,self.hub._pacer_task,self.hub._metrics_task,*self.hub._ui_audio_tasks.values()]
        transport = Mock()
        protocol = SimpleNamespace(_consumer=consumer)
        loop = asyncio.get_running_loop()
        with patch.object(loop,'create_datagram_endpoint',AsyncMock(return_value=(transport,protocol))):
            with self.assertRaisesRegex(RuntimeError,'broken close'):
                async with server.lifespan(server.app): pass
        self.assertTrue(all(task.done() for task in tasks))
        transport.close.assert_called_once()
        self.hub.telemetry.close.assert_called_once()
        self.assertFalse(self.hub._ui_audio_tasks)

    async def test_udp_rejects_unknown_peers_and_bad_frames_and_survives_frame_failure(self):
        protocol = server.UdpAudioProtocol(asyncio.get_running_loop())
        header = server.UDP_AUDIO_HDR.pack(server.UDP_MAGIC,server.UDP_TYPE_UPLINK,0,1)
        try:
            protocol.datagram_received(header + PCM, ('192.0.2.5',1234))
            self.assertFalse(self.hub.udp_peers)
            self.hub.register_endpoint(websocket(),'sticks3')
            for raw in (header, header+b'x',header+PCM+b'x',b'bad'):
                protocol.datagram_received(raw,('127.0.0.1',1234))
            self.assertFalse(self.hub.udp_peers)
            self.hub.forward_uplink = AsyncMock(side_effect=[RuntimeError('bad frame'),None])
            for _ in range(2): protocol.datagram_received(header+PCM,('127.0.0.1',1234))
            await asyncio.wait_for(protocol._uplink_q.join(),.5)
            self.assertEqual(self.hub.forward_uplink.await_count,2)
            self.assertFalse(protocol._consumer.done())
        finally:
            protocol._consumer.cancel()
            await asyncio.gather(protocol._consumer,return_exceptions=True)

    async def test_endpoint_switch_invalidates_queued_audio_and_disconnect_removes_udp_peer(self):
        await self.hub.start_session(self.cfg, wait_for_answer=False)
        old = websocket()
        self.hub.register_endpoint(old,'sticks3')
        self.hub.register_endpoint(websocket(),'desktop')
        generation = self.hub._call_generation
        await self.hub.set_active_endpoint('desktop')
        await self.hub.forward_uplink(PCM,generation)
        self.provider.send_audio_16k.assert_not_awaited()
        self.hub.udp_peers['sticks3'] = ('127.0.0.1',1)
        self.hub.unregister_endpoint('sticks3',old)
        self.assertNotIn('sticks3',self.hub.udp_peers)

    async def test_concurrent_uplink_during_reconnect_is_dropped_when_stop_wins(self):
        from test_answer_detector import speech
        await self.hub.start_session(self.cfg)
        await self.provider.cbs.on_disconnect('1008 inactivity')
        entered, resume = asyncio.Event(), asyncio.Event()
        async def reconnect():
            entered.set()
            await resume.wait()
        self.provider.start.side_effect = reconnect
        first = asyncio.create_task(self.hub.forward_uplink(speech(.6)))
        await asyncio.wait_for(entered.wait(), .5)
        second = asyncio.create_task(self.hub.forward_uplink(PCM))
        stop = asyncio.create_task(self.hub.stop_session())
        await asyncio.sleep(0)
        resume.set()
        await asyncio.wait_for(asyncio.gather(first,second,stop),.5)
        self.provider.send_audio_16k.assert_not_awaited()
        self.assertIsNone(self.hub.provider)

    async def test_slow_control_and_monitor_clients_are_removed_with_bounded_wait(self):
        async def blocked(*args):
            await asyncio.Event().wait()
        ws = websocket()
        ws.send_text.side_effect = blocked
        ws.send_bytes.side_effect = blocked
        self.hub.register_ui(ws)
        task = self.hub._ui_audio_tasks[ws]
        self.hub.monitor_clients.add(ws)
        with patch.object(server,'WS_SEND_TIMEOUT',.01):
            await asyncio.wait_for(self.hub.broadcast_caller_monitor(PCM), .2)
            self.assertNotIn(ws,self.hub.monitor_clients)
            await asyncio.wait_for(self.hub.broadcast_ui({'type':'status'}), .2)
        await asyncio.gather(task,return_exceptions=True)
        self.assertNotIn(ws,self.hub.ui_clients)

    async def test_udp_sequence_wrap_keeps_flush_operational(self):
        self.hub.udp_transport = Mock()
        self.hub.active_endpoint_id = 'sticks3'
        self.hub.udp_peers['sticks3'] = ('127.0.0.1',1)
        self.hub._udp_tx_seq = 0xffffffff
        await self.hub.send_flush()
        await asyncio.sleep(.01)
        seqs = [server.UDP_AUDIO_HDR.unpack(call.args[0])[3]
                for call in self.hub.udp_transport.sendto.call_args_list]
        self.assertEqual(seqs,[0,1])

    async def test_error_responses_redact_configured_secrets(self):
        self.hub.inject_test_tone = AsyncMock(side_effect=RuntimeError('upstream failed: synthetic-secret'))
        ws = websocket([command('test_tone')])
        with patch.dict(os.environ,{'GEMINI_API_KEY':'synthetic-secret'}):
            await server.ws_ui(ws)
        messages = [call.args[0] for call in ws.send_text.call_args_list]
        self.assertFalse(any('synthetic-secret' in text for text in messages))
        self.assertTrue(any('[redacted]' in text for text in messages))
