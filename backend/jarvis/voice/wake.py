"""Wake word ("Hey JARVIS") and end-of-speech detection (Phase 2b, ADR-0007).

    mic (shared stream) -> 80 ms int16 frames -> WakeEngine.process()
        detecting:  wake-word score per frame -> Wake event
        capturing:  voice activity per frame  -> Utterance (or NoSpeech) event

`WakeEngine` is a plain state machine (no threads, no devices), so it is tested with
fakes. `WakeRunner` feeds it from the microphone on its own thread. Audio lives only in
memory: a ring buffer of the last <= 2 s (to keep words spoken right after "Hey JARVIS"
while the detector catches up) and the current utterance (<= max_utterance_s). Nothing
is written to disk or logged.

The wake word only starts listening. It identifies nobody and authorises nothing.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

from jarvis.config import WakeConfig
from jarvis.voice.audio_io import STT_RATE, resample

log = logging.getLogger(__name__)

FRAME = 1280  # samples: 80 ms at 16 kHz, the frame size openWakeWord is built around
FRAME_S = FRAME / STT_RATE
RING_S = 2.0  # most audio ever kept from before a detection
ACK_IGNORE_S = 0.24  # VAD ignores the first frames after a wake: the acknowledgement tone


class WakeWordDetector(Protocol):
    @property
    def loaded(self) -> bool: ...
    def load(self) -> None: ...
    def score(self, frame: np.ndarray) -> float: ...  # 1280 int16 samples -> 0..1
    def reset(self) -> None: ...


class SpeechDetector(Protocol):
    """Voice activity: probability that a frame contains speech."""

    def load(self) -> None: ...
    def prob(self, frame: np.ndarray) -> float: ...  # 1280 int16 samples -> 0..1
    def reset(self) -> None: ...


# ---- openWakeWord -------------------------------------------------------------------------

FEATURE_FILES = ("melspectrogram.onnx", "embedding_model.onnx")
VAD_FILE = "silero_vad.onnx"


def wake_model_file(models_dir: Path, model: str) -> Path | None:
    """models/openwakeword/<model>_v*.onnx (as openWakeWord's downloader names it)."""
    found = sorted(models_dir.glob(f"{model}_v*.onnx"))
    return found[-1] if found else None


class OpenWakeWordDetector:
    """openWakeWord with ONNX Runtime on the CPU (one thread, ~2-4 ms per 80 ms frame)."""

    def __init__(self, models_dir: Path, model: str) -> None:
        self.models_dir = models_dir
        self.model = model
        self._oww = None
        self._key = ""
        self._lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._oww is not None

    def load(self) -> None:
        with self._lock:
            if self._oww is not None:
                return
            from openwakeword.model import Model

            path = wake_model_file(self.models_dir, self.model)
            if path is None:
                raise FileNotFoundError(f"no {self.model} model in {self.models_dir}")
            t = time.perf_counter()
            # File paths only: openWakeWord never downloads anything here.
            self._oww = Model(
                wakeword_models=[str(path)],
                inference_framework="onnx",
                melspec_model_path=str(self.models_dir / FEATURE_FILES[0]),
                embedding_model_path=str(self.models_dir / FEATURE_FILES[1]),
            )
            self._key = next(iter(self._oww.models))
            log.info("wake word %s loaded in %.2f s", self._key, time.perf_counter() - t)

    def score(self, frame: np.ndarray) -> float:
        return float(self._oww.predict(frame)[self._key])  # type: ignore[union-attr]

    def reset(self) -> None:
        if self._oww is not None:
            self._oww.reset()


class SileroVAD:
    """Silero VAD as packaged with openWakeWord (ONNX, CPU, one thread)."""

    def __init__(self, models_dir: Path) -> None:
        self.path = models_dir / VAD_FILE
        self._vad = None

    def load(self) -> None:
        if self._vad is None:
            from openwakeword.vad import VAD

            self._vad = VAD(model_path=str(self.path))

    def prob(self, frame: np.ndarray) -> float:
        return float(self._vad.predict(frame, frame_size=640))  # type: ignore[union-attr]

    def reset(self) -> None:
        if self._vad is not None:
            self._vad.reset_states()


# ---- the state machine ----------------------------------------------------------------------


@dataclass
class Wake:
    score: float
    speaking: bool  # JARVIS was talking: this is a barge-in


@dataclass
class Utterance:
    audio: np.ndarray  # float32, 16 kHz, mono: the pre-roll plus what followed
    reason: str  # "silence" | "max_length"


@dataclass
class NoSpeech:
    pass


Event = Wake | Utterance | NoSpeech


class WakeEngine:
    """Feed it 80 ms frames; it returns events. Thread-safe (one lock)."""

    def __init__(
        self,
        cfg: WakeConfig,
        detector: WakeWordDetector,
        vad: SpeechDetector,
        speaking: Callable[[], bool] = lambda: False,
        chunk_started: Callable[[float, float], bool] = lambda now, window: False,
        says_name: Callable[[float], bool] = lambda now: False,
        paused: Callable[[], bool] = lambda: False,
    ) -> None:
        self.cfg = cfg
        self.detector = detector
        self.vad = vad
        self._speaking = speaking
        self._chunk_started = chunk_started
        self._says_name = says_name
        self._paused = paused
        self._lock = threading.Lock()
        self.ring: deque[np.ndarray] = deque(maxlen=int(RING_S / FRAME_S))
        self._preroll = min(round(cfg.preroll_s / FRAME_S), self.ring.maxlen or 0)
        self.capturing = False
        self._utt: list[np.ndarray] = []
        self._captured = 0  # frames since the detection (capture time is counted in frames)
        self._heard = False
        self._silent_s = 0.0
        self._cooldown_until = 0.0
        self.suppressed = 0  # detections dropped by the while-speaking gates (diagnostics)

    def process(self, frame: np.ndarray, now: float) -> list[Event]:
        with self._lock:
            if self.capturing:
                return self._capture(frame, now)
            return self._detect(frame, now)

    def cancel(self) -> None:
        """Drop any utterance being captured and return to wake detection."""
        with self._lock:
            self._end_capture()

    def clear(self) -> None:
        """Forget all buffered audio (listening switched off)."""
        with self._lock:
            self._end_capture()
            self.ring.clear()
            self.detector.reset()

    def _detect(self, frame: np.ndarray, now: float) -> list[Event]:
        self.ring.append(frame)
        score = self.detector.score(frame)  # always: the detector keeps a feature window
        if self._paused() or now < self._cooldown_until:
            return []
        speaking = self._speaking()
        threshold = self.cfg.threshold_while_speaking if speaking else self.cfg.threshold
        if score < threshold:
            return []
        if speaking and (
            self._chunk_started(now, self.cfg.ignore_after_chunk_ms / 1000) or self._says_name(now)
        ):
            self.suppressed += 1
            return []
        self.detector.reset()  # don't detect the same phrase twice
        self._cooldown_until = now + self.cfg.cooldown_s
        self.capturing = True
        self._utt = list(self.ring)[-self._preroll :] if self._preroll else []
        self._captured, self._heard, self._silent_s = 0, False, 0.0
        self.vad.reset()
        return [Wake(score=score, speaking=speaking)]

    def _capture(self, frame: np.ndarray, now: float) -> list[Event]:
        self._utt.append(frame)
        self._captured += 1
        elapsed = self._captured * FRAME_S
        speech = elapsed >= ACK_IGNORE_S and self.vad.prob(frame) >= self.cfg.vad_threshold
        if speech:
            self._heard, self._silent_s = True, 0.0
        else:
            self._silent_s += FRAME_S
        if self._heard and self._silent_s * 1000 >= self.cfg.end_silence_ms:
            return [self._finish("silence")]
        if elapsed >= self.cfg.max_utterance_s:
            return [self._finish("max_length")] if self._heard else self._no_speech()
        if not self._heard and elapsed >= self.cfg.wait_for_speech_s:
            return self._no_speech()
        return []

    def _finish(self, reason: str) -> Utterance:
        audio = np.concatenate(self._utt).astype(np.float32) / 32768.0
        self._end_capture()
        return Utterance(audio=audio, reason=reason)

    def _no_speech(self) -> list[Event]:
        self._end_capture()
        return [NoSpeech()]

    def _end_capture(self) -> None:
        self.capturing = False
        self._utt = []
        self.ring.clear()  # the pre-roll belonged to that wake; don't reuse it
        self.detector.reset()


# ---- the microphone thread --------------------------------------------------------------------


class WakeRunner:
    """Pulls blocks from the shared mic stream, cuts 80 ms frames, runs the engine on its
    own thread and hands events to `emit` (which must be thread-safe)."""

    def __init__(self, engine: WakeEngine, emit: Callable[[Event], None]) -> None:
        self.engine = engine
        self.emit = emit
        self._blocks: deque[tuple[np.ndarray, int]] = deque(maxlen=64)  # ~2-5 s of blocks
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.frames = 0

    def push(self, block: np.ndarray, rate: int) -> None:
        """Called from the audio callback: only queues, never blocks."""
        self._blocks.append((block, rate))
        self._ready.set()

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="jarvis-wake", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._ready.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self._blocks.clear()
        self.engine.clear()

    def _run(self) -> None:
        pending = np.zeros(0, np.float32)
        while not self._stop.is_set():
            self._ready.wait(0.5)
            self._ready.clear()
            while self._blocks and not self._stop.is_set():
                block, rate = self._blocks.popleft()
                pending = np.concatenate([pending, resample(block, rate, STT_RATE)])
                while pending.size >= FRAME:
                    frame = (np.clip(pending[:FRAME], -1, 1) * 32767).astype(np.int16)
                    pending = pending[FRAME:]
                    self.frames += 1
                    try:
                        events = self.engine.process(frame, time.monotonic())
                    except Exception:
                        log.exception("wake detection failed on a frame")
                        continue
                    for ev in events:
                        self.emit(ev)
