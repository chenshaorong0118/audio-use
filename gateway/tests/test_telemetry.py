import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from telemetry import CallTelemetry


class TelemetryTests(unittest.TestCase):
    def test_disabled_telemetry_never_creates_directory_jsonl_or_wavs(self):
        for env, explicit in (("1", None), ("0", False), ("1", True)):
            with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp, patch.dict(os.environ, {
                "AUDIO_USE_DISABLE_LOGS": env, "AUDIO_DEBUG_WAV": "1"
            }):
                path = Path(tmp) / "unused"
                kwargs = {} if explicit is None else {"enabled": explicit}
                t = CallTelemetry(path, **kwargs)
                t.on_endpoint_connect("device", "local", "device")
                t.on_heartbeat("device", {"mic_active": True})
                t.on_uplink_frame("device", bytes(640), 0)
                t.on_ai_audio_enqueued(bytes(640), 640)
                t.on_downlink_frame_sent("device", bytes(640), 0, 0, True)
                t.on_transcript("caller", "synthetic test", True)
                t.on_flush(0)
                t._win_start -= 6
                t.maybe_flush_window("device", 0)
                t.close_wavs()
                self.assertFalse(t.enabled)
                self.assertFalse(t.save_wav)
                self.assertFalse(path.exists())
                self.assertTrue(t.latest_window)

    def test_enabled_telemetry_writes_only_to_explicit_temporary_directory(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp, patch.dict(os.environ, {
            "AUDIO_USE_DISABLE_LOGS": "0", "AUDIO_DEBUG_WAV": "0"
        }):
            t = CallTelemetry(Path(tmp), enabled=True)
            self.assertTrue(t.jsonl_path.is_file())
            self.assertIn('"event": "gateway_start"', t.jsonl_path.read_text())
            self.assertEqual(len(list(Path(tmp).iterdir())), 1)

    def test_wav_capture_defaults_to_off_for_privacy(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            env = {k: v for k, v in os.environ.items() if k != "AUDIO_DEBUG_WAV"}
            env["AUDIO_USE_DISABLE_LOGS"] = "0"
            with patch.dict(os.environ, env, clear=True):
                t = CallTelemetry(Path(tmp), enabled=True)
                self.assertFalse(t.save_wav)
                t.close()

    def test_close_finalizes_wavs_flushes_metrics_and_prevents_reopening(self):
        import wave
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp, patch.dict(os.environ, {
            'AUDIO_USE_DISABLE_LOGS':'0', 'AUDIO_DEBUG_WAV':'1'
        }):
            t = CallTelemetry(Path(tmp))
            t.on_uplink_frame('device', bytes(640), 0)
            t.on_downlink_frame_sent('device', bytes(640), 0, 0, True)
            t.close()
            before = t.jsonl_path.read_text()
            self.assertIn('window_metrics', before)
            for suffix in ('uplink', 'downlink'):
                with wave.open(str(Path(tmp) / f'call-{t.run_id}_{suffix}.wav')) as wav:
                    self.assertEqual(wav.getnframes(), 320)
            t.on_uplink_frame('device', bytes(640), 0)
            t.on_transcript('caller', 'late callback', True)
            t.close()
            self.assertEqual(t.jsonl_path.read_text(), before)
            self.assertIsNone(t._uplink_wav)
            self.assertIsNone(t._downlink_wav)

    def test_disconnect_releases_endpoint_maps(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            t = CallTelemetry(Path(tmp), enabled=False)
            for i in range(60):
                ep = str(i)
                t.on_endpoint_connect(ep, 'localhost', ep)
                t.on_heartbeat(ep, {'underruns': 1})
                t.on_endpoint_disconnect(ep, 1000, '')
            self.assertEqual(len(t.disconnect_history), 50)
            for records in (t._ep_connect_ts,t._ep_last_hb,t._ep_last_underruns,t._ep_total_rx,t._ep_total_tx):
                self.assertFalse(records)
