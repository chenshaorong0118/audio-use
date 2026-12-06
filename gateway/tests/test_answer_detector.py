"""Synthetic signals only: no recordings, paths, or personal call data."""
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from audio_dsp import CallAnswerDetector

RATE = 16000


def pcm(signal):
    return np.clip(signal, -32768, 32767).astype('<i2').tobytes()


def tone(seconds, frequencies=(500,), amplitude=4000):
    t = np.arange(round(seconds * RATE)) / RATE
    return pcm(sum(np.sin(2 * np.pi * hz * t) for hz in frequencies) * amplitude)


def silence(seconds):
    return bytes(round(seconds * RATE) * 2)


def room(seconds, amplitude=20):
    return pcm(np.random.default_rng(71).normal(0, amplitude, round(seconds * RATE)))


def speech(seconds=0.6, amplitude=1800):
    """Changing pitch, vowel harmonics, syllabic envelope and breath noise."""
    t = np.arange(round(seconds * RATE)) / RATE
    phase = 2 * np.pi * (147 * t + 40 / (8 * np.pi) * (1 - np.cos(8 * np.pi * t)))
    envelope = 0.3 + 0.7 * np.sin(np.pi * (3 * t + 0.15)) ** 2
    voiced = sum(np.sin(h * phase) / h for h in range(1, 13))
    noise = np.random.default_rng(31).normal(0, 0.08, len(t))
    return pcm(amplitude * envelope * (voiced + noise))


def melody(cycles=1, gain=1.0, detune=1.0):
    """C/E/G/C arpeggio with octave partials and overlapping decay tails."""
    cycle = np.zeros(round(3.12 * RATE))
    for offset, hz in zip((0, .5, 1., 1.5), (130.8128, 164.8138, 195.9977, 261.6256)):
        start = round(offset * RATE)
        t = np.arange(len(cycle) - start) / RATE
        env = np.minimum(t / .01, 1) * np.exp(-t * 1.5)
        cycle[start:] += gain * 4000 * env * sum(
            np.sin(2 * np.pi * hz * detune * h * t) * a
            for h, a in ((1, 1), (2, .6), (4, .9)))
    cycle[-640:] *= np.linspace(1, 0, 640)
    return pcm(np.tile(cycle, cycles))


class AnswerDetectorTests(unittest.TestCase):
    def feed(self, detector, data, start=0):
        events = []
        for i in range(0, len(data), 640):
            frame = data[i:i + 640]
            if len(frame) != 640:
                raise AssertionError('Synthetic signal must have full frames')
            ts = start + i / 32000
            reason = detector.process(frame, ts)
            if reason:
                events.append((round(ts + .02, 6), reason))
        return events

    def test_wechat_notes_tails_alerts_and_normal_gaps_never_activate(self):
        for gain, detune in ((.1, 1), (1, 1), (2, 1), (1, 1.003), (1, .997)):
            with self.subTest(gain=gain, detune=detune):
                d = CallAnswerDetector()
                data = (silence(.4) + tone(.68) + silence(1.38)
                        + melody(4, gain, detune) + silence(1.4)
                        + tone(.68) + silence(1.2) + melody(3, gain, detune))
                self.assertEqual(self.feed(d, data), [])
                self.assertTrue(d.ringtone_heard)

    def test_cellular_dual_tone_and_four_second_gaps(self):
        for frequencies in ((440, 480), (425,), (450,), (480, 620)):
            with self.subTest(frequencies=frequencies):
                d = CallAnswerDetector()
                data = (tone(1, frequencies) + room(4)) * 5
                self.assertEqual(self.feed(d, data), [])
                self.assertTrue(d.ringtone_heard)

    def test_human_pickup_is_fast_and_preroll_has_every_first_speech_sample(self):
        d = CallAnswerDetector()
        ring = melody(2)
        greeting = speech()
        self.assertEqual(self.feed(d, ring), [])
        events = self.feed(d, greeting, len(ring) / 32000)
        self.assertEqual(len(events), 1)
        when, reason = events[0]
        self.assertEqual(reason, 'auto_speech')
        latency = when - len(ring) / 32000
        self.assertLessEqual(latency, .6)
        preroll = d.take_preroll()
        self.assertTrue(preroll.endswith(greeting[:round(latency * 32000)]))
        self.assertLessEqual(len(preroll), 22400)
        self.assertEqual(d.take_preroll(), b'')

    def test_instant_speech_without_ring_and_latched_result(self):
        d = CallAnswerDetector()
        events = self.feed(d, speech(1))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][1], 'auto_speech')
        self.assertLessEqual(events[0][0], .6)
        self.assertFalse(d.ringtone_heard)
        self.assertEqual(self.feed(d, speech(), 1), [])

    def test_stationary_noise_and_dc_without_ring_are_not_speech(self):
        self.assertEqual(self.feed(CallAnswerDetector(), room(4, 1000)), [])
        self.assertEqual(self.feed(CallAnswerDetector(), b'\x00\x20' * 32000), [])

    def test_quiet_greeting_at_abrupt_note_cut_is_not_clipped(self):
        for cutoff in (.5, 1, 1.5, 2, 2.5):
            with self.subTest(cutoff=cutoff):
                d = CallAnswerDetector()
                ring = melody()[:round(cutoff * 32000)]
                self.assertEqual(self.feed(d, ring), [])
                greeting = speech(amplitude=900)
                events = self.feed(d, greeting, cutoff)
                self.assertEqual(len(events), 1)
                latency = events[0][0] - cutoff
                self.assertLessEqual(latency, .6)
                self.assertTrue(d.take_preroll().endswith(greeting[:round(latency * 32000)]))

    def test_silent_answer_requires_longer_gap_and_observed_room_audio(self):
        d = CallAnswerDetector()
        ring = melody(2)
        self.assertEqual(self.feed(d, ring), [])
        events = self.feed(d, room(3.2), len(ring) / 32000)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][1], 'auto_ring_stop')
        self.assertGreaterEqual(events[0][0] - len(ring) / 32000, 2.2)
        self.assertLessEqual(events[0][0] - len(ring) / 32000, 2.6)

    def test_cellular_silent_answer_triggers_promptly_after_4s_ring_cadence(self):
        d = CallAnswerDetector()
        ring = tone(1, (450,))
        self.assertEqual(self.feed(d, ring), [])
        events = self.feed(d, room(5.0), 1.0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][1], 'auto_ring_stop')
        self.assertGreaterEqual(events[0][0] - 1.0, 4.3)
        self.assertLessEqual(events[0][0] - 1.0, 4.7)

    def test_dead_audio_and_short_disconnect_clicks_are_not_answers(self):
        d = CallAnswerDetector()
        data = melody(2) + speech(.12) + silence(8)
        self.assertEqual(self.feed(d, data), [])
        self.assertEqual(self.feed(CallAnswerDetector(), silence(20) + room(5)), [])

    def test_packet_outage_cannot_expire_ring_timer_or_combine_speech(self):
        d = CallAnswerDetector()
        ring = melody(2)
        self.assertEqual(self.feed(d, ring), [])
        self.assertEqual(self.feed(d, room(.4), 100), [])
        d = CallAnswerDetector()
        self.assertEqual(self.feed(d, speech(.12)), [])
        self.assertEqual(self.feed(d, speech(.12), 50), [])

    def test_reset_clears_latch_ring_history_and_preroll(self):
        d = CallAnswerDetector()
        self.assertTrue(self.feed(d, speech()))
        d.reset()
        self.assertFalse(d.activated)
        self.assertFalse(d.ringtone_heard)
        self.assertEqual(d.take_preroll(), b'')
        self.assertEqual(self.feed(d, melody(2)), [])
        self.assertTrue(self.feed(d, speech(), 6.24))

    def test_invalid_and_non_increasing_timestamps(self):
        d = CallAnswerDetector()
        for data, ts in ((b'', 0), (bytes(641), 0), (bytes(640), float('nan'))):
            with self.assertRaises(ValueError):
                d.process(data, ts)
        frame = speech(.02)
        self.assertIsNone(d.process(frame, 1))
        for _ in range(50):
            self.assertIsNone(d.process(frame, 1))
            self.assertIsNone(d.process(frame, .5))
        self.assertFalse(d.activated)

    def test_faint_voice_noise_and_clicks_below_energy_floor_never_activate(self):
        for rms in (14, 55, 150, 200):
            data = np.frombuffer(speech(2), dtype='<i2').reshape(-1, 320).astype(float)
            data *= rms / np.maximum(np.std(data, axis=1, keepdims=True), 1)
            self.assertEqual(self.feed(CallAnswerDetector(), pcm(data.reshape(-1))), [])
        data = (silence(.1) + speech(.02) + silence(.2)) * 15
        self.assertEqual(self.feed(CallAnswerDetector(), data), [])

    def test_confirmation_requires_sustained_voice_and_preroll_keeps_full_opening(self):
        self.assertEqual(self.feed(CallAnswerDetector(), speech(.34)), [])
        data = (speech(.3) + silence(.12)) * 4
        self.assertEqual(self.feed(CallAnswerDetector(), data), [])
        d = CallAnswerDetector()
        events = self.feed(d, silence(.5) + speech())
        self.assertEqual(len(events), 1)
        latency = events[0][0] - .5
        self.assertGreaterEqual(latency, .4)
        preroll = d.take_preroll()
        self.assertLessEqual(len(preroll), 22400)
        self.assertTrue(preroll.endswith(speech()[:round(latency * 32000)]))

    def test_ringback_attack_and_periodic_polyphonic_music_are_not_voice(self):
        rng = np.random.default_rng(29)
        for frequencies in ((440, 480), (100, 200, 400, 800), (104, 208, 416, 124, 248)):
            t = np.arange(16000 * 3) / RATE
            music = sum(np.sin(2 * np.pi * hz * t) / (j + 1)
                        for j, hz in enumerate(frequencies))
            attack = np.exp(-t * 16) * rng.normal(0, .7, len(t))
            data = pcm(3500 * (music + attack))
            self.assertEqual(self.feed(CallAnswerDetector(), data), [])

    def test_high_frequency_noise_burst_and_broadband_hiss_after_ring_are_not_speech(self):
        rng = np.random.default_rng(41)
        noise = rng.normal(0, 2000, 16000)
        spec = np.fft.rfft(noise)
        spec[:1000] = 0
        high = np.fft.irfft(spec)
        self.assertEqual(self.feed(CallAnswerDetector(), pcm(high)), [])
        d = CallAnswerDetector()
        ring = melody(2)
        self.assertEqual(self.feed(d, ring), [])
        self.assertEqual(self.feed(d, room(1, 1500), len(ring) / 32000), [])


if __name__ == '__main__':
    unittest.main()
