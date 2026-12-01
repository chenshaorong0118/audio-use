import math
import sys
import unittest
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from audio_dsp import StreamingResampler, UplinkAGC, generate_dtmf, pcm16_rms


class AudioDspTests(unittest.TestCase):
    def test_resample_16k_to_24k_and_back_length_and_signal(self) -> None:
        # 100 ms of 440 Hz sine wave at 16 kHz = 1600 samples
        sr_in = 16000
        samples = array(
            "h",
            [int(12000 * math.sin(2 * math.pi * 440 * i / sr_in)) for i in range(1600)],
        )
        raw = samples.tobytes()

        up = StreamingResampler(16000, 24000)
        down = StreamingResampler(24000, 16000)

        # Feed in 20 ms chunks to test streaming continuity
        up_out = bytearray()
        for off in range(0, len(raw), 640):
            up_out.extend(up.process(raw[off : off + 640]))

        # Expected ~2400 samples (4800 bytes)
        self.assertAlmostEqual(len(up_out) // 2, 2400, delta=4)
        self.assertGreater(pcm16_rms(bytes(up_out)), 7000)

        down_out = down.process(bytes(up_out))
        self.assertAlmostEqual(len(down_out) // 2, 1600, delta=4)
        self.assertGreater(pcm16_rms(down_out), 7000)

    def test_dtmf_generation(self) -> None:
        pcm = generate_dtmf("0,1*#", sample_rate=16000, tone_ms=100, pause_ms=50)
        # 4 tones * (100+50)ms + 1 comma * 500ms = 1100ms = 17600 samples = 35200 bytes
        self.assertEqual(len(pcm), 35200)
        self.assertGreater(pcm16_rms(pcm), 1500)
        self.assertEqual(generate_dtmf("xyz"), b"")

    def test_rms_silence_is_zero(self) -> None:
        self.assertEqual(pcm16_rms(b"\x00" * 640), 0)

    def test_uplink_agc_boosts_quiet_speech_without_boosting_silence(self) -> None:
        agc = UplinkAGC(target_rms=3200.0, noise_gate_rms=55.0, max_gain=4.0)
        # Silence stays silent
        self.assertEqual(pcm16_rms(agc.process(b"\x00" * 640)), 0)
        # Quiet 440Hz speech (~700 RMS) gets smoothly boosted over ~20 frames
        quiet = array("h", [int(1000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(320)]).tobytes()
        out = quiet
        for _ in range(25):
            out = agc.process(quiet)
        self.assertGreater(pcm16_rms(out), pcm16_rms(quiet) * 2.0)
        self.assertLessEqual(pcm16_rms(out), 3600)


if __name__ == "__main__":
    unittest.main()
