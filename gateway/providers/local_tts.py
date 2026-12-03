"""Keyless OS speech synthesis, isolated from the real-time audio loop."""

from __future__ import annotations

import os
import platform
import subprocess
import tempfile
import wave


# All user data travels through stdin, environment values, or separate argv
# elements. This script is constant, including when text/voice contain quotes.
_WINDOWS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$speech = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
    if ($env:AUDIO_USE_TTS_VOICE) { $speech.SelectVoice($env:AUDIO_USE_TTS_VOICE) }
    if ($env:AUDIO_USE_TTS_RATE) {
        # System.Speech exposes relative speed (-10..10), not words/minute.
        $rate = [Math]::Round(([int]$env:AUDIO_USE_TTS_RATE - 200) / 20.0)
        $speech.Rate = [int][Math]::Max(-10, [Math]::Min(10, $rate))
    }
    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo -ArgumentList 16000, ([System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen), ([System.Speech.AudioFormat.AudioChannel]::Mono)
    $speech.SetOutputToWaveFile($env:AUDIO_USE_TTS_WAV, $format)
    $speech.Speak([Console]::In.ReadToEnd())
} finally {
    $speech.Dispose()
}
"""


def synthesize_local_speech_16k(
    text: str, *, voice: str | None = None, rate_wpm: int | None = None,
    system: str | None = None,
) -> bytes:
    """Return mono PCM16 LE at 16 kHz using macOS say or Windows SAPI.

    Windows speed is an approximation of WPM using SAPI's relative rate.
    No network service or credentials are used. Failures are RuntimeErrors so
    callers can keep the voice session alive when OS speech is unavailable.
    """
    if not isinstance(text, str) or not text.strip() or len(text) > 1000:
        raise ValueError("Local TTS text must contain 1 to 1000 characters")
    if voice is not None and (not isinstance(voice, str) or not voice.strip() or len(voice) > 128):
        raise ValueError("Local TTS voice must contain 1 to 128 characters")
    if rate_wpm is not None and (type(rate_wpm) is not int or not 80 <= rate_wpm <= 400):
        raise ValueError("Local TTS rate must be an integer from 80 to 400")
    system = platform.system() if system is None else system
    if system not in ("Darwin", "Windows"):
        raise RuntimeError("Local TTS speech injection requires macOS or Windows")

    path = None
    try:
        fd, path = tempfile.mkstemp(suffix=".wav", prefix="audio-use-tts-")
        os.close(fd)
        if system == "Darwin":
            command = ["/usr/bin/say", "-f", "-", "-o", path,
                       "--data-format=LEI16@16000", "--channels=1"]
            if voice is not None:
                command += ["-v", voice]
            if rate_wpm is not None:
                command += ["-r", str(rate_wpm)]
            subprocess.run(command, input=text.encode("utf-8"), capture_output=True,
                           shell=False, check=True, timeout=20)
        else:
            env = {**os.environ, "AUDIO_USE_TTS_WAV": path,
                   "AUDIO_USE_TTS_VOICE": voice or "",
                   "AUDIO_USE_TTS_RATE": str(rate_wpm) if rate_wpm is not None else ""}
            # Windows PowerShell (rather than pwsh) includes .NET System.Speech.
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                            "[Console]::InputEncoding = [System.Text.Encoding]::UTF8;" + _WINDOWS_SCRIPT],
                           input=text.encode("utf-8"), env=env, capture_output=True,
                           shell=False, check=True, timeout=20)
        with wave.open(path, "rb") as wav:
            if (wav.getnchannels(), wav.getframerate(), wav.getsampwidth(), wav.getcomptype()) != (1, 16000, 2, "NONE"):
                raise RuntimeError("Local TTS must produce mono 16 kHz PCM16 WAV")
            pcm = wav.readframes(wav.getnframes())
            if len(pcm) != wav.getnframes() * 2:
                raise RuntimeError("Local TTS produced truncated PCM")
            return pcm
    except (OSError, subprocess.SubprocessError, wave.Error, EOFError) as exc:
        raise RuntimeError(f"Local TTS unavailable on {system}") from exc
    finally:
        if path is not None:
            os.unlink(path)
