import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from command_queue import CommandQueue, IdempotencyConflictError
from events import TranscriptUpdate
from session_registry import SessionConflictError, SessionRegistry


class SessionRegistryTests(unittest.TestCase):
    def test_remote_hardware_hook_capability_overrides_legacy_identity(self):
        from endpoints.base import EndpointConnAdapter
        from protocol import EndpointConn

        cases = (
            ("remote", {"hardware_hook": True}, True),
            ("remote", {"hardware_hook": 1}, True),
            ("sticks3", {"board": "sticks3", "hardware_hook": False}, False),
            ("sticks3", {"hardware_hook": None}, False),
            ("remote", {"board": "sticks3"}, True),
            ("sticks3", {"board": "other"}, False),
            ("sticks3", {}, True),
            ("remote", {}, False),
        )
        for endpoint_id, status, expected in cases:
            with self.subTest(endpoint_id=endpoint_id, status=status):
                endpoint = EndpointConnAdapter(EndpointConn(endpoint_id, Mock(), status), send_timeout=1)
                self.assertEqual(endpoint.capabilities.hardware_hook, expected)

    def test_state_axes_and_event_cursor_are_independent(self):
        registry = SessionRegistry()
        session = registry.start("gemini", "test-model")
        self.assertEqual((session.state, session.gate_state, session.remote_call_state, session.next_cursor),
                         ("starting", "closed", "unknown", 0))
        with self.assertRaises(SessionConflictError):
            registry.start("openai", "test-model")
        registry.set_gate("open")
        registry.set_ready(session.session_id)
        self.assertEqual(registry.active.remote_call_state, "unknown")
        registry.transcripts(session.session_id).ingest(TranscriptUpdate("caller", "hello", final=True))
        registry.set_gate("armed")
        registry.set_sleeping(session.session_id)
        self.assertTrue(registry.active.provider_sleeping)
        self.assertEqual((registry.active.session_id, registry.active.next_cursor), (session.session_id, 1))
        registry.set_ready(session.session_id)
        registry.set_gate("open")
        self.assertEqual(registry.active.remote_call_state, "unknown")
        with self.assertRaises(ValueError):
            registry.set_remote_call_state(session.session_id, "connected", evidence="")
        registry.set_remote_call_state(session.session_id, "connected", evidence="telephony status event")
        registry.begin_stop(session.session_id)
        self.assertEqual(registry.active.state, "stopping")
        registry.set_gate("closed")
        registry.finish(session.session_id)
        self.assertIsNone(registry.active)
        snapshot = registry.get(session.session_id)
        self.assertEqual((snapshot.state, snapshot.gate_state, snapshot.remote_call_state, snapshot.next_cursor),
                         ("stopped", "closed", "connected", 1))

    def test_retention_releases_old_session_transcripts(self):
        registry = SessionRegistry(max_sessions=1)
        first = registry.start("gemini", "test-model")
        registry.finish(first.session_id, failed=True)
        self.assertEqual(registry.get(first.session_id).state, "failed")
        second = registry.start("openai", "test-model")
        self.assertNotEqual(first.session_id, second.session_id)
        with self.assertRaises(KeyError):
            registry.transcripts(first.session_id)


class CallHubRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import server

        self.hub = server.CallHub()
        self.hub.telemetry = Mock()
        self.hub.broadcast_ui = AsyncMock()
        self.cfg = server.SessionConfig("gemini", "test-model", "", "")
        self.providers = []

        def make_provider(key, cfg, callbacks):
            provider = Mock(spec=server.LiveProvider)
            provider.cbs = callbacks
            self.providers.append(provider)
            return provider

        factory = patch.object(server, "GeminiLiveProvider", side_effect=make_provider)
        factory.start()
        self.addCleanup(factory.stop)
        self.addAsyncCleanup(self.hub.stop_session)

    async def test_agent_start_conflicts_even_before_lifecycle_lock_is_acquired(self):
        async with self.hub._lock:
            first = asyncio.create_task(self.hub.start_session(self.cfg, replace_active=False))
            await asyncio.sleep(0)
            with self.assertRaises(SessionConflictError):
                await self.hub.start_session(self.cfg, replace_active=False)
        await first
        active = self.hub.registry.active
        self.assertEqual((active.state, active.gate_state), ("ready", "armed"))
        with self.assertRaises(SessionConflictError):
            await self.hub.start_session(self.cfg, replace_active=False)
        await self.hub.start_session(self.cfg, wait_for_answer=False)
        self.assertEqual(self.hub.registry.get(active.session_id).state, "stopped")
        self.assertNotEqual(self.hub.registry.active.session_id, active.session_id)
        self.assertEqual(self.hub.registry.active.remote_call_state, "unknown")
        self.providers[0].stop.assert_awaited_once()
        await self.providers[0].cbs.on_transcript("caller", "obsolete", True)
        self.assertEqual(self.hub.registry.active.next_cursor, 0)

    async def test_sleep_and_reconnect_preserve_session_and_cursor(self):
        await self.hub.start_session(self.cfg)
        session_id = self.hub.registry.active.session_id
        provider = self.providers[0]
        await provider.cbs.on_transcript("ai", "gated", False)
        self.assertEqual(self.hub.registry.active.next_cursor, 0)
        await self.hub.activate_call("manual")
        await provider.cbs.on_transcript("ai", "hello", False)
        await self.hub.arm_call()
        await provider.cbs.on_disconnect("1008 inactivity")
        sleeping = self.hub.registry.active
        self.assertEqual((sleeping.session_id, sleeping.gate_state, sleeping.next_cursor), (session_id, "armed", 1))
        self.assertTrue(sleeping.provider_sleeping)
        await self.hub.activate_call("manual")
        await provider.cbs.on_transcript("ai", "again", True)
        current = self.hub.registry.active
        self.assertEqual((current.session_id, current.state, current.gate_state, current.remote_call_state),
                         (session_id, "ready", "open", "unknown"))
        page = self.hub.registry.transcripts(session_id).page(after_seq=sleeping.next_cursor)
        self.assertEqual([(event.seq, event.role, event.text) for event in page.events], [(2, "assistant", "again")])
        await provider.cbs.on_disconnect("connection lost")
        self.assertIsNone(self.hub.registry.active)
        self.assertEqual(self.hub.registry.get(session_id).state, "failed")

    async def test_endpoint_views_report_optional_capabilities_and_flush_honestly(self):
        stick, desktop = AsyncMock(), AsyncMock()
        self.hub.register_endpoint(stick, "sticks3")
        self.hub.register_endpoint(desktop, "desktop")
        endpoint = self.hub.active_audio_endpoint
        self.assertTrue(endpoint.capabilities.hardware_hook)
        self.assertFalse(endpoint.capabilities.flush_ack)
        self.assertEqual(await endpoint.flush(7), "flush_sent")
        stick.send_text.assert_awaited_once_with('{"type":"flush"}')
        stick.send_text.side_effect = OSError("disconnected")
        self.assertEqual(await endpoint.flush(8), "outcome_unknown")
        capabilities = self.hub.audio_endpoints["desktop"].capabilities
        self.assertFalse(capabilities.process_isolated)
        self.assertFalse(capabilities.hardware_hook)
        self.assertFalse(capabilities.flush_ack)

    async def test_metadata_and_legacy_callbacks_do_not_duplicate_session_events(self):
        await self.hub.start_session(self.cfg, wait_for_answer=False)
        provider = self.providers[0]
        provider.PROVIDES_TRANSCRIPT_METADATA = True
        await provider.cbs.on_transcript_metadata(TranscriptUpdate("assistant", "Hello"))
        await provider.cbs.on_transcript("ai", "Hello", False)
        await provider.cbs.on_transcript_metadata(TranscriptUpdate("assistant", "", final=True))
        await provider.cbs.on_transcript("ai", "", True)
        events = self.hub.registry.transcripts(self.hub.registry.active.session_id).page().events
        self.assertEqual([(event.text, event.final) for event in events], [("Hello", False), ("Hello", True)])
        self.hub.telemetry.on_transcript.assert_called_with("ai", "", True)
        self.hub.broadcast_ui.assert_awaited_with({"type": "transcript", "role": "ai", "text": "", "final": True})


class CommandQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_priority_and_fifo(self):
        entered, proceed = asyncio.Event(), asyncio.Event()
        calls = []

        async def handler(command, params):
            calls.append((command, params["id"]))
            if params["id"] == 0:
                entered.set()
                await proceed.wait()
            return "forwarded"

        queue = CommandQueue("session", handler)
        first = asyncio.create_task(queue.submit("0", "dtmf", {"id": 0}))
        await asyncio.wait_for(entered.wait(), 1)
        remaining = [("dtmf", 1), ("nudge", 2), ("nudge", 3), ("interrupt", 4), ("dtmf", 5)]
        pending = [asyncio.create_task(queue.submit(str(index), kind, {"id": index}))
                   for kind, index in remaining]
        await asyncio.sleep(0)
        proceed.set()
        await asyncio.wait_for(asyncio.gather(first, *pending), 1)
        self.assertEqual(calls, [("dtmf", 0), ("interrupt", 4), ("nudge", 2), ("nudge", 3), ("dtmf", 1), ("dtmf", 5)])

    async def test_stop_cancels_pending_commands_and_preserves_the_inflight_receipt(self):
        entered, proceed = asyncio.Event(), asyncio.Event()

        async def handler(command, params):
            if command == "dtmf":
                entered.set()
                await proceed.wait()
            return "forwarded"

        handler = AsyncMock(side_effect=handler)
        queue = CommandQueue("session", handler)
        first = asyncio.create_task(queue.submit("sent", "dtmf", {"digits": "1"}))
        await asyncio.wait_for(entered.wait(), 1)
        nudge = asyncio.create_task(queue.submit("cancelled", "nudge", {"text": "hi"}))
        dtmf = asyncio.create_task(queue.submit("unsent", "dtmf", {"digits": "2"}))
        interrupt = asyncio.create_task(queue.submit("interrupt", "interrupt", {}))
        stop = asyncio.create_task(queue.submit("stop", "stop", {}))
        for task in (nudge, dtmf):
            receipt = await asyncio.wait_for(task, 1)
            self.assertEqual((receipt.status, receipt.detail), ("accepted", "cancelled_by_stop"))
        proceed.set()
        await asyncio.wait_for(asyncio.gather(first, stop, interrupt), 1)
        self.assertEqual([call.args[0] for call in handler.await_args_list], ["dtmf", "stop", "interrupt"])
        self.assertIs(await queue.submit("sent", "dtmf", {"digits": "1"}), first.result())
        self.assertIs(await queue.submit("cancelled", "nudge", {"text": "hi"}), nudge.result())

    async def test_idempotency_survives_waiter_cancellation_and_ambiguous_handler_error(self):
        entered, proceed = asyncio.Event(), asyncio.Event()

        async def handler(command, params):
            entered.set()
            await proceed.wait()
            raise OSError("socket lost after send")

        handler = AsyncMock(side_effect=handler)
        queue = CommandQueue("session", handler)
        task = asyncio.create_task(queue.submit("same", "dtmf", {"a": 1, "b": {"x": 2, "y": 3}}))
        await asyncio.wait_for(entered.wait(), 1)
        with self.assertRaises(IdempotencyConflictError):
            await queue.submit("same", "dtmf", {"a": 2})
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        proceed.set()
        params = {"b": {"y": 3, "x": 2}, "a": 1}
        receipt = await queue.submit("same", "dtmf", params)
        self.assertEqual(receipt.status, "outcome_unknown")
        self.assertIs(await queue.submit("same", "dtmf", params), receipt)
        handler.assert_awaited_once()
