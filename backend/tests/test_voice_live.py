"""Opt-in live voice tests (real models; real devices only with JARVIS_VOICE_LIVE=1).

    $env:JARVIS_LIVE_TESTS = "1"; uv run pytest -m live -s backend/tests/test_voice_live.py
    $env:JARVIS_VOICE_LIVE = "1"   # additionally: real speaker and microphone

Needs the voice models (scripts\\fetch-voice-models.ps1).
"""

from __future__ import annotations

import asyncio
import os
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from jarvis.config import Settings
from jarvis.voice import models
from jarvis.voice.audio_io import SoundDevicePlayer, SoundDeviceRecorder
from jarvis.voice.manager import build_voice, strip_wake_word
from jarvis.voice.tts import Speaker
from jarvis.voice.wake import FRAME, OpenWakeWordDetector, SileroVAD, WakeEngine

FIXTURE = Path(__file__).parent / "fixtures" / "voice_roundtrip.wav"

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("JARVIS_LIVE_TESTS") != "1",
        reason="live test; set JARVIS_LIVE_TESTS=1 to run",
    ),
]
devices = pytest.mark.skipif(
    os.environ.get("JARVIS_VOICE_LIVE") != "1",
    reason="uses the real speaker/microphone; set JARVIS_VOICE_LIVE=1",
)


@pytest.fixture(scope="module")
def voice():
    cfg = Settings().voice
    if models.missing(cfg.models_dir, cfg.stt.model):
        pytest.fail("voice models missing; run scripts\\fetch-voice-models.ps1")
    return build_voice(cfg)


def _read_fixture() -> np.ndarray:
    with wave.open(str(FIXTURE), "rb") as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    return pcm.astype(np.float32) / 32768


async def test_live_stt_roundtrip(voice) -> None:
    await voice.stt.load()
    audio = _read_fixture()
    await voice.stt.transcribe(audio)  # first call after load is slower; measure the second
    t = await voice.stt.transcribe(audio)
    words = t.text.lower()
    print(f"\nSTT [{voice.stt.device}] {t.stt_ms} ms for {t.audio_s} s audio: {t.text!r}")
    assert "evening" in words and "timer" in words
    assert "ten minutes" in words or "10 minutes" in words


async def test_live_tts_time_to_first_audio(voice) -> None:
    await voice.tts.load()
    first = "Good evening."
    t0 = time.perf_counter()
    samples, sr = await voice.tts.synthesize(first)
    ttfa = (time.perf_counter() - t0) * 1000
    long = "TCP congestion control keeps senders from overwhelming the network."
    t0 = time.perf_counter()
    s2, _ = await voice.tts.synthesize(long)
    rtf = (time.perf_counter() - t0) / (s2.size / sr)
    print(f"\nTTS [{voice.tts.voice}] first sentence {ttfa:.0f} ms; RTF {rtf:.2f}")
    assert samples.size > 0 and sr == 24000
    assert ttfa < 2000 and rtf < 1.0


@devices
async def test_live_speaker_first_audio_and_stop_latency(voice) -> None:
    await voice.warmup()  # what the Bridge does at startup: PortAudio, STT, TTS
    player = SoundDevicePlayer(voice.cfg.output_device)
    sp = Speaker(voice.tts, player)
    events: list[tuple[float, dict]] = []

    async def emit(msg):
        events.append((time.monotonic(), msg))

    reply = (
        "Good evening. TCP congestion control is how a sender decides how much data "
        "to put on the network. It starts slowly, grows the window, and backs off "
        "when it sees loss. That keeps the internet from collapsing under load."
    )
    mark = time.monotonic()
    await sp.begin(emit, "live", mark=mark)
    for i in range(0, len(reply), 6):  # ~40 tokens/s, like qwen3:8b
        sp.feed(reply[i : i + 6])
        await asyncio.sleep(0.03)
    sp.end()
    for _ in range(200):
        if sp.active:
            break
        await asyncio.sleep(0.02)
    assert sp.active, "speech never started"
    first = sp.first_audio_ms
    await asyncio.sleep(1.5)
    t0 = time.perf_counter()
    stopped = await sp.stop()
    stop_ms = (time.perf_counter() - t0) * 1000
    await asyncio.sleep(0.2)
    print(
        f"\nrelease -> first audio {first} ms; stop() took {stop_ms:.0f} ms; "
        f"level after stop {player.level}"
    )
    assert stopped and player.level == 0.0
    assert stop_ms < 200
    assert first is not None and first < 2500
    await sp.close()


@devices
def test_live_mic_opens_only_while_recording(voice) -> None:
    rec = SoundDeviceRecorder(voice.cfg.input_device, max_seconds=5)
    assert not rec.active
    rec.start()
    assert rec.active
    time.sleep(1.0)
    audio = rec.stop()
    assert not rec.active
    peak = float(np.abs(audio).max()) if audio.size else 0.0
    print(
        f"\nmic: {audio.size / 16000:.2f} s at 16 kHz, peak {peak:.6f}"
        + ("  (digital silence: mic muted?)" if peak < 1e-4 else "")
    )
    assert 0.8 < audio.size / 16000 < 1.3


# ---- wake word (Phase 2b) --------------------------------------------------------------


def _wav(name: str) -> np.ndarray:
    with wave.open(str(FIXTURE.parent / f"{name}.wav"), "rb") as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").copy()


def _frames(pcm: np.ndarray):
    for i in range(0, pcm.size - FRAME + 1, FRAME):
        yield pcm[i : i + FRAME]


@pytest.fixture(scope="module")
def wake():
    cfg = Settings().voice
    if models.wake_missing(cfg.models_dir):
        pytest.fail("wake models missing; run scripts\\fetch-voice-models.ps1")
    det = OpenWakeWordDetector(models.wake_dir(cfg.models_dir), cfg.wake.model)
    t0 = time.perf_counter()
    det.load()
    print(f"\nwake model loaded in {(time.perf_counter() - t0) * 1000:.0f} ms")
    return det


def test_live_wake_word_scores_fixture_above_threshold_and_other_speech_below(wake) -> None:
    threshold = Settings().voice.wake.threshold
    scores = {}
    for name in ("wake_hey_jarvis", "wake_command", "wake_negative"):
        wake.reset()
        t0 = time.perf_counter()
        frames = list(_frames(_wav(name)))
        scores[name] = max(wake.score(f) for f in frames)
        ms = (time.perf_counter() - t0) * 1000 / len(frames)
        print(f"{name}: max score {scores[name]:.3f} ({ms:.1f} ms per 80 ms frame)")
    assert scores["wake_hey_jarvis"] >= threshold
    assert scores["wake_command"] >= threshold
    assert scores["wake_negative"] < threshold


async def test_live_wake_command_through_engine_vad_and_stt(wake, voice) -> None:
    """Real wake model + Silero VAD + Whisper: the command comes out, wake word stripped."""
    cfg = Settings().voice
    vad = SileroVAD(models.wake_dir(cfg.models_dir))
    vad.load()
    wake.reset()
    engine = WakeEngine(cfg.wake, wake, vad)
    pcm = np.concatenate([_wav("wake_command"), np.zeros(16000, np.int16)])
    events, now = [], 1000.0
    for f in _frames(pcm):
        events += engine.process(f, now)
        now += FRAME / 16000
    kinds = [type(e).__name__ for e in events]
    assert kinds == ["Wake", "Utterance"], kinds
    utt = events[1]
    await voice.stt.load()
    t = await voice.stt.transcribe(utt.audio)
    text = strip_wake_word(t.text)
    print(f"utterance {utt.audio.size / 16000:.2f} s ({utt.reason}); STT {t.text!r} -> {text!r}")
    assert utt.reason == "silence"
    assert "capital of australia" in text.lower()
    assert not text.lower().startswith(("hey", "jarvis"))


@devices
def test_live_always_listening_shares_and_releases_the_mic(voice) -> None:
    rec = SoundDeviceRecorder(voice.cfg.input_device, max_seconds=5)
    got: list[int] = []
    rec.listen(lambda block, rate: got.append(block.size))
    assert rec.active
    time.sleep(0.5)
    rec.start()  # push-to-talk on the same stream
    time.sleep(0.5)
    audio = rec.stop()
    assert rec.active and rec.opens == 1  # still listening, never opened twice
    rec.unlisten()
    assert not rec.active  # switched off: the device is closed
    print(f"\nwake listener got {sum(got) / 16000:.2f} s; push-to-talk {audio.size / 16000:.2f} s")
    assert sum(got) > 0.8 * 16000 and 0.3 < audio.size / 16000 < 0.8
