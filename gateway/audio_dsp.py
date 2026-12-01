"""Pure-Python low-latency PCM16 DSP helpers (zero C build dependencies).

Works identically on Windows, macOS, and Linux:
  - Streaming linear resampler (16 kHz <-> 24 kHz) with cross-chunk continuity
  - ITU-T Q.23 DTMF tone generator for navigating IVR phone trees via audio
  - Fast RMS audio level meter
"""

from __future__ import annotations

import math
from array import array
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
