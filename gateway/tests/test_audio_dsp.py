import math
import sys
import unittest
from array import array
from pathlib import Path
from unittest.mock import patch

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
        self.assertEqual((agc.echo_floor_rms, agc.echo_pass_rms), (900.0, 1300.0))
        for rms, attenuation in (
            (0, .05), (14, .05), (200, .05), (450, .05), (600, .05),
            (899, .05), (900, .05), (955, .180625), (1000, .2875),
            (1100, .525), (1200, .7625), (1299, .997625),
            (1300, 1), (2600, 1), (6600, 1),
        ):
            with self.subTest(rms=rms):
                frame = array("h", [rms, -rms] * 160).tobytes()
                output = agc.process(frame, ai_playing=True)
                self.assertEqual(agc._gain, 3.5)
                expected = round(rms * attenuation)
                self.assertEqual(output, array("h", [expected, -expected] * 160).tobytes())
        self.assertEqual(agc.process(b"", ai_playing=True), b"")

    def test_echo_guard_custom_thresholds(self):
        agc = UplinkAGC(echo_floor_rms=200.0, echo_pass_rms=600.0)
        for rms, attenuation in ((100, .05), (200, .05), (300, .2875),
                                 (400, .525), (500, .7625), (600, 1), (900, 1)):
            with self.subTest(rms=rms):
                frame = array("h", [rms, -rms] * 160).tobytes()
                expected = round(rms * attenuation)
                self.assertEqual(agc.process(frame, ai_playing=True),
                                 array("h", [expected, -expected] * 160).tobytes())

    def test_echo_guard_allows_zero_floor_and_only_affects_playback(self):
        agc = UplinkAGC(echo_floor_rms=0.0, echo_pass_rms=400.0)
        self.assertEqual(agc.process(bytes(640), ai_playing=True), bytes(640))
        frame = array("h", [200, -200] * 160).tobytes()
        self.assertEqual(pcm16_rms(agc.process(frame, ai_playing=True)), 105)
        default_agc = UplinkAGC()
        for _ in range(25):
            self.assertEqual(agc.process(frame), default_agc.process(frame))

    def test_echo_guard_invalid_thresholds_rejected(self):
        for floor, ceiling in ((-1, 1300), (900, 900), (1300, 900),
                               (0, 0), (0, -1)):
            with self.subTest(floor=floor, ceiling=ceiling), self.assertRaises(ValueError):
                UplinkAGC(echo_floor_rms=floor, echo_pass_rms=ceiling)
        for name in ("echo_floor_rms", "echo_pass_rms"):
            for value in (float("nan"), float("inf"), float("-inf")):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    UplinkAGC(**{name: value})

    @patch.dict("os.environ", {}, clear=True)
    def test_echo_guard_environment_configuration(self):
        import server

        cases = (
            ({}, (900.0, 1300.0)),
            ({"UPLINK_ECHO_FLOOR_RMS": "200.5", "UPLINK_ECHO_PASS_RMS": "600.5"}, (200.5, 600.5)),
            ({"UPLINK_ECHO_FLOOR_RMS": "0"}, (0.0, 1300.0)),
            ({"UPLINK_ECHO_PASS_RMS": "1500"}, (900.0, 1500.0)),
            ({"UPLINK_ECHO_FLOOR_RMS": "1400", "UPLINK_ECHO_PASS_RMS": "1400"}, (900.0, 1300.0)),
            ({"UPLINK_ECHO_FLOOR_RMS": "1500", "UPLINK_ECHO_PASS_RMS": "1400"}, (900.0, 1300.0)),
        )
        with patch.object(server, "CallTelemetry"):
            for env, expected in cases:
                with self.subTest(env=env), patch.dict("os.environ", env, clear=True):
                    agc = server.CallHub().uplink_agc
                    self.assertEqual((agc.echo_floor_rms, agc.echo_pass_rms), expected)
            for name in ("UPLINK_ECHO_FLOOR_RMS", "UPLINK_ECHO_PASS_RMS"):
                for value in ("", "invalid", "NaN", "Infinity", "-Infinity", "-1"):
                    with self.subTest(name=name, value=value), patch.dict("os.environ", {name: value}, clear=True):
                        agc = server.CallHub().uplink_agc
                        self.assertEqual((agc.echo_floor_rms, agc.echo_pass_rms), (900.0, 1300.0))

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
