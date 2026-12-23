"""Phase 2b: wake word, hands-free listening, barge-in, global hotkeys, privacy.

No microphone, models or keyboard hook: the fakes in conftest stand in for them. Fed
audio blocks carry a marker ("wake" / "speech" / "quiet") that the fake detector and
VAD read, so each test scripts exactly what the microphone "hears".
"""

from __future__ import annotations

import builtins
import json
import time

import numpy as np
import pytest

from jarvis.config import HotkeyConfig, VoiceConfig, WakeConfig
from jarvis.voice.hotkeys import HotkeyState, parse_combo
from jarvis.voice.manager import ack_tone, strip_wake_word
from jarvis.voice.tts import Speaker
from jarvis.voice.wake import FRAME, RING_S, NoSpeech, Utterance, Wake, WakeEngine

from .conftest import (
    WAKE_MARKS,
    FakeHotkeys,
    FakePlayer,
    FakeProvider,
    FakeRecorder,
    FakeSTT,
    FakeTTS,
    FakeVAD,
    FakeWakeDetector,
    make_voice,
    recv_until,
    ws_connect,
)
from .test_voice import greet, is_type, new_session

# ---- the engine (pure state machine) --------------------------------------------------------


def frame(kind: str) -> np.ndarray:
    f = np.full(FRAME, 30, np.int16)
    f[:4] = int(WAKE_MARKS[kind] * 32767)
    return f


def run(engine: WakeEngine, *kinds: str, n: int = 1, start: float = 100.0) -> list:
    events, t = [], start
    for kind in kinds:
        for _ in range(n):
            events += engine.process(frame(kind), t)
            t += 0.08
    return events


def engine(**cfg) -> WakeEngine:
    return WakeEngine(WakeConfig(**cfg), FakeWakeDetector(), FakeVAD())


def test_wake_then_command_then_silence_gives_one_utterance() -> None:
    e = engine(end_silence_ms=700, preroll_s=0.4)
    events = run(e, "quiet", "quiet", "wake")
    assert [type(x) for x in events] == [Wake]
    assert e.capturing
    events = run(e, "quiet", n=2) + run(e, "speech", n=10) + run(e, "quiet", n=9)
    assert [type(x) for x in events] == [Utterance]
    utt = events[0]
    assert utt.reason == "silence"
    # pre-roll: all 3 frames heard so far (< 0.4 s), then 2 + 10 + 9 frames
    assert utt.audio.dtype == np.float32 and utt.audio.size == (3 + 21) * FRAME
    assert not e.capturing and len(e.ring) == 0  # nothing kept after the turn


def test_end_of_speech_waits_for_the_configured_silence() -> None:
    e = engine(end_silence_ms=700)
    run(e, "wake")
    assert run(e, "speech", n=5) + run(e, "quiet", n=8) == []  # 640 ms of silence
    assert [type(x) for x in run(e, "quiet")] == [Utterance]  # 720 ms


def test_nothing_said_after_the_wake_word_times_out() -> None:
    e = engine(wait_for_speech_s=1.0)
    run(e, "wake")
    events = run(e, "quiet", n=13)
    assert [type(x) for x in events] == [NoSpeech]
    assert not e.capturing


def test_a_long_command_is_cut_at_max_utterance() -> None:
    e = engine(max_utterance_s=2.0)
    run(e, "wake")
    events = run(e, "speech", n=30)
    assert [(type(x), getattr(x, "reason", None)) for x in events] == [(Utterance, "max_length")]


def test_cooldown_blocks_a_second_detection() -> None:
    e = engine(cooldown_s=2.0)
    assert len(run(e, "wake", start=0.0)) == 1
    e.cancel()
    assert run(e, "wake", start=1.0) == []  # within the cooldown
    assert len(run(e, "wake", start=2.5)) == 1


def test_higher_threshold_while_speaking() -> None:
    speaking = [False]
    det = FakeWakeDetector(score=0.7)
    e = WakeEngine(
        WakeConfig(threshold=0.5, threshold_while_speaking=0.8),
        det,
        FakeVAD(),
        speaking=lambda: speaking[0],
    )
    speaking[0] = True
    assert run(e, "wake") == []  # 0.7 < 0.8 while JARVIS speaks
    speaking[0] = False
    assert [type(x) for x in run(e, "wake")] == [Wake]  # 0.7 >= 0.5 otherwise


def test_detections_right_after_a_chunk_starts_or_on_its_own_name_are_ignored() -> None:
    recent, name = [True], [False]
    e = WakeEngine(
        WakeConfig(),
        FakeWakeDetector(score=0.95),
        FakeVAD(),
        speaking=lambda: True,
        chunk_started=lambda now, window: recent[0] and window == pytest.approx(0.3),
        says_name=lambda now: name[0],
    )
    assert run(e, "wake") == []
    recent[0], name[0] = False, True
    assert run(e, "wake") == []
    assert e.suppressed == 2
    name[0] = False
    assert [x.speaking for x in run(e, "wake")] == [True]  # a real barge-in


def test_paused_while_push_to_talk_records() -> None:
    paused = [True]
    e = WakeEngine(WakeConfig(), FakeWakeDetector(), FakeVAD(), paused=lambda: paused[0])
    assert run(e, "wake") == []
    paused[0] = False
    assert len(run(e, "wake")) == 1


def test_ring_buffer_holds_at_most_two_seconds() -> None:
    e = engine(preroll_s=2.0)
    run(e, "quiet", n=100)
    assert len(e.ring) * FRAME / 16000 <= RING_S
    assert WakeConfig(preroll_s=2.0).preroll_s == 2.0
    with pytest.raises(ValueError):
        WakeConfig(preroll_s=2.5)


def test_wake_audio_is_never_written_anywhere(monkeypatch) -> None:
    def no_files(*a, **k):
        raise AssertionError(f"audio path opened a file: {a}")

    monkeypatch.setattr(builtins, "open", no_files)
    monkeypatch.setattr(np, "save", no_files)
    monkeypatch.setattr(np, "savez", no_files)
    e = engine()
    events = run(e, "quiet", "wake") + run(e, "speech", n=5) + run(e, "quiet", n=10)
    assert [type(x) for x in events] == [Wake, Utterance]


def test_wake_is_off_by_default() -> None:
    assert WakeConfig().enabled is False
    assert VoiceConfig().wake.enabled is False


def test_strip_wake_word() -> None:
    assert strip_wake_word("Hey Jarvis, what's the capital of Australia?") == (
        "What's the capital of Australia?"
    )
    assert strip_wake_word("Jarvis. Stop.") == "Stop."
    assert strip_wake_word("hey jarvis") == ""
    assert strip_wake_word("What's Jarvis short for?") == "What's Jarvis short for?"


def test_ack_tone_is_short_and_quiet() -> None:
    t = ack_tone()
    assert t.size / 24000 < 0.2 and float(np.abs(t).max()) <= 0.06


# ---- speaker schedule (the self-trigger gates) ----------------------------------------------


async def test_speaker_knows_when_it_says_its_own_name() -> None:
    s = Speaker(FakeTTS(), FakePlayer())
    s._schedule(1.0, "Evening. Jarvis here.")
    now = time.monotonic()
    assert s.says_name(now) and s.says_name(now + 1.5)
    assert not s.says_name(now + 1.7)
    assert s.chunk_started(now + 0.1, 0.3) and not s.chunk_started(now + 0.5, 0.3)
    s._schedule(2.0, "No name in this one.")  # queued: starts when the first ends
    assert s.chunk_started(now + 1.1, 0.3)
    s._unschedule()
    assert not s.says_name(now) and not s.chunk_started(now + 1.1, 0.3)


# ---- hotkeys ----------------------------------------------------------------------------------


def test_parse_combo() -> None:
    c = parse_combo("Ctrl+Alt+J")
    assert c.mods == frozenset({"ctrl", "alt"}) and c.vk == 0x4A and c.text == "ctrl+alt+j"
    assert parse_combo("alt+ctrl+f9").text == "ctrl+alt+f9"
    for bad in ("j", "shift+j", "win+j", "ctrl+alt+delete", "alt+f4", "ctrl+alt+é", "ctrl+x+y"):
        with pytest.raises(ValueError):
            parse_combo(bad)
    with pytest.raises(ValueError):
        HotkeyConfig(stop="ctrl+alt+j")  # same as push-to-talk


def test_hotkey_state_hold_repeat_and_release() -> None:
    hk = HotkeyConfig()
    st = HotkeyState(
        {
            "push_to_talk": parse_combo(hk.push_to_talk),
            "stop": parse_combo(hk.stop),
            "toggle_listening": parse_combo(hk.toggle_listening),
        },
        hold={"push_to_talk"},
    )
    J, K, M = 0x4A, 0x4B, 0x4D
    assert st.key_down(J) == []  # no modifiers: just typing
    st.key_up(J)
    st.key_down("ctrl")
    st.key_down("alt")
    assert st.key_down(J) == ["push_to_talk"]
    assert st.key_down(J) == []  # auto-repeat while held
    assert st.key_up("alt") == ["push_to_talk_up"]  # releasing a modifier ends it
    assert st.key_up(J) == []
    st.key_down("alt")
    assert st.key_down(K) == ["stop"]
    st.key_up(K)
    assert st.key_down(M) == ["toggle_listening"]
    st.key_up(M)
    st.key_down("shift")
    assert st.key_down(M) == []  # ctrl+alt+shift+m is a different combination


# ---- through the Bridge ---------------------------------------------------------------------


def _wake_client(make_client, settings, **kw):
    rec = kw.pop("recorder", None) or FakeRecorder()
    v = make_voice(recorder=rec, hotkeys=kw.pop("hotkeys", False), **kw)
    settings.voice = settings.voice.model_copy(update={"enabled": True})
    c = make_client(kw.pop("provider", None), voice=v)
    return c, v, rec


def _listen_on(ws, sid) -> None:
    ws.send_json({"type": "session.focus", "session_id": sid})
    ws.send_json({"type": "voice.set_listening", "always_on": True})
    msg = recv_until(ws, is_type("voice.listening_mode"))[-1]
    assert msg["always_on"] is True


def _wait(cond, timeout: float = 3.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.01)


def test_listening_is_off_by_default_and_the_mic_stays_closed(make_client, settings) -> None:
    c, _v, rec = _wake_client(make_client, settings)
    sid = new_session(c)
    with ws_connect(c) as ws:
        assert greet(ws)["always_on"] is False
        ws.send_json({"type": "session.focus", "session_id": sid})
        time.sleep(0.1)
        assert rec.opens == 0 and not rec.active
    assert c.get("/health").json()["voice"]["wake"]["enabled"] is False


def test_hands_free_turn_wake_listen_transcribe_chat_speak(make_client, settings) -> None:
    stt = FakeSTT(text="Hey Jarvis, what's the capital of Australia?")
    tts = FakeTTS()
    p = FakeProvider(deltas=["Canberra."])
    c, v, rec = _wake_client(make_client, settings, stt=stt, tts=tts, provider=p)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "text"})  # hands-free is spoken anyway
        _listen_on(ws, sid)
        _wait(lambda: rec.sink is not None)
        assert rec.opens == 1
        rec.feed("quiet", "wake")
        wake = recv_until(ws, is_type("voice.wake"))[-1]
        assert wake["score"] == pytest.approx(0.9) and wake["session_id"] == sid
        assert recv_until(ws, lambda m: m.get("state") == "listening")
        rec.feed("speech", frames=8)
        rec.feed("quiet", frames=10)
        msgs = recv_until(ws, is_type("chat.done"))
        speak = recv_until(ws, lambda m: m["type"] == "voice.speaking" and m["active"] is False)
    transcript = next(m for m in msgs if m["type"] == "voice.transcript")
    assert transcript["text"] == "What's the capital of Australia?"  # wake word stripped
    assert p.calls[-1][-1]["content"] == "What's the capital of Australia?"
    assert tts.spoken == ["Canberra."]
    assert any(m["type"] == "voice.speaking" and m["active"] for m in msgs + speak)
    assert v.player.enqueued[0] == ack_tone().size  # the chime played first


def test_barge_in_stops_audio_and_cancels_the_reply(make_client, settings) -> None:
    player = FakePlayer(hold=True)  # audio "plays" until stopped
    p = FakeProvider(deltas=[f"Sentence {i}. " for i in range(40)], delay=0.05)
    stt = FakeSTT(text="Hey Jarvis, stop. What time zone is India in?")
    c, v, rec = _wake_client(make_client, settings, player=player, provider=p, stt=stt)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        _listen_on(ws, sid)
        _wait(lambda: rec.sink is not None)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "Tell me a long story"})
        recv_until(ws, lambda m: m["type"] == "voice.speaking" and m["active"])
        stops_before = player.stops
        _wait(lambda: not v.speaker.chunk_started(time.monotonic(), 0.3))
        rec.feed("wake")
        msgs = recv_until(ws, is_type("voice.wake"))
        p.deltas, p.delay = ["UTC plus five thirty."], 0.0
        rec.feed("speech", frames=8)
        rec.feed("quiet", frames=10)
        msgs += recv_until(
            ws, lambda m: m["type"] == "chat.done" and m["stop_reason"] != "cancelled"
        )
    assert player.stops > stops_before
    off = [m for m in msgs if m["type"] == "voice.speaking" and m["active"] is False]
    assert off, "speech was not stopped"
    assert any(m["type"] == "chat.done" and m["stop_reason"] == "cancelled" for m in msgs)
    assert msgs.index(off[0]) < next(i for i, m in enumerate(msgs) if m["type"] == "chat.done"), (
        "audio must stop before the reply is cancelled"
    )
    assert p.calls[-1][-1]["content"] == "Stop. What time zone is India in?"
    deltas = "".join(m["text"] for m in msgs if m["type"] == "chat.delta")
    assert deltas.endswith("UTC plus five thirty.")


def test_one_shared_mic_stream_for_wake_and_push_to_talk(make_client, settings) -> None:
    c, _v, rec = _wake_client(make_client, settings)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        _listen_on(ws, sid)
        _wait(lambda: rec.sink is not None)
        ws.send_json({"type": "voice.ptt_start", "session_id": sid})
        recv_until(ws, lambda m: m.get("state") == "listening")
        ws.send_json({"type": "voice.ptt_stop", "session_id": sid})
        recv_until(ws, is_type("voice.transcript"))
        assert rec.opens == 1  # never opened twice
        assert rec.active  # still listening for the wake word
        ws.send_json({"type": "voice.set_listening", "always_on": False})
        recv_until(ws, lambda m: m["type"] == "voice.listening_mode" and not m["always_on"])
        _wait(lambda: not rec.active)  # switched off: the mic is closed


def test_closing_the_face_closes_the_mic(make_client, settings) -> None:
    c, v, rec = _wake_client(make_client, settings)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        _listen_on(ws, sid)
        assert rec.listening.wait(60)  # an event, not a deadline: returns once it's open
        assert rec.active
    # The disconnect cleanup (shielded) has finished when the block exits.
    assert not rec.active
    assert v.always_on is True  # the switch stays on; it listens again when a Face returns


def test_missing_wake_model_refuses_to_listen(make_client, settings) -> None:
    c, _v, rec = _wake_client(make_client, settings, wake_present=False)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "session.focus", "session_id": sid})
        ws.send_json({"type": "voice.set_listening", "always_on": True})
        msgs = recv_until(ws, is_type("voice.listening_mode"))
    err = next(m for m in msgs if m["type"] == "voice.error")
    assert err["code"] == "voice_models_missing" and "fetch-voice-models" in err["message"]
    assert msgs[-1]["always_on"] is False and rec.opens == 0


def test_blocked_mic_turns_listening_back_off(make_client, settings) -> None:
    c, _v, _rec = _wake_client(make_client, settings, recorder=FakeRecorder(blocked=True))
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "session.focus", "session_id": sid})
        ws.send_json({"type": "voice.set_listening", "always_on": True})
        recv_until(ws, lambda m: m["type"] == "voice.listening_mode" and m["always_on"])
        msgs = recv_until(ws, lambda m: m["type"] == "voice.listening_mode")
        err = recv_until(ws, is_type("voice.error"))[-1]
    assert msgs[-1]["always_on"] is False
    assert err["code"] == "mic_unavailable"


def test_hotkeys_toggle_listening_and_push_to_talk(make_client, settings) -> None:
    FakeHotkeys.instances.clear()
    tts = FakeTTS()
    c, _v, _rec = _wake_client(make_client, settings, hotkeys=True, tts=tts)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "text"})
        ws.send_json({"type": "session.focus", "session_id": sid})
        hk = FakeHotkeys.instances[-1]
        assert hk.running and hk.hold == {"push_to_talk"}
        assert {n: b.text for n, b in hk.bindings.items()} == {
            "push_to_talk": "ctrl+alt+j",
            "stop": "ctrl+alt+k",
            "toggle_listening": "ctrl+alt+m",
        }
        hk.press("toggle_listening")
        assert recv_until(ws, is_type("voice.listening_mode"))[-1]["always_on"] is True
        hk.press("toggle_listening")
        assert recv_until(ws, is_type("voice.listening_mode"))[-1]["always_on"] is False
        hk.press("push_to_talk")
        recv_until(ws, lambda m: m.get("state") == "listening")
        hk.press("push_to_talk_up")
        recv_until(ws, is_type("chat.done"))
        recv_until(ws, lambda m: m["type"] == "voice.speaking" and m["active"] is False)
    assert tts.spoken  # a hotkey turn is spoken even in text mode
    assert c.get("/health").json()["voice"]["hotkeys"]["running"] is True
    c.__exit__(None, None, None)  # Bridge shutdown removes the keyboard hook
    assert hk.running is False


def test_stop_hotkey_silences_and_cancels(make_client, settings) -> None:
    FakeHotkeys.instances.clear()
    player = FakePlayer(hold=True)
    p = FakeProvider(deltas=[f"Part {i}. " for i in range(40)], delay=0.05)
    c, _v, _rec = _wake_client(make_client, settings, hotkeys=True, player=player, provider=p)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json({"type": "session.focus", "session_id": sid})
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "go on"})
        recv_until(ws, lambda m: m["type"] == "voice.speaking" and m["active"])
        FakeHotkeys.instances[-1].press("stop")
        msgs = recv_until(ws, is_type("chat.done"))
    assert msgs[-1]["stop_reason"] == "cancelled"
    assert any(m["type"] == "voice.speaking" and m["active"] is False for m in msgs)


def test_audit_has_scores_but_no_audio_or_text(make_client, settings) -> None:
    stt = FakeSTT(text="Hey Jarvis, my secret is swordfish")
    c, v, rec = _wake_client(make_client, settings, stt=stt)
    v.audit = c.app.state.audit
    v.speaker.audit = c.app.state.audit
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        _listen_on(ws, sid)
        _wait(lambda: rec.sink is not None)
        rec.feed("wake")
        rec.feed("speech", frames=8)
        rec.feed("quiet", frames=10)
        recv_until(ws, is_type("chat.done"))
        ws.send_json({"type": "voice.set_listening", "always_on": False})
        recv_until(ws, is_type("voice.listening_mode"))
    raw = "".join(f.read_text("utf-8") for f in (settings.audit.dir).glob("*.jsonl"))
    events = [json.loads(line) for line in raw.splitlines()]
    by = {e["event"]: e for e in events}
    assert by["voice.wake_detected"]["score"] == pytest.approx(0.9)
    assert set(by["voice.wake_detected"]) <= {
        "ts",
        "event",
        "session_id",
        "score",
        "barge_in",
        "stop_ms",
    }
    toggles = [e for e in events if e["event"] == "voice.listening_toggled"]
    assert [(t["always_on"], t["source"]) for t in toggles] == [(True, "ui"), (False, "ui")]
    assert "swordfish" not in raw  # audit.log_content is off


def test_health_voice_shape(make_client) -> None:
    c = make_client(voice=make_voice(models_present=False))
    assert c.get("/health").json()["voice"] == {
        "enabled": True,
        "stt": {"model": "small", "device": "cuda", "loaded": False},
        "tts": {"voice": "bm_george", "loaded": False},
        "models_present": False,
        "wake": {
            "enabled": False,
            "model": "hey_jarvis",
            "loaded": False,
            "listening": False,
            "models_present": True,
        },
        "hotkeys": {
            "enabled": True,
            "running": False,
            "push_to_talk": "ctrl+alt+j",
            "stop": "ctrl+alt+k",
            "toggle_listening": "ctrl+alt+m",
            "error": None,
        },
    }


def test_new_client_messages_are_validated(make_client, settings) -> None:
    c, _v, _rec = _wake_client(make_client, settings)
    with ws_connect(c) as ws:
        greet(ws)
        for bad in (
            {"type": "voice.set_listening"},
            {"type": "voice.set_listening", "always_on": "yes please"},
            {"type": "session.focus"},
        ):
            ws.send_json(bad)
            assert ws.receive_json()["code"] == "bad_message"
        ws.send_json({"type": "session.focus", "session_id": "nope"})
        assert ws.receive_json()["code"] == "not_found"


def test_real_recorder_shares_one_stream(monkeypatch) -> None:
    import sounddevice as sd

    from jarvis.voice.audio_io import SoundDeviceRecorder

    streams = []

    class Stream:
        def __init__(self, samplerate, callback, **kw) -> None:
            self.callback, self.closed = callback, False
            streams.append(self)

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

        def push(self, value: float) -> None:
            self.callback(np.full((1280, 1), value, np.float32), 1280, None, None)

    monkeypatch.setattr(sd, "InputStream", Stream)
    monkeypatch.setattr(sd, "query_devices", lambda *a, **k: {"default_samplerate": 48000})
    got: list[np.ndarray] = []
    r = SoundDeviceRecorder()
    r.listen(lambda block, rate: got.append(block))
    r.start()  # push-to-talk while listening: same stream
    streams[0].push(0.1)
    audio = r.stop()
    assert len(streams) == 1 and r.opens == 1
    assert audio.size == 1280 and len(got) == 1
    assert r.active  # still listening after push-to-talk ends
    streams[0].push(0.2)  # not recording any more: only the wake listener gets it
    assert len(got) == 2 and r.stop().size == 0
    r.unlisten()
    assert not r.active and streams[0].closed
    r.start()  # push-to-talk alone opens (and stop closes) its own stream again
    assert len(streams) == 2
    r.stop()
    assert streams[1].closed
