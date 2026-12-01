import asyncio
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import analyze_call

# Desktop DSP is optional; exercise its lifecycle without opening real devices.
spec = importlib.util.spec_from_file_location('desktop_under_test',Path(__file__).resolve().parents[1]/'desktop_audio_bridge.py')
bridge = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules,{'sounddevice':SimpleNamespace()}):
    spec.loader.exec_module(bridge)


class DesktopLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_normal_receiver_close_cancels_and_awaits_other_tasks(self):
        cleaned = []
        async def sender():
            try: await asyncio.Event().wait()
            finally: cleaned.append('sender')
        async def receiver():
            await asyncio.sleep(0)
        await asyncio.wait_for(bridge.run_tasks(sender(),receiver()),.5)
        self.assertEqual(cleaned,['sender'])

    async def test_outer_cancellation_cleans_children(self):
        cleaned = []
        async def blocked():
            try: await asyncio.Event().wait()
            finally: cleaned.append(True)
        task = asyncio.create_task(bridge.run_tasks(blocked(),blocked()))
        for _ in range(3): await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(len(cleaned),2)

    async def test_capture_overflow_drops_oldest_on_event_loop_without_error(self):
        queue = asyncio.Queue(maxsize=2)
        for pcm in (b'old',b'middle',b'new'): bridge.enqueue_audio(queue,pcm)
        self.assertEqual([queue.get_nowait(),queue.get_nowait()],[b'middle',b'new'])


class AnalyzerTests(unittest.TestCase):
    def test_zero_jitter_metrics_do_not_crash_summary(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            path = Path(tmp)/'synthetic.jsonl'
            path.write_text(json.dumps({'event':'window_metrics','rx_fps':50,'tx_fps':50,
                'rx_gap_max_ms':0,'tx_send_max_ms':0,'pacer_q_max_ms':0,'tx_fail':0}))
            with patch.object(sys,'argv',['analyze_call.py',str(path)]), redirect_stdout(io.StringIO()) as output:
                analyze_call.main()
            self.assertIn('max Wi-Fi gap=0.0ms',output.getvalue())

class DesktopConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_connection_encodes_query_and_never_prints_token(self):
        from urllib.parse import parse_qs, urlsplit
        from unittest.mock import Mock
        class Stream:
            def __init__(self, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
        audio = SimpleNamespace(InputStream=Stream,OutputStream=Stream)
        connect = Mock(side_effect=asyncio.CancelledError)
        with patch.object(bridge,'sd',audio), patch.object(bridge.websockets,'connect',connect), redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(asyncio.CancelledError):
                await bridge.run_bridge('ws://localhost/ws/device?existing=1','private&token#x','desktop & mic',None,None)
        query = parse_qs(urlsplit(connect.call_args.args[0]).query)
        self.assertEqual(query['token'],['private&token#x'])
        self.assertEqual(query['id'],['desktop & mic'])
        self.assertEqual(query['existing'],['1'])
        self.assertNotIn('private&token#x',output.getvalue())
