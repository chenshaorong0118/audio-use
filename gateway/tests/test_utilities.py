import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import analyze_call

class AnalyzerTests(unittest.TestCase):
    def test_zero_jitter_metrics_do_not_crash_summary(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            path = Path(tmp)/'synthetic.jsonl'
            path.write_text(json.dumps({'event':'window_metrics','rx_fps':50,'tx_fps':50,
                'rx_gap_max_ms':0,'tx_send_max_ms':0,'pacer_q_max_ms':0,'tx_fail':0}))
            with patch.object(sys,'argv',['analyze_call.py',str(path)]), redirect_stdout(io.StringIO()) as output:
                analyze_call.main()
            self.assertIn('max Wi-Fi gap=0.0ms',output.getvalue())
