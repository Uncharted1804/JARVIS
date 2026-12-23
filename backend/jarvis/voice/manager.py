"""The voice side of the Bridge: push-to-talk, "Hey JARVIS", hotkeys, speaking.

    ptt_start -> listening  (mic open, voice.level ~12 Hz, auto-stop at max_record_s)
    ptt_stop  -> transcribing -> voice.transcript -> existing chat flow (spoken in voice mode)

    always-listening on (Phase 2b): wake word -> stop speaking + cancel the reply (barge-in)
        -> chime -> listening until ~0.7 s of silence -> the same transcribe/chat path

There is one microphone and one speaker, so this object is shared by all connections.
Hands-free and hotkey turns go to the session of the Face that most recently focused
one. The microphone is open only while push-to-talk records, or while always-listening
is on and a Face is connected; audio is never written to disk.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import numpy as np

from jarvis.config import VoiceConfig
from jarvis.voice import models
from jarvis.voice.audio_io import (
    DIGITAL_SILENCE_PEAK,
    STT_RATE,
    MicUnavailable,
    Player,
    Recorder,
)
from jarvis.voice.stt import MIN_SPEECH_S, SpeechToText, STTError
from jarvis.voice.tts import Speaker, TextToSpeech
from jarvis.voice.wake import (
    Event,
    NoSpeech,
    SpeechDetector,
    Utterance,
    Wake,
    WakeEngine,
    WakeRunner,
    WakeWordDetector,
)

log = logging.getLogger(__name__)

LEVEL_HZ = 12
# Said while a web search or page read runs (search_filler), in turn; never the same one
# twice in a row.
FILLERS = ("Let me check.", "One sec.", "Looking that up.", "Give me a moment.")
GPU_WARM_EVERY_S = 1.0  # keep-warm interval while listening (see FasterWhisperSTT.keep_warm)
NO_SPEECH = "Didn't catch that. Hold the mic button (or Space) while you speak."
MIC_BLOCKED = (
    "Couldn't open the microphone. Check Windows Settings > Privacy & security > "
    'Microphone: turn on "Microphone access" and "Let desktop apps access your '
    'microphone". Also check that a microphone is connected.'
)
MIC_SILENT = (
    "Your microphone is sending pure silence. It is probably muted: check the mic mute "
    "key and Windows Settings > System > Sound > Input, or pick another input device "
    "with voice.input_device in config/jarvis.local.toml."
)


# "Hey Jarvis, what's ..." -> "what's ...": the pre-roll usually holds the wake word.
WAKE_PREFIX = re.compile(
    r"^\W*(?:(?:hey|hi|hay|okay|ok|a)\W+)?(?:jarvis|javis|jervis|jarvi)\b\W*", re.IGNORECASE
)


def strip_wake_word(text: str) -> str:
    rest = WAKE_PREFIX.sub("", text, count=1).strip()
    return rest[:1].upper() + rest[1:] if rest else ""


def ack_tone(rate: int = 24_000) -> np.ndarray:
    """A soft two-note chime (~150 ms, about -26 dBFS): "I'm listening"."""
    out = []
    for freq, dur in ((660.0, 0.06), (880.0, 0.09)):
        t = np.arange(int(rate * dur)) / rate
        env = np.minimum(1.0, np.minimum(t, dur - t) / 0.01)  # 10 ms fades: no clicks
        out.append(0.05 * env * np.sin(2 * np.pi * freq * t))
    return np.concatenate(out).astype(np.float32)


def models_missing_message(stt_model: str) -> str:
    return (
        f"Voice models aren't downloaded (Whisper {stt_model} + Kokoro). "
        f"Run: {models.FETCH_COMMAND}"
    )


Send = Callable[[dict[str, Any]], Awaitable[None]]
# Starts a chat turn from a transcript; returns an error code or None. The last argument
# is True for hands-free/hotkey turns (spoken even when the Face is in text mode).
StartChat = Callable[[Any, Any, str, float, bool], Awaitable[str | None]]
# Cancels a session's running reply (if any) and waits for it to wind down.
CancelChat = Callable[[str], Awaitable[None]]
# Builds the global hotkey listener: (bindings, hold-bindings, on_action) -> object with
# start(), stop(), running, error.
HotkeysFactory = Callable[[dict[str, Any], set[str], Callable[[str], None]], Any]


@dataclass
class _Client:
    send: Send
    session: Any | None = None  # the session this Face shows (session.focus)


@dataclass
class _WakeTurn:
    owner: Any
    session: Any
    send: Send
    at: float  # monotonic time of the detection
    tasks: list[asyncio.Task[None]]


@dataclass
class _Listening:
    owner: Any  # connection
    session: Any
    send: Send
    started: float
    timeout: asyncio.Task[None]
    levels: asyncio.Task[None]
    warm: asyncio.Task[None] | None = None
    hands_free: bool = False  # started by the global hotkey: always spoken


class VoiceManager:
    def __init__(
        self,
        cfg: VoiceConfig,
        stt: SpeechToText,
        tts: TextToSpeech,
        recorder: Recorder,
        player: Player,
        audit=None,
        models_present: Callable[[], bool] | None = None,
        audio_init: Callable[[], object] | None = None,
        wake_detector: WakeWordDetector | None = None,
        vad: SpeechDetector | None = None,
        wake_present: Callable[[], bool] | None = None,
        hotkeys_factory: HotkeysFactory | None = None,
    ) -> None:
        self._audio_init = audio_init
        self.cfg = cfg
        self.stt = stt
        self.tts = tts
        self.recorder = recorder
        self.player = player
        self.audit = audit
        self.speaker = Speaker(tts, player, audit)
        self._models_present = models_present or (
            lambda: not models.missing(cfg.models_dir, cfg.stt.model)
        )
        self._listening: _Listening | None = None
        self._transcribing = False
        self._speak_levels: asyncio.Task[None] | None = None
        self.start_chat: StartChat | None = None
        self._stt_done_at: float | None = None  # when the last transcript was ready
        self._starting: object | None = None  # owner whose ptt_start is opening the mic
        # ---- Phase 2b: always-listening, wake word, hotkeys ----
        self.cancel_chat: CancelChat | None = None
        self.always_on = cfg.wake.enabled  # the runtime switch (Face, hotkey, config)
        self._clients: dict[Any, _Client] = {}
        self._primary: Any | None = None  # the Face hands-free turns go to
        self.wake_detector = wake_detector
        self._wake_present = wake_present or (lambda: not models.wake_missing(cfg.models_dir))
        self.engine: WakeEngine | None = None
        if wake_detector is not None and vad is not None:
            self.engine = WakeEngine(
                cfg.wake,
                wake_detector,
                vad,
                speaking=lambda: self.speaker.active,
                chunk_started=self.speaker.chunk_started,
                says_name=self.speaker.says_name,
                paused=lambda: (
                    self._listening is not None or self._transcribing or self._starting is not None
                ),
            )
        self.runner: WakeRunner | None = None  # running while the mic listens for the wake word
        self._sync_lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: _WakeTurn | None = None  # a hands-free command being captured
        self._wake_at: float | None = None  # detection time of the turn being answered
        self._bg: set[asyncio.Task[None]] = set()
        self._hotkeys_factory = hotkeys_factory
        self.hotkeys: Any | None = None
        self._ack = ack_tone()
        self._fillers: dict[str, tuple[np.ndarray, int]] = {}  # text -> cached audio
        self._filler_next = 0

    # ---- status ------------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self.cfg.enabled

    def models_present(self) -> bool:
        return self._models_present()

    def health(self) -> dict[str, Any]:
        return {
            "enabled": self.cfg.enabled,
            "stt": {
                "model": self.cfg.stt.model,
                "device": self.stt.device,
                "loaded": self.stt.loaded,
            },
            "tts": {"voice": self.tts.voice, "loaded": self.tts.loaded},
            "models_present": self.models_present(),
            "wake": {
                "enabled": self.always_on,
                "model": self.cfg.wake.model,
                "loaded": bool(self.wake_detector and self.wake_detector.loaded),
                "listening": self.runner is not None,
                "models_present": self._wake_present(),
            },
            "hotkeys": {
                "enabled": self.cfg.hotkeys.enabled,
                "running": bool(self.hotkeys and self.hotkeys.running),
                "push_to_talk": self.cfg.hotkeys.push_to_talk,
                "stop": self.cfg.hotkeys.stop,
                "toggle_listening": self.cfg.hotkeys.toggle_listening,
                "error": getattr(self.hotkeys, "error", None),
            },
        }

    @property
    def listening(self) -> bool:
        return self._listening is not None

    async def warmup(self) -> None:
        """Load STT and TTS in the background so the first press is quick."""
        if not self.enabled:
            return
        if self._audio_init is not None:
            try:
                n = await asyncio.to_thread(self._audio_init)
                log.info("audio ready (%s devices)", n)
            except Exception as e:
                log.warning("audio init failed: %s", e)
        if not self.models_present():
            return
        for name, comp in (("STT", self.stt), ("TTS", self.tts)):
            try:
                await comp.load()
            except Exception as e:
                log.warning("%s warm-up failed: %s", name, e)
        await self.prepare_fillers()

    async def prepare_fillers(self) -> None:
        """Synthesise the search fillers once, so they play with no TTS delay."""
        if not self.cfg.search_filler or self._fillers:
            return
        for text in FILLERS:
            try:
                self._fillers[text] = await self.tts.synthesize(text)
            except Exception as e:
                log.warning("filler synthesis failed: %s", e)
                return

    @property
    def filler_ready(self) -> bool:
        return self.cfg.search_filler and len(self._fillers) == len(FILLERS)

    def next_filler(self) -> str:
        """The next filler in turn (so never the same one twice in a row)."""
        text = FILLERS[self._filler_next % len(FILLERS)]
        self._filler_next += 1
        return text

    async def speak_filler(self, text: str) -> None:
        samples, sr = self._fillers[text]
        await self.speaker.play_cached(samples, sr, text)
        if self.audit:
            self.audit.write("voice.filler", session_id=self.speaker.session_id, chars=len(text))

    async def _error(self, send: Send, session_id: str | None, code: str, msg: str) -> None:
        await send({"type": "voice.error", "session_id": session_id, "code": code, "message": msg})

    def _ready(self) -> tuple[str, str] | None:
        if not self.enabled:
            return ("voice_disabled", "Voice is turned off (voice.enabled = false).")
        if not self.models_present():
            return ("voice_models_missing", models_missing_message(self.cfg.stt.model))
        return None

    # ---- push-to-talk ----------------------------------------------------------------------

    async def ptt_start(
        self, owner: Any, session: Any, send: Send, hands_free: bool = False
    ) -> None:
        if self._listening is not None or self._transcribing or self._starting is not None:
            return  # double start (key repeat, two buttons): ignore
        if problem := self._ready():
            await self._error(send, session.id, *problem)
            return
        self._end_wake_turn()  # push-to-talk wins over a hands-free command being captured
        await self.stop_speaking(reason="barge_in")  # talking over JARVIS silences it
        self._starting = owner  # disconnect() clears it while the mic is being opened
        opening = asyncio.ensure_future(asyncio.to_thread(self.recorder.start))
        try:
            await asyncio.shield(opening)
        except asyncio.CancelledError:
            # Cancelled (connection torn down, shutdown) while the mic was opening: the
            # thread still finishes opening it, so close it as soon as it has.
            self._starting = None
            opening.add_done_callback(self._close_if_opened)
            raise
        except MicUnavailable as e:
            self._starting = None
            log.warning("microphone unavailable: %s", e)
            await self._error(send, session.id, "mic_unavailable", MIC_BLOCKED)
            await send({"type": "state", "state": "idle", "session_id": session.id})
            return
        gone, self._starting = self._starting is not owner, None
        if gone:  # the connection closed while the mic was opening: close it again now
            await asyncio.to_thread(self.recorder.stop)
            return
        self._listening = _Listening(
            owner,
            session,
            send,
            time.monotonic(),
            asyncio.create_task(self._auto_stop(owner, session)),
            asyncio.create_task(
                self._level_loop(
                    send, lambda: self.recorder.level, lambda: self._listening is not None
                )
            ),
            hands_free=hands_free,
        )
        if self.cfg.stt.keep_gpu_warm and callable(getattr(self.stt, "keep_warm", None)):
            self._listening.warm = asyncio.create_task(self._keep_gpu_warm())
        if self.audit:
            self.audit.write("voice.listen", session_id=session.id)
        await send({"type": "state", "state": "listening", "session_id": session.id})

    def _close_if_opened(self, opening: asyncio.Future[None]) -> None:
        if not opening.cancelled() and opening.exception() is None:
            asyncio.get_running_loop().run_in_executor(None, self.recorder.stop)

    async def _keep_gpu_warm(self) -> None:
        try:
            while True:
                await asyncio.to_thread(self.stt.keep_warm)  # type: ignore[attr-defined]
                await asyncio.sleep(GPU_WARM_EVERY_S)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never let this break listening
            log.debug("keep-warm stopped: %s", e)

    async def _auto_stop(self, owner: Any, session: Any) -> None:
        await asyncio.sleep(self.cfg.max_record_s)
        await self.ptt_stop(owner, session.id, reason="max_length")

    async def ptt_stop(self, owner: Any, session_id: str, reason: str = "release") -> None:
        lis = self._listening
        if lis is None or lis.owner is not owner or lis.session.id != session_id:
            return  # stop without start: ignore
        released = time.monotonic()
        self._listening = None
        if reason != "max_length":
            lis.timeout.cancel()
        lis.levels.cancel()
        if lis.warm is not None:
            lis.warm.cancel()
        self._transcribing = True
        self._wake_at = None
        try:
            audio = await asyncio.to_thread(self.recorder.stop)
            await self._after_recording(
                lis.owner, lis.session, lis.send, audio, released, reason, lis.hands_free
            )
        finally:
            self._transcribing = False

    async def _after_recording(
        self,
        owner: Any,
        session: Any,
        send: Send,
        audio: np.ndarray,
        released: float,
        reason: str,
        hands_free: bool = False,
    ) -> None:
        sid = session.id
        audio_s = audio.size / STT_RATE
        await send({"type": "state", "state": "transcribing", "session_id": sid})
        peak = float(np.abs(audio).max()) if audio.size else 0.0
        if audio_s >= 0.5 and peak < DIGITAL_SILENCE_PEAK:
            if self.audit:
                self.audit.write(
                    "voice.transcribed",
                    session_id=sid,
                    chars=0,
                    stt_ms=0,
                    audio_s=round(audio_s, 2),
                    result="mic_silent",
                )
            await self._error(send, sid, "mic_unavailable", MIC_SILENT)
            await send({"type": "state", "state": "idle", "session_id": sid})
            return
        text, stt_ms = "", 0
        if audio_s >= MIN_SPEECH_S:
            try:
                t = await self.stt.transcribe(audio)
            except STTError as e:
                log.warning("STT failed: %s", e)
                await self._error(
                    send,
                    sid,
                    "stt_failed",
                    "Speech recognition failed. Try again, or type instead.",
                )
                await send({"type": "state", "state": "idle", "session_id": sid})
                return
            text, stt_ms = t.text, t.stt_ms
        if reason.startswith("wake"):
            text = strip_wake_word(text)
        if not re.search(r"\w", text):
            text = ""
        if self.audit:
            self.audit.write(
                "voice.transcribed",
                session_id=sid,
                chars=len(text),
                stt_ms=stt_ms,
                audio_s=round(audio_s, 2),
                device=self.stt.device,
                stop=reason,
                content=text or None,
            )
        await send(
            {
                "type": "voice.transcript",
                "session_id": sid,
                "text": text,
                "stt_ms": stt_ms,
                "audio_s": round(audio_s, 2),
            }
        )
        if not text:
            await send({"type": "state", "state": "idle", "session_id": sid})
            return
        if self.start_chat is not None:
            self._stt_done_at = time.monotonic()
            code = await self.start_chat(owner, session, text, released, hands_free)
            if code is not None:
                await send({"type": "state", "state": "idle", "session_id": sid})

    # ---- speaking --------------------------------------------------------------------------

    def can_speak(self) -> bool:
        return self._ready() is None

    async def speak_begin(
        self, owner: Any, send: Send, session_id: str, mark: float | None
    ) -> bool:
        if problem := self._ready():
            if problem[0] == "voice_models_missing":
                await self._error(send, session_id, *problem)
            return False
        await self.speaker.begin(self._speaking_send(send), session_id, mark, owner)
        if mark is not None and self._stt_done_at is not None:
            self.speaker.note("stt_done", self._stt_done_at)
        if mark is not None and self._wake_at is not None:
            self.speaker.note("wake", self._wake_at)
        self._wake_at = None
        return True

    def _speaking_send(self, send: Send) -> Send:
        async def wrapped(msg: dict[str, Any]) -> None:
            await send(msg)
            if msg.get("type") == "voice.speaking" and msg.get("active"):
                self._start_speak_levels(send)

        return wrapped

    def _start_speak_levels(self, send: Send) -> None:
        if self._speak_levels and not self._speak_levels.done():
            self._speak_levels.cancel()
        self._speak_levels = asyncio.create_task(
            self._level_loop(send, lambda: self.player.level, lambda: self.speaker.active)
        )

    async def stop_speaking(self, reason: str = "user") -> bool:
        if self._speak_levels:
            self._speak_levels.cancel()
        return await self.speaker.stop(reason=reason)

    async def _level_loop(
        self, send: Send, level: Callable[[], float], alive: Callable[[], bool]
    ) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            while alive():
                await send({"type": "voice.level", "rms": round(min(1.0, level()), 4)})
                await asyncio.sleep(1 / LEVEL_HZ)

    # ---- clients ------------------------------------------------------------------------------

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def attach(self, owner: Any, send: Send) -> None:
        """A Face connected: tell it the listening mode. It gets hands-free turns once it
        focuses a session."""
        self._loop = asyncio.get_running_loop()
        self._clients[owner] = _Client(send)
        await send({"type": "voice.listening_mode", "always_on": self.always_on})

    async def focus(self, owner: Any, session: Any) -> None:
        client = self._clients.get(owner)
        if client is None:
            return
        client.session = session
        self._primary = owner
        await self._sync_listening()

    def _primary_client(self) -> tuple[Any, _Client] | None:
        client = self._clients.get(self._primary) if self._primary is not None else None
        if client is None or client.session is None:
            return None
        return self._primary, client

    async def _broadcast(self, msg: dict[str, Any]) -> None:
        for client in list(self._clients.values()):
            with contextlib.suppress(Exception):
                await client.send(msg)

    # ---- always-listening ---------------------------------------------------------------------

    def _wake_problem(self) -> tuple[str, str] | None:
        if problem := self._ready():
            return problem
        if self.engine is None or not self._wake_present():
            return ("voice_models_missing", wake_missing_message())
        return None

    async def set_always_on(self, on: bool, source: str) -> None:
        """The always-listening master switch (Face toggle, hotkey). Not persisted."""
        if on and (problem := self._wake_problem()):
            await self._broadcast_error(*problem)
            on = False
        if on != self.always_on and self.audit:
            self.audit.write("voice.listening_toggled", always_on=on, source=source)
        self.always_on = on
        await self._broadcast({"type": "voice.listening_mode", "always_on": on})
        await self._sync_listening()

    async def _broadcast_error(self, code: str, message: str) -> None:
        await self._broadcast(
            {"type": "voice.error", "session_id": None, "code": code, "message": message}
        )

    def _want_listening(self) -> bool:
        return (
            self.always_on
            and self.engine is not None
            and self._primary_client() is not None
            and self._wake_problem() is None
        )

    async def _sync_listening(self) -> None:
        """Open the mic for the wake word, or close it, to match the switch. The mic
        listens only while always-listening is on and a Face is connected."""
        async with self._sync_lock:
            want = self._want_listening()
            if want and self.runner is None:
                try:
                    self.runner = await asyncio.to_thread(self._start_runner)
                except Exception as e:
                    log.warning("always-listening failed to start: %s", e)
                    self.always_on = False
                    if self.audit:
                        self.audit.write("voice.listening_toggled", always_on=False, source="error")
                    await self._broadcast({"type": "voice.listening_mode", "always_on": False})
                    mic = isinstance(e, MicUnavailable)
                    await self._broadcast_error(
                        "mic_unavailable" if mic else "wake_failed",
                        MIC_BLOCKED if mic else f"Wake word failed to start: {e}",
                    )
                    return
                log.info("always-listening on (wake word %s)", self.cfg.wake.model)
            elif not want and self.runner is not None:
                runner, self.runner = self.runner, None
                self._end_wake_turn()
                await asyncio.to_thread(self._stop_runner, runner)
                log.info("always-listening off: microphone released")

    def _start_runner(self) -> WakeRunner:
        assert self.engine is not None
        self.engine.detector.load()
        self.engine.vad.load()
        runner = WakeRunner(self.engine, self._emit)
        runner.start()
        try:
            self.recorder.listen(runner.push)  # shares the push-to-talk stream
        except Exception:
            runner.stop()
            raise
        return runner

    def _stop_runner(self, runner: WakeRunner) -> None:
        try:
            self.recorder.unlisten()
        finally:
            runner.stop()  # also clears the ring buffer

    def _emit(self, ev: Event) -> None:
        """Called on the wake thread."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._spawn, self._on_event(ev))

    async def _on_event(self, ev: Event) -> None:
        if isinstance(ev, Wake):
            await self._on_wake(ev)
        elif isinstance(ev, Utterance):
            await self._on_utterance(ev)
        elif isinstance(ev, NoSpeech):
            await self._on_no_speech()

    async def _on_wake(self, ev: Wake) -> None:
        primary = self._primary_client()
        if (
            primary is None
            or self.runner is None
            or self._listening is not None
            or self._transcribing
        ):
            if self.engine is not None:
                self.engine.cancel()
            return
        owner, client = primary
        session, send = client.session, client.send
        detected = time.monotonic()
        # Barge-in: silence first (same path as Stop), then cancel the reply.
        was_speaking = await self.stop_speaking(reason="wake")
        stopped_ms = int((time.monotonic() - detected) * 1000)
        await self._cancel_replies(session.id)
        turn = _WakeTurn(owner, session, send, detected, [])
        self._wake = turn
        if self.cfg.wake.acknowledge == "tone":
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.player.enqueue, self._ack, 24_000)
        if self.audit:
            self.audit.write(
                "voice.wake_detected",
                session_id=session.id,
                score=round(ev.score, 3),
                barge_in=was_speaking,
                stop_ms=stopped_ms if was_speaking else None,
            )
        log.info(
            "wake word (score %.2f)%s",
            ev.score,
            f", speech stopped in {stopped_ms} ms" if was_speaking else "",
        )
        await send({"type": "voice.wake", "score": round(ev.score, 3), "session_id": session.id})
        await send({"type": "state", "state": "listening", "session_id": session.id})
        engine = self.engine
        turn.tasks.append(
            asyncio.create_task(
                self._level_loop(
                    send,
                    lambda: self.recorder.level,
                    lambda: self._wake is turn and engine is not None and engine.capturing,
                )
            )
        )
        if self.cfg.stt.keep_gpu_warm and callable(getattr(self.stt, "keep_warm", None)):
            turn.tasks.append(asyncio.create_task(self._keep_gpu_warm()))

    async def _cancel_replies(self, focused_sid: str) -> None:
        if self.cancel_chat is None:
            return
        for sid in {focused_sid, self.speaker.session_id} - {None}:
            await self.cancel_chat(sid)  # type: ignore[arg-type]

    def _end_wake_turn(self) -> _WakeTurn | None:
        turn, self._wake = self._wake, None
        if turn is not None:
            for t in turn.tasks:
                t.cancel()
            if self.engine is not None and self.engine.capturing:
                self.engine.cancel()
        return turn

    async def _on_utterance(self, ev: Utterance) -> None:
        turn = self._end_wake_turn()
        if turn is None or turn.owner not in self._clients:
            return
        ended = time.monotonic()
        self._transcribing = True
        self._wake_at = turn.at
        try:
            await self._after_recording(
                turn.owner,
                turn.session,
                turn.send,
                ev.audio,
                ended,
                f"wake_{ev.reason}",
                hands_free=True,
            )
        finally:
            self._transcribing = False

    async def _on_no_speech(self) -> None:
        turn = self._end_wake_turn()
        if turn is None:
            return
        if not self.speaker.active:
            await asyncio.to_thread(self.player.stop)  # close the stream the chime opened
        await turn.send({"type": "state", "state": "idle", "session_id": turn.session.id})

    # ---- global hotkeys -----------------------------------------------------------------------

    def start_hotkeys(self) -> None:
        """Install the system-wide hotkeys (called once at startup)."""
        if not (self.enabled and self.cfg.hotkeys.enabled) or self._hotkeys_factory is None:
            return
        from jarvis.voice.hotkeys import parse_combo

        self._loop = asyncio.get_running_loop()
        hk = self.cfg.hotkeys
        bindings = {
            "push_to_talk": parse_combo(hk.push_to_talk),
            "stop": parse_combo(hk.stop),
            "toggle_listening": parse_combo(hk.toggle_listening),
        }
        self.hotkeys = self._hotkeys_factory(bindings, {"push_to_talk"}, self._hotkey_thread)
        self.hotkeys.start()
        if self.hotkeys.running:
            log.info("global hotkeys: %s", ", ".join(c.text for c in bindings.values()))

    def _hotkey_thread(self, action: str) -> None:
        """Called on the keyboard hook thread: hand over and return at once."""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._spawn, self.hotkey(action))

    async def hotkey(self, action: str) -> None:
        if action == "toggle_listening":
            await self.set_always_on(not self.always_on, source="hotkey")
            return
        if action == "stop":
            ended = self._end_wake_turn()
            await self.stop_speaking(reason="hotkey")
            primary = self._primary_client()
            await self._cancel_replies(primary[1].session.id if primary else None)  # type: ignore[arg-type]
            if ended is not None:
                await ended.send({"type": "state", "state": "idle", "session_id": ended.session.id})
            return
        if action == "push_to_talk_up":
            lis = self._listening
            if lis is not None:
                await self.ptt_stop(lis.owner, lis.session.id)
            return
        if action == "push_to_talk":
            primary = self._primary_client()
            if primary is None:
                log.info("push-to-talk hotkey: no Face connected")
                return
            owner, client = primary
            await self._cancel_replies(client.session.id)  # talking over a reply interrupts it
            await self.ptt_start(owner, client.session, client.send, hands_free=True)

    # ---- lifecycle ---------------------------------------------------------------------------

    async def disconnect(self, owner: Any) -> None:
        """A connection went away: close the mic if it was listening for it."""
        self._clients.pop(owner, None)
        if self._primary is owner:
            self._primary = next(
                (o for o, c in reversed(self._clients.items()) if c.session is not None), None
            )
        if self._wake is not None and self._wake.owner is owner:
            self._end_wake_turn()
        await self._sync_listening()  # no Face left: the mic stops listening
        if self._starting is owner:
            self._starting = None  # ptt_start closes the mic as soon as it has opened
        lis = self._listening
        if lis is not None and lis.owner is owner:
            self._listening = None
            lis.timeout.cancel()
            lis.levels.cancel()
            if lis.warm is not None:
                lis.warm.cancel()
            await asyncio.to_thread(self.recorder.stop)  # discard: nobody to answer
        if self.speaker.owner is owner:
            await self.stop_speaking(reason="disconnect")

    async def close(self) -> None:
        if self.hotkeys is not None:
            hotkeys, self.hotkeys = self.hotkeys, None
            await asyncio.to_thread(hotkeys.stop)
        self._end_wake_turn()
        if self.runner is not None:
            runner, self.runner = self.runner, None
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self._stop_runner, runner)
        for t in list(self._bg):
            t.cancel()
        lis, self._listening = self._listening, None
        if lis is not None:
            lis.timeout.cancel()
            lis.levels.cancel()
            if lis.warm is not None:
                lis.warm.cancel()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.recorder.stop)
        if self._speak_levels:
            self._speak_levels.cancel()
        await self.speaker.close()


def wake_missing_message() -> str:
    return f"Wake word model isn't downloaded. Run: {models.FETCH_COMMAND}"


def build_voice(cfg: VoiceConfig, audit=None) -> VoiceManager:
    """The real components. Nothing is loaded and no device is opened here."""
    from jarvis.voice.audio_io import SoundDevicePlayer, SoundDeviceRecorder, init_portaudio
    from jarvis.voice.hotkeys import GlobalHotkeys
    from jarvis.voice.stt import FasterWhisperSTT
    from jarvis.voice.tts import KokoroTTS
    from jarvis.voice.wake import OpenWakeWordDetector, SileroVAD

    kdir = models.kokoro_dir(cfg.models_dir)
    return VoiceManager(
        cfg,
        stt=FasterWhisperSTT(
            models.whisper_dir(cfg.models_dir, cfg.stt.model),
            cfg.stt.model,
            cfg.stt.device,
            cfg.stt.compute_type,
            cfg.stt.language,
            cfg.stt.beam_size,
        ),
        tts=KokoroTTS(
            kdir / models.KOKORO_MODEL,
            kdir / models.KOKORO_VOICES,
            cfg.tts.voice,
            cfg.tts.speed,
            cfg.tts.cpu_threads,
        ),
        recorder=SoundDeviceRecorder(cfg.input_device, cfg.max_record_s),
        player=SoundDevicePlayer(cfg.output_device),
        audit=audit,
        audio_init=init_portaudio,
        wake_detector=OpenWakeWordDetector(models.wake_dir(cfg.models_dir), cfg.wake.model),
        vad=SileroVAD(models.wake_dir(cfg.models_dir)),
        hotkeys_factory=GlobalHotkeys,
    )
