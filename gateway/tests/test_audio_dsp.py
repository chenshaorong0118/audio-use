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

    def test_echo_guard_freezes_gain_attenuates_echo_and_passes_loud_speech_unchanged(self):
        agc = UplinkAGC()
        agc._gain = 3.5
        for rms in (14, 200, 419, 420, 480, 549, 550, 1200):
            frame = array("h", [rms, -rms] * 160).tobytes()
            output = agc.process(frame, ai_playing=True)
            self.assertEqual(agc._gain, 3.5)
            if rms >= 550:
                self.assertEqual(output, frame)
            elif rms < 420:
                self.assertLessEqual(pcm16_rms(output), rms * .05 + 1)
            else:
                self.assertLessEqual(pcm16_rms(output), rms)
        self.assertEqual(agc.process(b"", ai_playing=True), b"")

class DspBoundaryTests(unittest.TestCase):
    def test_empty_odd_and_tiny_pcm_are_aligned_and_finite(self):
        for raw in (b'', b'\xff', b'\xff\x7f', b'\x00\x80\xff'):
            self.assertGreaterEqual(pcm16_rms(raw), 0)
            for echo in (True, False):
                output = UplinkAGC().process(raw, ai_playing=echo)
                self.assertEqual(len(output) % 2, 0)
            for rates in ((16000,16000), (16000,24000), (24000,16000)):
                r = StreamingResampler(*rates)
                for _ in range(8):
                    output = r.process(raw)
                    self.assertEqual(len(output) % 2, 0)
                    self.assertTrue(math.isfinite(r._pos))

    def test_invalid_numeric_configuration_rejected(self):
        from audio_dsp import CallAnswerDetector
        for value in (0, -1, float('nan'), float('inf')):
            with self.assertRaises(ValueError): StreamingResampler(value, 16000)
            with self.assertRaises(ValueError): UplinkAGC(target_rms=value)
            with self.assertRaises(ValueError): CallAnswerDetector(speech_rms=value)
            with self.assertRaises(ValueError): generate_dtmf('1', sample_rate=value)
        for args in ({'amplitude':2}, {'amplitude':float('nan')}, {'tone_ms':-1}, {'pause_ms':-1}):
            with self.assertRaises(ValueError): generate_dtmf('1', **args)
        with self.assertRaises(ValueError): generate_dtmf('1' * 65)
        with self.assertRaises(ValueError): UplinkAGC(max_gain=.5)

    def test_extreme_pcm_saturates_without_wrapping(self):
        agc = UplinkAGC()
        agc._gain = 4
        raw = array('h', [-32768,32767] * 160).tobytes()
        samples = array('h', agc.process(raw))
        self.assertTrue(all(-32768 <= value <= 32767 for value in samples))
        self.assertLess(samples[0], 0)
        self.assertGreater(samples[1], 0)
        self.assertTrue(generate_dtmf('D#', amplitude=1, tone_ms=1, pause_ms=0))


if __name__ == "__main__":
    unittest.main()
