"""Regenerate backend/tests/fixtures/voice_roundtrip.wav with Kokoro (needs voice models).

Run:  uv run python scripts/make_voice_fixture.py

The fixture is synthetic speech (no human voice), 16 kHz mono 16-bit PCM, used by the
live STT round-trip test. Written with the stdlib `wave` module.
"""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

from jarvis.config import Settings
from jarvis.voice import models
from jarvis.voice.audio_io import STT_RATE, resample
from jarvis.voice.tts import voice_lang

PHRASE = "Good evening Jarvis. Please set a timer for ten minutes."
OUT = (
    Path(__file__).resolve().parent.parent
    / "backend"
    / "tests"
    / "fixtures"
    / "voice_roundtrip.wav"
)


def main() -> None:
    from kokoro_onnx import Kokoro

    v = Settings().voice
    kdir = models.kokoro_dir(v.models_dir)
    k = Kokoro(str(kdir / models.KOKORO_MODEL), str(kdir / models.KOKORO_VOICES))
    samples, sr = k.create(PHRASE, voice="am_michael", speed=1.0, lang=voice_lang("am_michael"))
    audio = resample(np.asarray(samples, np.float32), sr, STT_RATE)
    pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(OUT), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(STT_RATE)
        w.writeframes(pcm.tobytes())
    print(f"wrote {OUT} ({audio.size / STT_RATE:.1f} s): {PHRASE!r}")


if __name__ == "__main__":
    main()
