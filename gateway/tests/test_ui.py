import shutil
import subprocess
import unittest
from pathlib import Path


class ConsoleTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node is needed for console JavaScript regression tests')
    def test_console_state_audio_and_text_safety(self):
        base = Path(__file__).resolve().parent
        result = subprocess.run(['node',str(base/'ui_state_test.js'),str(base.parent/'static/index.html')],
                                capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
