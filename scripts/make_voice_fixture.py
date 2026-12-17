"""Regenerate the synthetic speech fixtures in backend/tests/fixtures with Kokoro.

Run:  uv run python scripts/make_voice_fixture.py [name ...]   (default: all)

The fixtures are synthetic speech (no human voice), 16 kHz mono 16-bit PCM, used by the
live tests: the STT round trip and the wake word (Phase 2b). Wake fixtures get 1 s of
silence before and after: openWakeWord scores its first frames as 0 while it warms up.
Written with the stdlib `wave` module. Needs the voice models.
"""

from __future__ import annotations

import sys
import wave
from pathlib import Path

import numpy as np

from jarvis.config import Settings
from jarvis.voice import models
from jarvis.voice.audio_io import STT_RATE, resample
from jarvis.voice.tts import voice_lang

FIXTURES = Path(__file__).resolve().parent.parent / "backend" / "tests" / "fixtures"
# name: (phrase, Kokoro voice, seconds of silence around it)
PHRASES = {
    "voice_roundtrip": (
        "Good evening Jarvis. Please set a timer for ten minutes.",
        "am_michael",
        0,
    ),
    "wake_hey_jarvis": ("Hey Jarvis!", "am_michael", 1.0),
    "wake_command": ("Hey Jarvis, what's the capital of Australia?", "am_michael", 1.0),
    "wake_negative": ("Good evening, how was your day at work?", "am_michael", 1.0),
}


def main(names: list[str]) -> None:
    from kokoro_onnx import Kokoro

    unknown = [n for n in names if n not in PHRASES]
    if unknown:
        raise SystemExit(f"unknown fixture(s) {unknown}; choose from {list(PHRASES)}")
    v = Settings().voice
    kdir = models.kokoro_dir(v.models_dir)
    k = Kokoro(str(kdir / models.KOKORO_MODEL), str(kdir / models.KOKORO_VOICES))
    for name in names or list(PHRASES):
        phrase, voice, pad = PHRASES[name]
        samples, sr = k.create(phrase, voice=voice, speed=1.0, lang=voice_lang(voice))
        audio = resample(np.asarray(samples, np.float32), sr, STT_RATE)
        silence = np.zeros(int(pad * STT_RATE), np.float32)
        audio = np.concatenate([silence, audio, silence])
        pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
        out = FIXTURES / f"{name}.wav"
        out.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(STT_RATE)
            w.writeframes(pcm.tobytes())
        print(f"wrote {out} ({audio.size / STT_RATE:.1f} s): {phrase!r}")


if __name__ == "__main__":
    main(sys.argv[1:])
