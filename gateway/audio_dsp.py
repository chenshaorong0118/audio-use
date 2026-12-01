"""Low-latency PCM16 DSP helpers using Python and NumPy.

Works identically on Windows, macOS, and Linux:
  - Streaming linear resampler (16 kHz <-> 24 kHz) with cross-chunk continuity
  - ITU-T Q.23 DTMF tone generator for navigating IVR phone trees via audio
  - Fast RMS audio level meter
  - Stateful ringtone-aware automatic call answer gate
"""

from __future__ import annotations

import math
from array import array
from collections import deque

import numpy as np
from typing import Dict, Tuple

# Standard ITU-T Q.23 DTMF dual-tone matrix (Hz)
DTMF_FREQS: Dict[str, Tuple[float, float]] = {
    "1": (697.0, 1209.0), "2": (697.0, 1336.0), "3": (697.0, 1477.0), "A": (697.0, 1633.0),
    "4": (770.0, 1209.0), "5": (770.0, 1336.0), "6": (770.0, 1477.0), "B": (770.0, 1633.0),
    "7": (852.0, 1209.0), "8": (852.0, 1336.0), "9": (852.0, 1477.0), "C": (852.0, 1633.0),
    "*": (941.0, 1209.0), "0": (941.0, 1336.0), "#": (941.0, 1477.0), "D": (941.0, 1633.0),
}


def _pcm_to_array(pcm: bytes) -> array:
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    return samples


class StreamingResampler:
    """Stateful linear resampler for 16-bit signed LE mono PCM."""

    def __init__(self, in_rate: int, out_rate: int) -> None:
        if in_rate <= 0 or out_rate <= 0:
            raise ValueError("Sample rates must be positive")
        self.in_rate = in_rate
        self.out_rate = out_rate
        self._step = in_rate / out_rate
        self._pos = 0.0
        self._prev_sample = 0

    def reset(self) -> None:
        self._pos = 0.0
        self._prev_sample = 0

    def process(self, pcm: bytes) -> bytes:
        if not pcm:
            return b""
        if self.in_rate == self.out_rate:
            return pcm

        inp = _pcm_to_array(pcm)
        n = len(inp)
        if n == 0:
            return b""

        out = array("h")
        pos = self._pos
        step = self._step
        prev = self._prev_sample

        while pos < n:
            idx = int(math.floor(pos))
            frac = pos - idx
            s0 = prev if idx < 0 else inp[idx]
            if idx + 1 < n:
                s1 = inp[idx + 1]
            else:
                break
            val = int(round(s0 + (s1 - s0) * frac))
            if val > 32767:
                val = 32767
            elif val < -32768:
                val = -32768
            out.append(val)
            pos += step

        # Preserve fractional phase relative to the end of this chunk
        self._pos = pos - n
        self._prev_sample = inp[-1]
        return out.tobytes()


def generate_dtmf(
    digits: str,
    sample_rate: int = 16000,
    tone_ms: int = 120,
    pause_ms: int = 80,
    amplitude: float = 0.28,
) -> bytes:
    """Synthesize standard DTMF dual-tone PCM16 audio for IVR navigation.

    Supports 0-9, *, #, A-D, and ',' (500ms pause).
    """
    out = array("h")
    tone_samples = max(1, int(sample_rate * tone_ms / 1000))
    pause_samples = max(1, int(sample_rate * pause_ms / 1000))
    comma_samples = max(1, int(sample_rate * 500 / 1000))
    fade_samples = min(int(sample_rate * 0.005), tone_samples // 4)
    scale = 32767.0 * amplitude / 2.0
    two_pi = 2.0 * math.pi

    for ch in digits.upper():
        if ch == ",":
            out.extend([0] * comma_samples)
            continue
        pair = DTMF_FREQS.get(ch)
        if not pair:
            continue
        f1, f2 = pair
        for i in range(tone_samples):
            t = i / sample_rate
            env = 1.0
            if fade_samples > 0:
                if i < fade_samples:
                    env = i / fade_samples
                elif i >= tone_samples - fade_samples:
                    env = (tone_samples - 1 - i) / fade_samples
            s = (math.sin(two_pi * f1 * t) + math.sin(two_pi * f2 * t)) * scale * env
            val = max(-32768, min(32767, int(round(s))))
            out.append(val)
        out.extend([0] * pause_samples)

    return out.tobytes()


def pcm16_rms(pcm: bytes) -> int:
    samples = _pcm_to_array(pcm)
    if not samples:
        return 0
    acc = sum(s * s for s in samples)
    return int(math.sqrt(acc / len(samples)))


class UplinkAGC:
    """Gentle automatic gain control for quiet phone-call uplink audio.

    Boosts soft caller speech (e.g. -20 dBFS from low iPhone earpiece volume)
    up toward target RMS (~3200) with smooth attack/release and soft limiting,
    while leaving silence/noise-floor untouched so VAD isn't false-triggered.
    """

    def __init__(
        self,
        target_rms: float = 3200.0,
        noise_gate_rms: float = 55.0,
        max_gain: float = 4.0,
    ) -> None:
        self.target_rms = target_rms
        self.noise_gate_rms = noise_gate_rms
        self.max_gain = max_gain
        self._gain = 1.0

    def reset(self) -> None:
        self._gain = 1.0

    def process(self, pcm: bytes) -> bytes:
        samples = _pcm_to_array(pcm)
        n = len(samples)
        if n == 0:
            return pcm
        rms = math.sqrt(sum(s * s for s in samples) / n)
        if rms >= self.noise_gate_rms:
            desired = min(self.max_gain, max(1.0, self.target_rms / rms))
            alpha = 0.25 if desired < self._gain else 0.08
            self._gain += (desired - self._gain) * alpha
        else:
            # Gently decay toward 1.0 during silence so background hiss isn't amplified
            self._gain += (1.0 - self._gain) * 0.03

        g = self._gain
        if g <= 1.02:
            return pcm

        out = array("h")
        for s in samples:
            v = int(round(s * g))
            if v > 30000:
                v = 30000 + int((v - 30000) * 0.15)
                if v > 32767:
                    v = 32767
            elif v < -30000:
                v = -30000 + int((v + 30000) * 0.15)
                if v < -32768:
                    v = -32768
            out.append(v)
        return out.tobytes()


class CallAnswerDetector:
    """Audio-only answer gate for mono 16 kHz PCM16, one 20 ms frame at a time.

    ``process(frame, timestamp)`` returns a one-shot reason or None. Timestamps
    are monotonic seconds at frame *start*. Missing packets never count as
    silence. ``take_preroll`` drains up to 500 ms of non-ringtone audio.

    WeChat's C/E/G arpeggio contains 130.81/164.81/196 Hz fundamentals and
    octave harmonics, repeating about every 3.12 s. An 80 ms sinusoidal
    projection separates these sustained notes from changing speech formants;
    a separate narrowband test covers cellular ringback and 500 Hz alerts.
    Brief note attacks/codec clicks are rejected by 180 ms speech stability.

    Silence alone cannot distinguish pickup, hangup, or a disconnected audio
    route. Ring-stop activation therefore also needs 240 ms of recent room
    audio. Digital zero and absent packets are deliberately insufficient.
    This is a signal heuristic, not telephone answer supervision; music or
    recorded announcements may still be acoustically ambiguous.
    """

    FRAME_BYTES = 640
    FRAME_SECONDS = 0.02
    WINDOW_SAMPLES = 1280

    def __init__(
        self,
        speech_rms: float = 150.0,
        speech_seconds: float = 0.18,
        wechat_gap_seconds: float = 2.4,
        cellular_gap_seconds: float = 6.0,
        room_seconds: float = 0.24,
        preroll_seconds: float = 0.5,
    ) -> None:
        if min(speech_rms, speech_seconds, wechat_gap_seconds,
               cellular_gap_seconds, room_seconds, preroll_seconds) <= 0:
            raise ValueError("Detector thresholds must be positive")
        self.speech_rms = speech_rms
        self.speech_seconds = speech_seconds
        self.wechat_gap_seconds = wechat_gap_seconds
        self.cellular_gap_seconds = cellular_gap_seconds
        self.room_seconds = room_seconds
        self._preroll_frames = max(1, math.ceil(preroll_seconds / self.FRAME_SECONDS))
        t = np.arange(self.WINDOW_SAMPLES) / 16000.0
        self._window = np.sqrt(np.hanning(self.WINDOW_SAMPLES))
        self._frame_window = np.hanning(320)
        notes = (130.8128, 164.8138, 195.9977, 261.6256, 329.6276,
                 391.9954, 523.2511, 659.2551, 783.9909, 1046.5023)
        waves = np.array([fn(2 * np.pi * hz * t)
                          for hz in notes for fn in (np.sin, np.cos)]).T
        basis = waves * self._window[:, None]
        self._note_projection = np.linalg.qr(basis)[0].T
        # Predict the newest frame from the preceding 60 ms. A historical
        # ringtone must not mask the first quiet syllable after abrupt pickup.
        self._predict_fit = np.linalg.pinv(basis[:-320])
        self._predict_waves = waves[-320:]
        self.reset()

    def reset(self) -> None:
        self.activated = False
        self.reason: str | None = None
        self.ringtone_heard = False
        self.last_frame_ringtone = False
        self._wechat = False
        self._last_timestamp: float | None = None
        self._last_ring: float | None = None
        self._speech_run = 0.0
        self._speech_levels = deque(maxlen=25)
        self._tone_run = 0.0
        self._history = np.zeros(self.WINDOW_SAMPLES)
        self._history_frames = 0
        self._preroll = deque(maxlen=self._preroll_frames)
        self._room = deque(maxlen=50)  # One second of observed frames.

    def take_preroll(self) -> bytes:
        pcm = b"".join(self._preroll)
        self._preroll.clear()
        return pcm

    def process(self, pcm16: bytes, timestamp: float) -> str | None:
        if len(pcm16) != self.FRAME_BYTES:
            raise ValueError("Expected one 640-byte / 20 ms PCM16 frame")
        if not math.isfinite(timestamp):
            raise ValueError("Timestamp must be finite")
        if self.activated:
            return None
        if self._last_timestamp is not None:
            gap = timestamp - self._last_timestamp
            if gap <= 0:
                return None  # Duplicate/out-of-order transport frame.
            if gap > 0.1:
                # No answer evidence may span a transport outage. Keep the
                # ringtone identity, but restart its silence clock on recovery.
                self._history.fill(0)
                self._history_frames = 0
                self._speech_run = self._tone_run = 0.0
                self._room.clear()
                self._speech_levels.clear()
                self._preroll.clear()
                if self.ringtone_heard:
                    self._last_ring = timestamp
        self._last_timestamp = timestamp
        samples = np.frombuffer(pcm16, dtype="<i2").astype(np.float64)
        samples -= samples.mean()  # DC is not speech or room tone.
        rms = float(np.sqrt(np.mean(samples * samples)))
        self._history[:-320] = self._history[320:]
        self._history[-320:] = samples
        self._history_frames += 1
        audio = self._history * self._window
        energy = float(audio @ audio)
        note_fit = float(np.sum((self._note_projection @ audio) ** 2)) / max(energy, 1.0)
        # On a single frame, a Hann-windowed tone occupies three FFT bins;
        # dual-tone ringback occupies six. Broadband speech does not.
        spectrum = np.abs(np.fft.rfft(samples * self._frame_window)) ** 2
        total = float(spectrum.sum())
        peaks = np.argpartition(spectrum, -6)[-6:]
        narrow = float(spectrum[peaks].sum()) / max(total, 1.0)
        dominant_hz = int(np.argmax(spectrum)) * 50
        tonal = narrow > 0.985 and 350 <= dominant_hz <= 1100
        predicted = self._predict_waves @ (self._predict_fit @ audio[:-320])
        prediction_error = float(np.mean((samples - predicted) ** 2)) / max(rms * rms, 1.0)
        musical = self._history_frames >= 4 and note_fit >= 0.78 and prediction_error < 0.35
        ringing = rms >= 30 and (musical or tonal)
        self.last_frame_ringtone = ringing
        if ringing:
            self._tone_run += self.FRAME_SECONDS
            if self._tone_run + 1e-9 >= 0.08:
                self.ringtone_heard = True
                if musical and not tonal:
                    self._wechat = True
                self._last_ring = timestamp + self.FRAME_SECONDS
                self._preroll.clear()
                self._room.clear()
            self._speech_run = 0.0
            self._speech_levels.clear()
        else:
            self._tone_run = 0.0
            self._preroll.append(pcm16)
            self._room.append((timestamp, rms >= 4.0))
            # Consecutive evidence rejects <=140 ms disconnect/click sounds
            # and the <=80 ms attacks at arpeggio boundaries.
            if rms >= self.speech_rms and self._history_frames >= 4:
                self._speech_run += self.FRAME_SECONDS
                self._speech_levels.append(rms)
            else:
                self._speech_run = 0.0
                self._speech_levels.clear()
            if self._speech_run + 1e-9 >= self.speech_seconds:
                # Without prior ringback, stationary broadband hiss is not
                # enough. Require voiced periodicity (60–400 Hz) or a changing
                # syllabic envelope. After ringback, non-tonal audio suffices.
                autocorr = np.fft.irfft(np.abs(np.fft.rfft(audio, n=4096)) ** 2, n=4096)
                voiced = float(np.max(autocorr[40:267])) / max(float(autocorr[0]), 1.0)
                modulation = max(self._speech_levels) / max(min(self._speech_levels), 1.0)
                if self.ringtone_heard or voiced >= 0.32 or modulation >= 1.8:
                    self.reason = "auto_speech"
            elif self.ringtone_heard and self._last_ring is not None:
                timeout = self.wechat_gap_seconds if self._wechat else self.cellular_gap_seconds
                recent = [present for ts, present in self._room if timestamp - ts < 1.0]
                if (timestamp + self.FRAME_SECONDS - self._last_ring >= timeout
                        and rms >= 4.0
                        and sum(recent) * self.FRAME_SECONDS + 1e-9 >= self.room_seconds):
                    self.reason = "auto_ring_stop"
        if self.reason:
            self.activated = True
            return self.reason
        return None
