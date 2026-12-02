import json
import sys
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from events import TranscriptUpdate
from utterance_assembler import UtteranceAssembler


def encoded_size(events):
    wire = json.dumps([asdict(event) for event in events], ensure_ascii=False, separators=(",", ":"))
    return len(wire.encode("utf-8"))


class UtteranceAssemblerTests(unittest.TestCase):
    def test_interleaved_deltas_and_final_snapshots(self):
        store = UtteranceAssembler()
        first = store.ingest(TranscriptUpdate("assistant", "Hello", key=("item", 0)))
        other = store.ingest(TranscriptUpdate("assistant", "Another", key=("item", 1)))
        store.ingest(TranscriptUpdate("assistant", " world", key=("item", 0)))
        final = store.ingest(TranscriptUpdate("assistant", "", final=True, key=("item", 0), mode="snapshot"))
        exact = TranscriptUpdate("assistant", "Other", final=True, key=("item", 1), mode="snapshot")
        corrected = store.ingest(exact)
        self.assertIsNone(store.ingest(exact))
        self.assertEqual((final.utterance_id, final.revision, final.text, final.final),
                         (first.utterance_id, 3, "Hello world", True))
        self.assertEqual((corrected.utterance_id, corrected.revision, corrected.text), (other.utterance_id, 2, "Other"))
        self.assertNotEqual(first.utterance_id, other.utterance_id)
        self.assertEqual([event.seq for event in store.page().events], [1, 2, 3, 4, 5])

    def test_stale_cursor_reports_eviction_and_count_limit(self):
        store = UtteranceAssembler(max_events=2)
        for word in ("one", "two", "three"):
            store.ingest(TranscriptUpdate("caller", word, final=True))
        first = store.page(after_seq=0, limit=1)
        self.assertTrue(first.gap_detected)
        self.assertTrue(first.has_more)
        self.assertEqual((first.next_cursor, first.events[0].text), (2, "two"))
        last = store.page(after_seq=first.next_cursor)
        self.assertFalse(last.gap_detected)
        self.assertFalse(last.has_more)
        self.assertEqual((last.next_cursor, last.events[0].text), (3, "three"))
        self.assertEqual(store.page(after_seq=3).events, ())

    def test_byte_budget_counts_utf8_and_json_escapes_without_mutating_store(self):
        store = UtteranceAssembler()
        event = store.ingest(TranscriptUpdate("system", '你"好\n🙂' * 20, final=True))
        base = encoded_size(store.page(byte_budget=65_536).events) - len(json.dumps(event.text, ensure_ascii=False)[1:-1].encode("utf-8"))
        page = store.page(byte_budget=base + 5)
        self.assertTrue(page.text_truncated)
        self.assertEqual((page.events[0].text, page.next_cursor), ('你"', 1))
        self.assertEqual(encoded_size(page.events), base + 5)
        self.assertEqual(store.page().events, (event,))
        tiny = store.page(byte_budget=base - 1)
        self.assertEqual((tiny.events, tiny.next_cursor, tiny.has_more), ((), 0, True))

    def test_budget_leaves_next_event_for_next_page(self):
        store = UtteranceAssembler()
        first = store.ingest(TranscriptUpdate("caller", "hi", final=True))
        second = store.ingest(TranscriptUpdate("assistant", "hello", final=True))
        page = store.page(byte_budget=encoded_size((first, second)) - 1)
        self.assertEqual(page.events, (first,))
        self.assertEqual(store.page(after_seq=page.next_cursor).events, (second,))


class TranscriptSocket:
    close_code = 1000
    close_reason = "complete"

    def __init__(self, messages):
        self.messages = messages

    async def __aiter__(self):
        for message in self.messages:
            yield json.dumps(message)


class ProviderTranscriptTests(unittest.IsolatedAsyncioTestCase):
    async def collect(self, provider_class, messages):
        from providers.base import LiveCallbacks, SessionConfig

        store = UtteranceAssembler()

        async def ingest(update):
            store.ingest(update)

        callbacks = LiveCallbacks(*(AsyncMock() for _ in range(6)), on_transcript_metadata=ingest)
        provider = provider_class("test-key", SessionConfig("test", "test-model", "", ""), callbacks)
        provider._ws = TranscriptSocket(messages)
        provider._running = True
        await provider._recv_loop()
        callbacks.on_disconnect.assert_awaited_once_with("remote connection closed: 1000 complete")
        return store.page().events, [call.args for call in callbacks.on_transcript.await_args_list]

    async def test_openai_keeps_legacy_payloads_and_aggregates_by_item_and_content_part(self):
        from providers.openai_realtime import OpenAIRealtimeProvider

        events, legacy = await self.collect(OpenAIRealtimeProvider, [
            {"type": "response.output_audio_transcript.delta", "item_id": "a", "content_index": 0, "delta": "Hello"},
            {"type": "response.output_audio_transcript.delta", "item_id": "a", "content_index": 1, "delta": "Yes"},
            {"type": "response.output_audio_transcript.delta", "item_id": "a", "content_index": 0, "delta": " there"},
            {"type": "response.output_audio_transcript.done", "item_id": "a", "content_index": 0, "transcript": ""},
            {"type": "response.audio_transcript.done", "item_id": "a", "content_index": 1, "transcript": "Yes!"},
            {"type": "conversation.item.input_audio_transcription.delta", "item_id": "b", "delta": "He"},
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": "b", "transcript": "Hey"},
        ])
        self.assertEqual([(event.role, event.text) for event in events if event.final], [
            ("assistant", "Hello there"), ("assistant", "Yes!"), ("caller", "Hey"),
        ])
        self.assertEqual(legacy, [
            ("ai", "Hello", False), ("ai", "Yes", False), ("ai", " there", False),
            ("ai", "", True), ("ai", "", True), ("caller", "Hey", True),
        ])

    async def test_gemini_handles_interim_final_chunks_and_turn_complete_once(self):
        from providers.gemini_live import GeminiLiveProvider

        content = [
            {"interimInputTranscription": {"text": "Helo"}},
            {"interimInputTranscription": {"text": "Hello"}},
            {"outputTranscription": {"text": "Good"}, "modelTurn": {"parts": [{"text": "Good"}]}},
            {"outputTranscription": {"text": "Good day"}},
            {"outputTranscription": {"text": "Good day"}, "turnComplete": True},
            {"inputTranscription": {"text": "Hello there"}},
            {"outputTranscription": {"text": "See"}},
            {"outputTranscription": {"text": " you", "finished": True}},
            {"turnComplete": True},
        ]
        events, legacy = await self.collect(GeminiLiveProvider, [{"serverContent": item} for item in content])
        self.assertEqual([(event.role, event.text, event.revision) for event in events if event.final], [
            ("assistant", "Good day", 3), ("caller", "Hello there", 3), ("assistant", "See you", 2),
        ])
        self.assertEqual(legacy.count(("ai", "", True)), 2)
        self.assertEqual(legacy.count(("ai", "Good", False)), 2)
        self.assertIn(("caller", "Hello there", False), legacy)
