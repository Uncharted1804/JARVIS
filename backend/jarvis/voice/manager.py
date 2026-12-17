"""Push-to-talk state machine and the voice side of the Bridge.

    ptt_start -> listening  (mic open, voice.level ~12 Hz, auto-stop at max_record_s)
    ptt_stop  -> transcribing -> voice.transcript -> existing chat flow (spoken in voice mode)

There is one microphone and one speaker, so this object is shared by all connections.
The microphone is open only while listening; audio is never written to disk.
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

log = logging.getLogger(__name__)

LEVEL_HZ = 12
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


def models_missing_message(stt_model: str) -> str:
    return (
        f"Voice models aren't downloaded (Whisper {stt_model} + Kokoro). "
        f"Run: {models.FETCH_COMMAND}"
    )


Send = Callable[[dict[str, Any]], Awaitable[None]]
# Starts a chat turn from a transcript; returns an error code or None.
StartChat = Callable[[Any, Any, str, float], Awaitable[str | None]]


@dataclass
class _Listening:
    owner: Any  # connection
    session: Any
    send: Send
    started: float
    timeout: asyncio.Task[None]
    levels: asyncio.Task[None]
    warm: asyncio.Task[None] | None = None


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

    async def _error(self, send: Send, session_id: str | None, code: str, msg: str) -> None:
        await send({"type": "voice.error", "session_id": session_id, "code": code, "message": msg})

    def _ready(self) -> tuple[str, str] | None:
        if not self.enabled:
            return ("voice_disabled", "Voice is turned off (voice.enabled = false).")
        if not self.models_present():
            return ("voice_models_missing", models_missing_message(self.cfg.stt.model))
        return None

    # ---- push-to-talk ----------------------------------------------------------------------

    async def ptt_start(self, owner: Any, session: Any, send: Send) -> None:
        if self._listening is not None or self._transcribing or self._starting is not None:
            return  # double start (key repeat, two buttons): ignore
        if problem := self._ready():
            await self._error(send, session.id, *problem)
            return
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
        try:
            audio = await asyncio.to_thread(self.recorder.stop)
            await self._after_recording(lis, audio, released, reason)
        finally:
            self._transcribing = False

    async def _after_recording(
        self, lis: _Listening, audio: np.ndarray, released: float, reason: str
    ) -> None:
        sid, send = lis.session.id, lis.send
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
            code = await self.start_chat(lis.owner, lis.session, text, released)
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

    # ---- lifecycle ---------------------------------------------------------------------------

    async def disconnect(self, owner: Any) -> None:
        """A connection went away: close the mic if it was listening for it."""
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


def build_voice(cfg: VoiceConfig, audit=None) -> VoiceManager:
    """The real components. Nothing is loaded and no device is opened here."""
    from jarvis.voice.audio_io import SoundDevicePlayer, SoundDeviceRecorder, init_portaudio
    from jarvis.voice.stt import FasterWhisperSTT
    from jarvis.voice.tts import KokoroTTS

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
    )
