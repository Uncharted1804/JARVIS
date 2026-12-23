"""Voice loop (Phase 2a) with fake STT/TTS/audio: no microphone, speaker, models or GPU."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from jarvis.voice import models
from jarvis.voice.manager import MIC_BLOCKED, MIC_SILENT
from jarvis.voice.tts import CODE_NOTICE, SentenceChunker, to_speakable

from .conftest import (
    FakePlayer,
    FakeProvider,
    FakeRecorder,
    FakeSTT,
    FakeTTS,
    auth,
    make_voice,
    new_session,
    ws_connect,
)


def recv(ws, predicate, limit: int = 400) -> list[dict]:
    """Messages until `predicate` matches, skipping voice.level ticks."""
    out = []
    for _ in range(limit):
        m = ws.receive_json()
        if m["type"] == "voice.level":
            continue
        out.append(m)
        if predicate(m):
            return out
    raise AssertionError(f"condition not met; got {out}")


def greet(ws) -> dict:
    assert ws.receive_json()["type"] == "hello"
    assert ws.receive_json()["type"] == "state"
    mode = ws.receive_json()
    assert mode["type"] == "voice.listening_mode"
    return mode


def is_type(t):
    return lambda m: m["type"] == t


def states(msgs) -> list[str]:
    return [m["state"] for m in msgs if m["type"] == "state"]


# ---- protocol validation ----------------------------------------------------------------


@pytest.mark.parametrize(
    "msg",
    [
        {"type": "voice.mode", "mode": "shout"},
        {"type": "voice.mode"},
        {"type": "voice.ptt_start"},
        {"type": "voice.ptt_stop", "session_id": ""},
        {"type": "voice.unknown"},
    ],
)
def test_bad_voice_messages_are_rejected(make_client, msg) -> None:
    c = make_client(voice=make_voice())
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json(msg)
        err = ws.receive_json()
    assert err["type"] == "chat.error" and err["code"] == "bad_message"


def test_stop_speaking_and_mode_need_no_session(make_client) -> None:
    c = make_client(voice=make_voice())
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.stop_speaking"})
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "hi"})
        first = recv(ws, lambda m: True)[0]
    assert first == {"v": 1, "type": "state", "state": "thinking", "session_id": sid}


# ---- push-to-talk state machine -----------------------------------------------------------


def test_ptt_happy_path_transcript_goes_through_chat(make_client) -> None:
    p = FakeProvider(deltas=["Good evening. ", "I can chat."])
    rec = FakeRecorder()
    c = make_client(p, voice=make_voice(recorder=rec))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        assert recv(ws, is_type("state"))[-1]["state"] == "listening"
        level = ws.receive_json()
        assert level["type"] == "voice.level" and 0 <= level["rms"] <= 1
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})
        msgs = recv(ws, is_type("chat.done"))
        idle = recv(ws, is_type("state"))
    assert states(msgs) == ["transcribing", "thinking", "speaking"]
    assert idle[-1]["state"] == "idle"
    tr = next(m for m in msgs if m["type"] == "voice.transcript")
    assert tr == {
        "v": 1,
        "type": "voice.transcript",
        "session_id": sid,
        "text": "Good evening JARVIS, what can you do?",
        "stt_ms": 123,
        "audio_s": 2.0,
    }
    assert p.calls[0][-1] == {"role": "user", "content": "Good evening JARVIS, what can you do?"}
    assert rec.starts == 1 and rec.stops == 1 and not rec.active


def test_double_start_and_stop_without_start_are_ignored(make_client) -> None:
    rec = FakeRecorder()
    c = make_client(voice=make_voice(recorder=rec))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})  # stop without start
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})  # key repeat
        msgs = recv(ws, is_type("state"))
        assert msgs == [{"v": 1, "type": "state", "state": "listening", "session_id": sid}]
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})
        recv(ws, is_type("chat.done"))
    assert rec.starts == 1 and rec.stops == 1


def test_max_length_stops_recording_by_itself(make_client) -> None:
    rec = FakeRecorder()
    c = make_client(voice=make_voice(recorder=rec, max_record_s=0.2))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})  # never released
        msgs = recv(ws, is_type("voice.transcript"))
    assert states(msgs) == ["listening", "transcribing"]
    assert rec.stops == 1 and not rec.active


@pytest.mark.parametrize(
    ("audio", "stt_text"),
    [
        (np.full(1600, 0.01, np.float32), "ignored"),  # 0.1 s tap: STT not even called
        (None, ""),  # VAD removed everything
        (None, " ... "),  # punctuation only
    ],
)
def test_no_speech_means_no_chat_request(make_client, audio, stt_text) -> None:
    p = FakeProvider()
    stt = FakeSTT(text=stt_text)
    c = make_client(p, voice=make_voice(stt=stt, recorder=FakeRecorder(audio=audio)))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        recv(ws, is_type("state"))
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})
        msgs = recv(ws, lambda m: m["type"] == "state" and m["state"] == "idle")
    tr = next(m for m in msgs if m["type"] == "voice.transcript")
    assert tr["text"] == ""
    assert p.calls == []
    if audio is not None:
        assert stt.calls == 0


def test_digital_silence_reports_a_muted_mic(make_client) -> None:
    p = FakeProvider()
    c = make_client(p, voice=make_voice(recorder=FakeRecorder(audio=np.zeros(32000, np.float32))))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        recv(ws, is_type("state"))
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})
        msgs = recv(ws, lambda m: m["type"] == "state" and m["state"] == "idle")
    err = next(m for m in msgs if m["type"] == "voice.error")
    assert err["code"] == "mic_unavailable" and err["message"] == MIC_SILENT
    assert p.calls == []


def test_blocked_mic_is_a_clear_error(make_client) -> None:
    c = make_client(voice=make_voice(recorder=FakeRecorder(blocked=True)))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        msgs = recv(ws, is_type("state"))
    assert msgs[0]["type"] == "voice.error" and msgs[0]["code"] == "mic_unavailable"
    assert "Let desktop apps access your microphone" in msgs[0]["message"]
    assert msgs[0]["message"] == MIC_BLOCKED
    assert msgs[-1]["state"] == "idle"


def test_models_missing_never_opens_mic_or_downloads(make_client) -> None:
    rec = FakeRecorder()
    c = make_client(voice=make_voice(recorder=rec, models_present=False))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        err = recv(ws, is_type("voice.error"))[-1]
    assert err["code"] == "voice_models_missing"
    assert "fetch-voice-models.ps1" in err["message"]
    assert rec.starts == 0


def test_stt_failure_is_reported(make_client) -> None:
    p = FakeProvider()
    c = make_client(p, voice=make_voice(stt=FakeSTT(fail=True)))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        recv(ws, is_type("state"))
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})
        msgs = recv(ws, lambda m: m["type"] == "state" and m["state"] == "idle")
    assert next(m for m in msgs if m["type"] == "voice.error")["code"] == "stt_failed"
    assert p.calls == []


def test_voice_disabled(make_client) -> None:
    c = make_client(voice=make_voice(enabled=False))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        assert recv(ws, is_type("voice.error"))[-1]["code"] == "voice_disabled"


def test_disconnect_while_listening_closes_the_mic(make_client) -> None:
    rec = FakeRecorder()
    c = make_client(voice=make_voice(recorder=rec))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        recv(ws, is_type("state"))
    # Leaving the block waits for the server's disconnect cleanup, which is shielded from
    # the test client's cancel: the mic is closed by now, with no clock involved.
    assert not rec.active and rec.stops == 1


def test_disconnect_cleanup_survives_the_handler_being_cancelled(make_client) -> None:
    """The race behind the old flake, made certain: the cleanup is still awaiting when the
    test client cancels the handler (as it does right after closing). Unshielded, the
    cancel cut it before the mic was closed."""
    rec = FakeRecorder()
    v = make_voice(recorder=rec)
    sync = v._sync_listening

    async def slow_sync() -> None:
        await asyncio.sleep(0.3)  # still running when the cancel arrives
        await sync()

    v._sync_listening = slow_sync  # type: ignore[method-assign]
    c = make_client(voice=v)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        recv(ws, is_type("state"))
    assert not rec.active and rec.stops == 1


class _SlowStartRecorder(FakeRecorder):
    """start() blocks until the test releases it (the mic takes a while to open)."""

    def __init__(self) -> None:
        super().__init__()
        self.entered, self.release = threading.Event(), threading.Event()

    def start(self) -> None:
        self.entered.set()
        assert self.release.wait(5)
        super().start()


def test_disconnect_while_the_mic_is_opening_closes_it(make_client) -> None:
    rec = _SlowStartRecorder()
    c = make_client(voice=make_voice(recorder=rec))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        assert rec.entered.wait(2)
    time.sleep(0.2)  # the Bridge has seen the disconnect while start() is still blocked
    rec.release.set()
    deadline = time.monotonic() + 3
    while (rec.active or rec.stops < 1) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert rec.starts == 1 and rec.stops == 1 and not rec.active


# ---- speaking -------------------------------------------------------------------------------


def _voice_chat(ws, sid, text="hi"):
    ws.send_json({"type": "voice.mode", "mode": "voice"})
    ws.send_json({"type": "chat.send", "session_id": sid, "text": text})


def test_voice_mode_speaks_sentence_by_sentence(make_client) -> None:
    tts = FakeTTS()
    p = FakeProvider(deltas=["Good eve", "ning. How are", " you?\n```py\nx=1\n```\nDone"])
    c = make_client(p, voice=make_voice(tts=tts))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        _voice_chat(ws, sid)
        msgs = recv(ws, lambda m: m["type"] == "voice.speaking" and not m["active"])
    speaking = [m["active"] for m in msgs if m["type"] == "voice.speaking"]
    assert speaking == [True, False]
    assert tts.spoken == ["Good evening.", "How are you?", CODE_NOTICE, "Done"]


def test_text_mode_does_not_speak(make_client) -> None:
    tts = FakeTTS()
    c = make_client(voice=make_voice(tts=tts))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "text"})
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "hi"})
        msgs = recv(ws, lambda m: m["type"] == "state" and m["state"] == "idle")
    assert tts.spoken == []
    assert not any(m["type"].startswith("voice.") for m in msgs)


def test_stop_speaking_silences_audio_but_text_keeps_streaming(make_client) -> None:
    player = FakePlayer(hold=True)  # audio "plays" until stopped
    p = FakeProvider(deltas=["One. ", "Two. ", "Three. ", "Four."], delay=0.05)
    c = make_client(p, voice=make_voice(player=player))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        _voice_chat(ws, sid)
        recv(ws, lambda m: m["type"] == "voice.speaking" and m["active"])
        ws.send_json({"type": "voice.stop_speaking"})
        msgs = recv(ws, is_type("chat.done"))
    off = [m for m in msgs if m["type"] == "voice.speaking"]
    assert off and off[0]["active"] is False
    assert player.stops >= 1
    done = msgs[-1]
    assert done["stop_reason"] == "end_turn"  # the text reply finished normally
    assert "".join(m["text"] for m in msgs if m["type"] == "chat.delta")


def test_chat_cancel_also_stops_speech(make_client) -> None:
    player = FakePlayer(hold=True)
    p = FakeProvider(deltas=["One. ", "Two. ", "Three. ", "Four. "] * 5, delay=0.05)
    c = make_client(p, voice=make_voice(player=player))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        _voice_chat(ws, sid)
        recv(ws, lambda m: m["type"] == "voice.speaking" and m["active"])
        ws.send_json({"type": "chat.cancel", "session_id": sid})
        msgs = recv(ws, is_type("chat.done"))
    assert any(m["type"] == "voice.speaking" and m["active"] is False for m in msgs)
    assert msgs[-1]["stop_reason"] == "cancelled"
    assert player.stops >= 1


def test_ptt_during_speech_interrupts_it(make_client) -> None:
    player = FakePlayer(hold=True)
    p = FakeProvider(deltas=["One. ", "Two. "] * 10, delay=0.05)
    c = make_client(p, voice=make_voice(player=player))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        _voice_chat(ws, sid)
        recv(ws, lambda m: m["type"] == "voice.speaking" and m["active"])
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        msgs = recv(ws, lambda m: m["type"] == "state" and m["state"] == "listening")
    assert any(m["type"] == "voice.speaking" and m["active"] is False for m in msgs)
    assert any(m["type"] == "chat.done" and m["stop_reason"] == "cancelled" for m in msgs)


def test_tts_failure_keeps_text(make_client) -> None:
    c = make_client(
        FakeProvider(deltas=["Hello there. ", "Bye."]), voice=make_voice(tts=FakeTTS(fail=True))
    )
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        _voice_chat(ws, sid)
        msgs = recv(ws, is_type("chat.done"))
    assert any(m["type"] == "voice.error" and m["code"] == "tts_failed" for m in msgs)
    assert msgs[-1]["stop_reason"] == "end_turn"


# ---- audit and health -------------------------------------------------------------------------


def test_audit_has_no_transcript_text(make_client, settings) -> None:
    from jarvis.audit import AuditLog

    audit = AuditLog(settings.audit.dir, log_content=False)
    secret = "my bank PIN is four four seven one"
    c = make_client(voice=make_voice(stt=FakeSTT(text=secret), audit=audit))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        recv(ws, is_type("state"))
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})
        recv(ws, lambda m: m["type"] == "voice.speaking" and not m["active"])
    text = "".join(p.read_text(encoding="utf-8") for p in settings.audit.dir.glob("*.jsonl"))
    recs = [json.loads(line) for line in text.splitlines()]
    events = [r["event"] for r in recs]
    assert "voice.transcribed" in events and "voice.spoken" in events
    tr = next(r for r in recs if r["event"] == "voice.transcribed")
    assert tr["chars"] == len(secret) and tr["stt_ms"] == 123 and "content" not in tr
    assert "four four seven" not in text and "PIN" not in text


def test_no_audio_files_written(make_client, tmp_path) -> None:
    before = {p for p in Path(tmp_path).rglob("*")}
    c = make_client(voice=make_voice())
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        recv(ws, is_type("state"))
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})
        recv(ws, lambda m: m["type"] == "voice.speaking" and not m["active"])
    new = {p for p in Path(tmp_path).rglob("*")} - before
    assert not [p for p in new if p.suffix.lower() in (".wav", ".mp3", ".flac", ".ogg", ".raw")]


def test_health_voice_disabled_by_default_in_tests(make_client) -> None:
    v = make_client().get("/health").json()["voice"]
    assert v["enabled"] is False and v["stt"]["loaded"] is False


# ---- text preparation ---------------------------------------------------------------------------


def _chunk(text: str, step: int = 3) -> list[str]:
    c, out = SentenceChunker(), []
    for i in range(0, len(text), step):
        out += c.feed(text[i : i + step])
    return out + c.flush()


def test_chunker_emits_first_sentence_before_the_reply_ends() -> None:
    c = SentenceChunker()
    assert c.feed("Good evening. The rest is still") == ["Good evening."]
    assert c.feed(" coming") == []
    assert c.flush() == ["The rest is still coming"]


def test_chunker_speaks_a_long_first_sentence_from_its_first_clause() -> None:
    reply = "I cannot set a timer directly, as I lack access. However, I can, if you like, help."
    c = SentenceChunker()
    assert c.feed("I cannot set a timer directly, as I") == ["I cannot set a timer directly,"]
    assert _chunk(reply) == [
        "I cannot set a timer directly,",
        "as I lack access.",
        "However, I can, if you like, help.",  # only the first chunk is split
    ]
    # a short clause or an earlier sentence end does not split
    assert _chunk("Yes, sir. All systems, as far as I know, are fine.") == [
        "Yes, sir.",
        "All systems, as far as I know, are fine.",
    ]
    # three words are enough for a first clause
    assert _chunk("No timers yet, and I can't keep time either. Ten minutes.") == [
        "No timers yet,",
        "and I can't keep time either.",
        "Ten minutes.",
    ]
    assert _chunk("Evening, Shaurya. What now?") == ["Evening, Shaurya.", "What now?"]


def test_chunker_breaks_a_run_on_first_sentence_before_a_clause_conjunction() -> None:
    run_on = "The word queue comes from an old French word for a tail because lines look like one."
    assert _chunk(run_on) == [
        "The word queue comes from an old French word for a tail",
        "because lines look like one.",
    ]
    # "and"/"or" often join nouns, and short openings never break
    noun = "A GPU is a specialised processor for graphics and heavy calculations."
    assert _chunk(noun) == [noun]
    assert _chunk("I see so many options.") == ["I see so many options."]


def test_chunker_keeps_abbreviations_and_decimals() -> None:
    assert _chunk("Use e.g. TCP. It is 3.5 times faster. Mr. Smith agrees!") == [
        "Use e.g. TCP.",
        "It is 3.5 times faster.",
        "Mr. Smith agrees!",
    ]


def test_chunker_strips_markdown_and_skips_code() -> None:
    text = (
        "### Plan\n1. **Bold** step with `ls`.\n- See [docs](https://x.y).\n"
        "```python\nprint('secret code')\n```\nAfter.\n```js\nmore()\n```\nEnd"
    )
    assert _chunk(text) == ["Plan", "Bold step with ls.", "See docs.", CODE_NOTICE, "After.", "End"]


def test_to_speakable() -> None:
    assert to_speakable("**Note:** visit https://example.com now") == "Note: visit now"
    assert to_speakable("| a | b |") == "a, b"
    assert to_speakable("---") == ""
    assert to_speakable("snake_case_name stays") == "snake_case_name stays"


# ---- model files --------------------------------------------------------------------------------


def test_manifest_is_official_and_pinned(tmp_path) -> None:
    files = models.manifest(tmp_path, "small")
    assert len(files) == 6
    for f in files:
        assert f.url.startswith(
            (
                "https://huggingface.co/Systran/faster-whisper-small/resolve/"
                "536b0662742c02347bc0e980a01041f333bce120/",
                "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/",
            )
        )
        assert f.algo in ("sha256", "git") and len(f.digest) in (40, 64)
    assert len(models.missing(tmp_path, "small")) == 6


def test_verify_sha256_and_git_blob_ids(tmp_path) -> None:
    data = b"hello voice"
    p = tmp_path / "x.bin"
    p.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    git = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
    assert models.verify(models.ModelFile(p, "", len(data), "sha256", sha))
    assert models.verify(models.ModelFile(p, "", len(data), "git", git))
    assert not models.verify(models.ModelFile(p, "", len(data), "sha256", "0" * 64))
    assert not models.verify(models.ModelFile(p, "", len(data) + 1, "sha256", sha))


def test_status_command_never_downloads(tmp_path, monkeypatch, capsys) -> None:
    import urllib.request

    def boom(*a, **k):
        raise AssertionError("network used")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setenv("JARVIS_VOICE__MODELS_DIR", str(tmp_path))
    assert models.main(["status"]) == 0
    assert "models_present=no" in capsys.readouterr().out


def test_sessions_api_unaffected_by_voice(make_client) -> None:
    c = make_client(voice=make_voice())
    assert c.get("/api/sessions", headers=auth()).status_code == 200


# ---- warm-up at startup -----------------------------------------------------------------


class _WarmProvider(FakeProvider):
    def __init__(self) -> None:
        super().__init__()
        self.warmed = threading.Event()
        self.warm_tools: list | None = None

    async def warmup(self, tools: list | None = None) -> None:
        # Tool definitions are part of the prompt prefix, so warm-up must send them too.
        self.warm_tools = tools
        self.warmed.set()


def test_startup_warms_voice_models_and_the_llm(make_client, settings) -> None:
    p = _WarmProvider()
    v = make_voice(warmup=True)
    settings.voice = settings.voice.model_copy(update={"enabled": True, "warmup": True})
    make_client(p, v)
    assert p.warmed.wait(2)
    assert {t["function"]["name"] for t in p.warm_tools} >= {"web_search", "get_time"}
    deadline = time.monotonic() + 2
    while not (v.stt.loaded and v.tts.loaded) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert v.stt.loaded and v.tts.loaded


def test_no_llm_warmup_when_voice_is_off(make_client) -> None:
    p = _WarmProvider()
    make_client(p)  # tests' default: voice disabled
    assert not p.warmed.wait(0.3)


def test_gpu_kept_warm_only_while_listening(make_client, monkeypatch) -> None:
    import jarvis.voice.manager as mgr

    monkeypatch.setattr(mgr, "GPU_WARM_EVERY_S", 0.05)
    stt = FakeSTT()
    c = make_client(voice=make_voice(stt=stt))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        assert stt.warm_pings == 0
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        recv(ws, is_type("state"))
        time.sleep(0.3)
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})
        recv(ws, is_type("voice.transcript"))
        during = stt.warm_pings
        time.sleep(0.3)
        assert during >= 2 and stt.warm_pings == during  # stopped at release


def test_gpu_keep_warm_can_be_turned_off(make_client, monkeypatch) -> None:
    import jarvis.voice.manager as mgr

    monkeypatch.setattr(mgr, "GPU_WARM_EVERY_S", 0.05)
    stt = FakeSTT()
    v = make_voice(stt=stt)
    v.cfg.stt.keep_gpu_warm = False
    c = make_client(voice=v)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        recv(ws, is_type("state"))
        time.sleep(0.2)
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})
        recv(ws, is_type("voice.transcript"))
    assert stt.warm_pings == 0
