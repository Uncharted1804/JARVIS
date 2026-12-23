"""Text to speech: kokoro-onnx on the CPU, fed sentence by sentence as the reply streams.

Pipeline (one utterance per reply):

    chat.delta text --> SentenceChunker --> text queue --> synth worker (Kokoro, thread)
                                                           --> audio queue --> play worker
                                                               (one output stream, gapless)

Speech starts after the first sentence arrives, not after the whole reply. `stop()`
bumps a generation counter (queued work is dropped), clears both queues and aborts the
output stream, so audio stops within one audio block.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from jarvis.voice.audio_io import Player

log = logging.getLogger(__name__)

CODE_NOTICE = "I've put the code on screen."

# ---- text preparation ------------------------------------------------------------------

_PREFIX = re.compile(r"^\s*(?:#{1,6}\s+|>\s*|[-*+]\s+|\d{1,3}[.)]\s+)*")
_FENCE = re.compile(r"^\s*(```|~~~)")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}")
_ABBREV = {"e.g", "i.e", "mr", "mrs", "ms", "dr", "vs", "etc", "st", "no", "approx", "fig"}
_BOUNDARY = re.compile(r"[.!?…]+[\"'”’)\]]*(?=\s)")  # noqa: RUF001  (closing quotes)
# A "Sources:" / "References:" line starts the source list: nothing after it is spoken
# (the Face shows sources on screen).
_SOURCES_HEAD = re.compile(
    r"^\s*(?:[#>*_\-]+\s*)*(?:\*\*)?(?:sources?|references?|citations?|links?|read more)"
    r"(?:\*\*)?\s*:",
    re.IGNORECASE,
)
_URL = re.compile(r"\(?<?(?:https?://|www\.)[^\s<>()]*(?:\([^\s()]*\))?[^\s<>()]*>?\)?")


def to_speakable(text: str) -> str:
    """Strip Markdown that sounds wrong when read aloud. Returns "" if nothing is left."""
    s = text
    s = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", s)  # images -> alt text
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)  # links -> text
    s = _URL.sub("", s)  # bare URLs are never read aloud (sources are on screen)
    s = re.sub(r"\(\s*\)|\[\s*\]", "", s)  # brackets left empty
    s = re.sub(r"\s+([,.;:!?])", r"\1", s)
    s = re.sub(r"<[^>]+>", "", s)  # html tags
    s = re.sub(r"`([^`]*)`", r"\1", s)  # inline code -> its text
    s = re.sub(r"(\*\*|__)(.+?)\1", r"\2", s)  # bold
    s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?!\w)", r"\1", s)  # *italic*
    s = re.sub(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)", r"\1", s)  # _italic_
    s = s.replace("`", "").replace("**", "").replace("~~", "")
    if "|" in s:  # table row
        s = ", ".join(c.strip() for c in s.strip().strip("|").split("|") if c.strip())
    s = re.sub(r"\s+", " ", s).strip()
    return s if re.search(r"[A-Za-z0-9]", s) else ""


def _split_sentences(text: str) -> tuple[list[str], int]:
    """Complete sentences in `text` and the offset where the unfinished rest starts."""
    out, start = [], 0
    for m in _BOUNDARY.finditer(text):
        end = m.end()
        before = text[start : m.start()].rsplit(None, 1)
        word = before[-1].lower() if before else ""
        if word in _ABBREV or (m.group().startswith(".") and len(word) == 1):
            continue  # "e.g." / "Mr." / initials are not sentence ends
        piece = text[start:end].strip()
        if piece:
            out.append(piece)
        start = end
    return out, start


# The first chunk of a reply may end at a clause boundary instead of a sentence end:
# Kokoro synthesises a whole chunk before any of it plays, so a short first clause starts
# the audio sooner. Later chunks stay whole sentences (better prosody).
_CLAUSE = re.compile(r"[,;:\u2014](?=\s)")
# A run-on first sentence may also break before a clause-level conjunction ("and"/"or"
# often join nouns: "graphics and math"), once there is enough to say.
_CONJUNCTION = re.compile(r"\s(?=(?:but|so|because|which|while|though)\s)")
FIRST_CLAUSE_MIN_WORDS = 3
FIRST_BREAK_MIN_CHARS = 40  # a conjunction break needs at least this much before it


def _first_clause(text: str) -> int:
    """Offset just after the first clause of `text` worth speaking on its own, or 0."""
    cuts = [
        m.end()
        for m in _CLAUSE.finditer(text)
        if len(text[: m.end()].split()) >= FIRST_CLAUSE_MIN_WORDS
    ]
    cuts += [m.start() for m in _CONJUNCTION.finditer(text) if m.start() >= FIRST_BREAK_MIN_CHARS]
    for cut in sorted(cuts):
        if _split_sentences(text[:cut])[0]:
            return 0  # a sentence ends first: the normal split handles it
        return cut
    return 0


class SentenceChunker:
    """Turn streamed Markdown into speakable sentences, as early as possible.

    Code blocks are never spoken: the first fence in a reply yields CODE_NOTICE once.
    """

    def __init__(self) -> None:
        self._line = ""  # current, unfinished line
        self._done = 0  # offset into the current line's body already emitted
        self._in_code = False
        self._code_noted = False
        self._started = False  # anything emitted yet in this reply
        self._in_sources = False  # past a "Sources:" line: stay silent

    def _split(self, text: str) -> tuple[list[str], int]:
        cut = 0 if self._started else _first_clause(text)
        sentences, more = _split_sentences(text[cut:])
        return ([text[:cut].strip()] if cut else []) + sentences, cut + more

    def _body(self, line: str) -> str:
        return _PREFIX.sub("", line, count=1)

    def _emit(self, pieces: list[str]) -> list[str]:
        # A sentence that starts the source list ("... Sources: Polygon, IGN.") ends
        # what is spoken, even mid-line.
        for i, p in enumerate(pieces):
            if _SOURCES_HEAD.match(p):
                self._in_sources = True
                pieces = pieces[:i]
                break
        out = [t for t in (to_speakable(p) for p in pieces) if t]
        self._started = self._started or bool(out)
        return out

    def _finish_line(self, line: str) -> list[str]:
        done, self._done = self._done, 0
        if self._in_sources:
            return []
        if not self._in_code and _SOURCES_HEAD.match(line):
            self._in_sources = True
            return []
        if _FENCE.match(line):
            self._in_code = not self._in_code
            if self._in_code and not self._code_noted:
                self._code_noted = True
                self._started = True
                return [CODE_NOTICE]
            return []
        if self._in_code or _TABLE_SEP.match(line):
            return []
        rest = self._body(line)[done:]
        sentences, cut = self._split(rest)
        return self._emit([*sentences, rest[cut:]])

    def _partial(self) -> list[str]:
        line = self._line
        if self._in_code or self._in_sources:
            return []
        if _SOURCES_HEAD.match(line):
            self._in_sources = True
            return []
        if self._done == 0 and re.fullmatch(r"\s*(?:[#>*_\-]+\s*)*\**[A-Za-z ]{0,12}", line):
            return []  # could still become "Sources:"; wait for more
        head = line.lstrip()
        if head.startswith(("`", "~")) and (len(head) < 3 or _FENCE.match(line)):
            return []  # may be a code fence; wait for the line to complete
        if not re.match(r"\s*\S+\s", line):
            return []  # list/heading prefix not decided yet
        body = self._body(line)
        sentences, cut = self._split(body[self._done :])
        self._done += cut
        return self._emit(sentences)

    def feed(self, text: str) -> list[str]:
        out: list[str] = []
        self._line += text
        while (nl := self._line.find("\n")) != -1:
            line, self._line = self._line[:nl], self._line[nl + 1 :]
            out += self._finish_line(line)
        out += self._partial()
        return out

    def flush(self) -> list[str]:
        line, self._line = self._line, ""
        return self._finish_line(line) if line else []


# ---- synthesis ---------------------------------------------------------------------------


class TTSError(RuntimeError):
    pass


class TextToSpeech(Protocol):
    voice: str
    sample_rate: int

    @property
    def loaded(self) -> bool: ...
    async def load(self) -> None: ...
    async def synthesize(self, text: str) -> tuple[np.ndarray, int]: ...


def voice_lang(voice: str) -> str:
    return "en-gb" if voice.startswith("b") else "en-us"


class KokoroTTS:
    sample_rate = 24_000  # kokoro_onnx.config.SAMPLE_RATE

    def __init__(
        self,
        model_path: Path,
        voices_path: Path,
        voice: str = "bm_george",
        speed: float = 1.0,
        cpu_threads: int = 0,
    ) -> None:
        # ONNX Runtime defaults to every core, which starved the audio thread and made
        # opening the output stream take ~735 ms; 8 threads here keep RTF ~0.39.
        self.cpu_threads = cpu_threads or max(1, (os.cpu_count() or 2) // 2)
        self.model_path = model_path
        self.voices_path = voices_path
        self.voice = voice
        self.speed = speed
        self._kokoro = None
        self._lock = threading.Lock()  # espeak-ng and the ONNX session: one call at a time

    @property
    def loaded(self) -> bool:
        return self._kokoro is not None

    def _load_sync(self) -> None:
        with self._lock:
            if self._kokoro is not None:
                return
            if not (self.model_path.is_file() and self.voices_path.is_file()):
                raise TTSError("TTS model files missing")
            import onnxruntime as ort
            from kokoro_onnx import Kokoro

            t = time.perf_counter()
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = self.cpu_threads
            # Idle ORT threads otherwise busy-spin after each sentence, starving audio
            # and burning battery; measured: no change in synthesis speed.
            opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
            session = ort.InferenceSession(
                str(self.model_path), opts, providers=["CPUExecutionProvider"]
            )
            k = Kokoro.from_session(session, str(self.voices_path))
            if self.voice not in k.get_voices():
                english = [v for v in k.get_voices() if v[:2] in ("af", "am", "bf", "bm")]
                raise TTSError(
                    f"unknown voice {self.voice!r}; English voices: " + ", ".join(english)
                )
            k.create("Ready.", voice=self.voice, speed=self.speed, lang=voice_lang(self.voice))
            self._kokoro = k
            log.info(
                "TTS kokoro (%s, %d threads) loaded in %.1f s",
                self.voice,
                self.cpu_threads,
                time.perf_counter() - t,
            )

    async def load(self) -> None:
        await asyncio.to_thread(self._load_sync)

    def _synth_sync(self, text: str) -> tuple[np.ndarray, int]:
        self._load_sync()
        with self._lock:
            samples, sr = self._kokoro.create(  # type: ignore[union-attr]
                text, voice=self.voice, speed=self.speed, lang=voice_lang(self.voice)
            )
        return np.asarray(samples, dtype=np.float32), int(sr)

    async def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        try:
            return await asyncio.to_thread(self._synth_sync, text)
        except TTSError:
            raise
        except Exception as e:
            raise TTSError(str(e)) from e


# ---- speaking pipeline ---------------------------------------------------------------------

Emit = Callable[[dict[str, Any]], Awaitable[None]]
_END = object()

# The wake word gate: JARVIS saying its own name through the speakers must not wake it.
_OWN_NAME = re.compile(r"\bjarvis\b", re.IGNORECASE)
OWN_NAME_TAIL_S = 0.6  # the detector fires up to ~0.5 s after the word


class Speaker:
    """Speaks one reply at a time; `stop()` silences it immediately."""

    def __init__(self, tts: TextToSpeech, player: Player, audit=None) -> None:
        self.tts = tts
        self.player = player
        self.audit = audit
        self.gen = 0
        self.active = False  # voice.speaking true has been sent for this utterance
        self._emit: Emit | None = None
        self._session_id: str | None = None
        self._chunker = SentenceChunker()
        self._text_q: asyncio.Queue[tuple[int, Any]] = asyncio.Queue()
        self._audio_q: asyncio.Queue[tuple[int, Any]] = asyncio.Queue(maxsize=3)
        self._tasks: list[asyncio.Task[None]] = []
        self._chars = 0
        self._audio_s = 0.0
        self._mark: float | None = None
        self.first_audio_ms: int | None = None
        self.owner: object | None = None  # the connection whose reply is being spoken
        # Monotonic times of the steps to first audio, for the latency breakdown.
        self.timeline: dict[str, float] = {}
        # Playback schedule (estimated: queued chunks play back to back), read by the
        # wake-word thread to avoid waking on JARVIS's own voice.
        self._play_end = 0.0
        self._chunk_starts: deque[float] = deque(maxlen=8)
        self._name_until = 0.0

    @property
    def speaking(self) -> bool:
        return self.active

    @property
    def session_id(self) -> str | None:
        return self._session_id

    def _ensure_workers(self) -> None:
        if not self._tasks or any(t.done() for t in self._tasks):
            for t in self._tasks:
                t.cancel()
            self._tasks = [
                asyncio.create_task(self._synth_worker()),
                asyncio.create_task(self._play_worker()),
            ]

    async def begin(
        self,
        emit: Emit,
        session_id: str | None,
        mark: float | None = None,
        owner: object | None = None,
    ) -> None:
        """Start a new utterance. `mark` (monotonic) is when the user released PTT."""
        if self.active or not self._text_q.empty() or not self._audio_q.empty():
            await self.stop(reason="replaced")
        self.gen += 1
        self._emit, self._session_id, self.owner = emit, session_id, owner
        self._chunker = SentenceChunker()
        self._chars, self._audio_s, self._mark, self.first_audio_ms = 0, 0.0, mark, None
        self.timeline = {"release": mark} if mark is not None else {}
        self._ensure_workers()
        # Open the output now, before synthesis loads the CPU (~70 ms instead of ~735 ms).
        try:
            await asyncio.to_thread(self.player.prepare, self.tts.sample_rate)
        except Exception as e:  # reported again when the first chunk is played
            log.warning("could not pre-open audio output: %s", e)

    def note(self, step: str, at: float | None = None) -> None:
        """Record when a step towards the first audio happened (first time only)."""
        self.timeline.setdefault(step, time.monotonic() if at is None else at)

    def breakdown(self) -> dict[str, int]:
        """Milliseconds per step from release to first audio (only steps that happened).
        Hands-free turns add "wake->audio": from the wake word to the first audio."""
        t, out, prev = self.timeline, {}, None
        for step in ("release", "stt_done", "first_token", "first_chunk", "first_synth", "audio"):
            if step in t:
                if prev is not None:
                    out[f"{prev}->{step}"] = int((t[step] - t[prev]) * 1000)
                prev = step
        if "wake" in t and "audio" in t:
            out["wake->audio"] = int((t["audio"] - t["wake"]) * 1000)
        return out

    def chunk_started(self, now: float, window: float) -> bool:
        """Did a spoken chunk start playing within the last `window` seconds?"""
        return any(0 <= now - s < window for s in tuple(self._chunk_starts))

    def says_name(self, now: float) -> bool:
        """Is JARVIS (about to be) saying "Jarvis" through the speakers?"""
        return now < self._name_until

    def _schedule(self, seconds: float, text: str) -> None:
        now = time.monotonic()
        start = max(now, self._play_end)
        self._play_end = start + seconds
        self._chunk_starts.append(start)
        if _OWN_NAME.search(text):
            self._name_until = max(self._name_until, self._play_end + OWN_NAME_TAIL_S)

    def _unschedule(self) -> None:
        self._play_end = self._name_until = 0.0
        self._chunk_starts.clear()

    def feed(self, text: str) -> None:
        self.note("first_token")
        for sentence in self._chunker.feed(text):
            self.note("first_chunk")
            self._text_q.put_nowait((self.gen, sentence))

    async def play_cached(self, samples: np.ndarray, sr: int, text: str) -> None:
        """Queue audio synthesised earlier (a filler): it plays with no TTS delay, and
        stop() cuts it like any speech."""
        self.note("first_chunk")
        self.note("first_synth")
        self._chars += len(text)
        await self._audio_q.put((self.gen, (samples, sr, text)))

    def end(self) -> None:
        for sentence in self._chunker.flush():
            self.note("first_chunk")
            self._text_q.put_nowait((self.gen, sentence))
        self._text_q.put_nowait((self.gen, _END))

    def _drain(self) -> None:
        for q in (self._text_q, self._audio_q):
            while not q.empty():
                q.get_nowait()

    async def stop(self, reason: str = "user") -> bool:
        """Silence now and drop queued speech. Returns True if anything was stopped."""
        self.gen += 1
        self._drain()
        was_active = self.active
        self.active = False
        await asyncio.to_thread(self.player.stop)
        self._unschedule()
        if was_active:
            if self.audit:
                self.audit.write(
                    "voice.stopped",
                    session_id=self._session_id,
                    reason=reason,
                    chars=self._chars,
                    audio_s=round(self._audio_s, 2),
                )
            await self._send(
                {"type": "voice.speaking", "active": False, "session_id": self._session_id}
            )
        return was_active

    async def _send(self, msg: dict[str, Any]) -> None:
        if self._emit is not None:
            with contextlib.suppress(Exception):
                await self._emit(msg)

    async def _synth_worker(self) -> None:
        while True:
            gen, item = await self._text_q.get()
            if gen != self.gen:
                continue
            if item is _END:
                await self._audio_q.put((gen, _END))
                continue
            try:
                samples, sr = await self.tts.synthesize(item)
            except Exception as e:
                log.warning("TTS failed: %s", e)
                if gen == self.gen:
                    await self._send(
                        {
                            "type": "voice.error",
                            "code": "tts_failed",
                            "session_id": self._session_id,
                            "message": "Speech synthesis failed; the reply is still on screen.",
                        }
                    )
                    await self.stop(reason="tts_failed")
                continue
            if gen == self.gen:
                self.note("first_synth")
                self._chars += len(item)
                await self._audio_q.put((gen, (samples, sr, item)))

    async def _play_worker(self) -> None:
        while True:
            gen, item = await self._audio_q.get()
            if gen != self.gen:
                continue
            if item is _END:
                await asyncio.to_thread(self.player.wait_drained, 120)
                if gen != self.gen:
                    continue
                # Close the stream even if nothing was spoken (it was opened at begin()).
                await asyncio.to_thread(self.player.stop)
                if self.active:
                    self.active = False
                    if self.audit:
                        self.audit.write(
                            "voice.spoken",
                            session_id=self._session_id,
                            chars=self._chars,
                            audio_s=round(self._audio_s, 2),
                            first_audio_ms=self.first_audio_ms,
                            timing_ms=self.breakdown() if self._mark is not None else None,
                        )
                    await self._send(
                        {"type": "voice.speaking", "active": False, "session_id": self._session_id}
                    )
                continue
            samples, sr, text = item
            try:
                await asyncio.to_thread(self.player.enqueue, samples, sr)
            except Exception as e:
                log.warning("audio output failed: %s", e)
                await self._send(
                    {
                        "type": "voice.error",
                        "code": "tts_failed",
                        "session_id": self._session_id,
                        "message": f"Couldn't play audio: {e}",
                    }
                )
                await self.stop(reason="output_failed")
                continue
            self._audio_s += samples.size / sr
            self._schedule(samples.size / sr, text)
            if not self.active and gen == self.gen:
                self.active = True
                msg: dict[str, Any] = {
                    "type": "voice.speaking",
                    "active": True,
                    "session_id": self._session_id,
                }
                if self._mark is not None:
                    self.note("audio")
                    self.first_audio_ms = int((self.timeline["audio"] - self._mark) * 1000)
                    msg["release_to_audio_ms"] = self.first_audio_ms
                    log.info(
                        "release -> first audio: %d ms %s", self.first_audio_ms, self.breakdown()
                    )
                    if "wake" in self.timeline:
                        msg["wake_to_audio_ms"] = self.breakdown()["wake->audio"]
                await self._send(msg)

    async def close(self) -> None:
        await self.stop(reason="shutdown")
        for t in self._tasks:
            t.cancel()
        self._tasks = []
