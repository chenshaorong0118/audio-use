"""OS TTS subprocess data boundaries and WAV format contracts."""

import os
import subprocess
import sys
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from providers.local_tts import synthesize_local_speech_16k as synthesize

PCM = b"\x12\x34" * 350


class LocalTTSTests(unittest.TestCase):
    def output(self, command, **kwargs):
        self.assertIs(kwargs["shell"], False)
        self.assertTrue(kwargs["check"])
        self.assertEqual(kwargs["timeout"], 20)
        path = command[command.index("-o") + 1] if command[0] == "/usr/bin/say" else kwargs["env"]["AUDIO_USE_TTS_WAV"]
        self.paths.append(path)
        self.assertTrue(Path(path).exists())
        with wave.open(path, "wb") as wav:
            wav.setnchannels(self.channels)
            wav.setframerate(self.rate)
            wav.setsampwidth(self.width)
            wav.writeframes(PCM)

    def setUp(self):
        self.paths = []
        self.channels, self.rate, self.width = 1, 16000, 2

    def tearDown(self):
        for path in self.paths:
            self.assertFalse(Path(path).exists(), "TTS must remove temporary WAVs")

    def test_say_untrusted_text_and_voice_remain_data_with_rate_and_pcm_extraction(self):
        text = "-o /tmp/evil; $(touch /tmp/evil) `whoami`\n你好 'quoted'"
        voice = "Alex; $(whoami)"
        with patch("providers.local_tts.subprocess.run", side_effect=self.output) as run:
            self.assertEqual(synthesize(text, voice=voice, rate_wpm=180, system="Darwin"), PCM)
        command = run.call_args.args[0]
        self.assertEqual(command, ["/usr/bin/say", "-f", "-", "-o", self.paths[0],
                                   "--data-format=LEI16@16000", "--channels=1", "-v", voice, "-r", "180"])
        self.assertNotIn(text, command)
        self.assertEqual(run.call_args.kwargs["input"], text.encode("utf-8"))

    def test_say_optional_flags_and_system_detection(self):
        with patch("providers.local_tts.platform.system", return_value="Darwin"), patch(
            "providers.local_tts.subprocess.run", side_effect=self.output,
        ) as run:
            self.assertEqual(synthesize("hello"), PCM)
        self.assertNotIn("-v", run.call_args.args[0])
        self.assertNotIn("-r", run.call_args.args[0])

    def test_invalid_wav_formats_are_rejected_and_cleaned(self):
        for channels, rate, width in ((2, 16000, 2), (1, 48000, 2), (1, 16000, 1)):
            with self.subTest(channels=channels, rate=rate, width=width):
                self.channels, self.rate, self.width = channels, rate, width
                with patch("providers.local_tts.subprocess.run", side_effect=self.output):
                    with self.assertRaisesRegex(RuntimeError, "mono 16 kHz PCM16"):
                        synthesize("hello", system="Darwin")

    def test_subprocess_failure_timeout_and_invalid_wav_are_cleaned(self):
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("say", 20),
                      subprocess.CalledProcessError(1, "say"), None):
            def fail(command, **kwargs):
                self.paths.append(command[command.index("-o") + 1])
                if error is not None:
                    raise error
            with self.subTest(error=type(error)), patch("providers.local_tts.subprocess.run", side_effect=fail):
                with self.assertRaises(RuntimeError):
                    synthesize("hello", system="Darwin")

    def test_truncated_pcm_is_rejected(self):
        def truncated(command, **kwargs):
            self.output(command, **kwargs)
            path = self.paths[-1]
            with open(path, "r+b") as wav:
                wav.truncate(os.path.getsize(path) - 2)
        with patch("providers.local_tts.subprocess.run", side_effect=truncated):
            with self.assertRaisesRegex(RuntimeError, "truncated"):
                synthesize("hello", system="Darwin")

    def test_windows_script_is_constant_and_text_voice_use_stdin_and_env(self):
        text, voice = "你好 '; $(Get-Process)\n`cmd`", "voice'; Stop-Process"
        with patch("providers.local_tts.subprocess.run", side_effect=self.output) as run:
            self.assertEqual(synthesize(text, voice=voice, rate_wpm=240, system="Windows"), PCM)
            first = run.call_args
            self.assertEqual(synthesize("another", system="Windows"), PCM)
            second = run.call_args
        self.assertEqual(first.args[0], second.args[0])
        self.assertEqual(first.args[0][:4], ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"])
        self.assertNotIn(text, first.args[0][-1])
        self.assertNotIn(voice, first.args[0][-1])
        self.assertEqual(first.kwargs["input"], text.encode("utf-8"))
        self.assertEqual(first.kwargs["env"]["AUDIO_USE_TTS_VOICE"], voice)
        self.assertEqual(first.kwargs["env"]["AUDIO_USE_TTS_RATE"], "240")
        self.assertEqual(second.kwargs["env"]["AUDIO_USE_TTS_VOICE"], "")
        self.assertEqual(second.kwargs["env"]["AUDIO_USE_TTS_RATE"], "")

    def test_windows_unavailable_is_runtime_error_and_cleans_up(self):
        def unavailable(command, **kwargs):
            self.paths.append(kwargs["env"]["AUDIO_USE_TTS_WAV"])
            raise FileNotFoundError()
        with patch("providers.local_tts.subprocess.run", side_effect=unavailable):
            with self.assertRaisesRegex(RuntimeError, "unavailable on Windows"):
                synthesize("hello", system="Windows")

    def test_invalid_input_and_unsupported_platform_never_spawn(self):
        with patch("providers.local_tts.subprocess.run") as run:
            for text in (None, "", " \n", "x" * 1001):
                with self.subTest(text=text), self.assertRaises(ValueError):
                    synthesize(text, system="Darwin")
            for options in ({"voice": ""}, {"voice": "x" * 129}, {"rate_wpm": True}, {"rate_wpm": 79}, {"rate_wpm": 401}):
                with self.subTest(options=options), self.assertRaises(ValueError):
                    synthesize("hello", system="Darwin", **options)
            with self.assertRaisesRegex(RuntimeError, "^Local TTS speech injection requires macOS or Windows$"):
                synthesize("hello", system="Linux")
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
