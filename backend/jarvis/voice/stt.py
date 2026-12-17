"""Speech to text: faster-whisper (CTranslate2), local.

GPU notes (measured in the Phase 2a spike, ADR-0006):
- The Windows `ctranslate2` wheel bundles cuDNN 9 but not cuBLAS. cuBLAS comes from
  the `voice-gpu` extra (`nvidia-cublas-cu12` wheel, registered below with
  `os.add_dll_directory`) or from a CUDA 12 toolkit on PATH.
- Without cuBLAS the model still *loads*; the first transcription then fails with
  "Library cublas64_12.dll is not found". So loading includes a warm-up transcription,
  and `device = "auto"` falls back to the CPU (int8) when it fails.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

from jarvis.voice.audio_io import STT_RATE

log = logging.getLogger(__name__)

# Shorter than this is a tap, not speech.
MIN_SPEECH_S = 0.3


class STTError(RuntimeError):
    pass


@dataclass(frozen=True)
class Transcript:
    text: str
    stt_ms: int
    audio_s: float


class SpeechToText(Protocol):
    model: str

    @property
    def device(self) -> str: ...
    @property
    def loaded(self) -> bool: ...
    async def load(self) -> None: ...
    async def transcribe(self, audio: np.ndarray) -> Transcript: ...


_cuda_dirs_done = False


def register_cuda_wheel_dirs() -> list[str]:
    """Make the DLLs from the optional `voice-gpu` wheels findable. Idempotent."""
    global _cuda_dirs_done
    added: list[str] = []
    if _cuda_dirs_done or os.name != "nt":
        return added
    _cuda_dirs_done = True
    try:
        import nvidia  # namespace package of the nvidia-*-cu12 wheels
    except ImportError:
        return added
    for base in list(nvidia.__path__):
        for sub in ("cublas", "cudnn", "cuda_nvrtc"):
            d = Path(base) / sub / "bin"
            if d.is_dir():
                os.add_dll_directory(str(d))
                # CTranslate2 loads cuBLAS by name at first use; PATH covers that lookup.
                os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
                added.append(str(d))
    if added:
        log.info("registered CUDA wheel DLL dirs: %s", ", ".join(added))
    return added


class FasterWhisperSTT:
    def __init__(
        self,
        model_dir: Path,
        model: str = "small",
        device: str = "auto",
        compute_type: str = "auto",
        language: str = "en",
        beam_size: int = 5,
    ) -> None:
        self.model = model
        self.model_dir = model_dir
        self.requested_device = device
        self.compute_type = compute_type
        self.language = None if language == "auto" else language
        self.beam_size = beam_size
        self._model = None
        self._device = device
        self._lock = threading.Lock()  # one model, one transcription at a time
        self._warm_input = None  # encoder input of silence for keep_warm()

    @property
    def device(self) -> str:
        return self._device

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _compute_type(self, device: str) -> str:
        if self.compute_type != "auto":
            return self.compute_type
        return "float16" if device == "cuda" else "int8"

    def _load_on(self, device: str):
        from faster_whisper import WhisperModel

        t = time.perf_counter()
        m = WhisperModel(
            str(self.model_dir), device=device, compute_type=self._compute_type(device)
        )
        # Warm-up: surfaces missing CUDA libraries now, not on the user's first press.
        segments, _ = m.transcribe(np.zeros(STT_RATE, dtype=np.float32), language="en", beam_size=1)
        list(segments)
        log.info(
            "STT %s loaded on %s (%s) in %.1f s",
            self.model,
            device,
            self._compute_type(device),
            time.perf_counter() - t,
        )
        return m

    def _load_sync(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            if not (self.model_dir / "model.bin").is_file():
                raise STTError(f"STT model files missing in {self.model_dir}")
            if self.requested_device in ("auto", "cuda"):
                register_cuda_wheel_dirs()
                try:
                    self._model, self._device = self._load_on("cuda"), "cuda"
                    return
                except Exception as e:
                    if self.requested_device == "cuda":
                        raise STTError(f"STT on the GPU failed: {e}") from e
                    log.warning("STT on the GPU failed (%s); falling back to the CPU", e)
            self._model, self._device = self._load_on("cpu"), "cpu"

    async def load(self) -> None:
        await asyncio.to_thread(self._load_sync)

    def _transcribe_sync(self, audio: np.ndarray) -> Transcript:
        self._load_sync()
        audio_s = audio.size / STT_RATE
        t = time.perf_counter()
        with self._lock:
            segments, _ = self._model.transcribe(  # type: ignore[union-attr]
                audio,
                language=self.language,
                beam_size=self.beam_size,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 500},
                condition_on_previous_text=False,
                # Push-to-talk utterances need no timestamps: ~25% faster, same text.
                without_timestamps=True,
            )
            text = " ".join(s.text.strip() for s in segments).strip()
        return Transcript(text, int((time.perf_counter() - t) * 1000), round(audio_s, 2))

    def keep_warm(self) -> None:
        """One encoder pass on silence, so the GPU stays clocked up while the user speaks.

        A laptop GPU clocks down within seconds of idling, and the first transcription
        after that took ~390 ms instead of ~170 ms here. No-op on the CPU, before the
        model is loaded, or while a transcription holds the model.
        """
        if self._model is None or self._device != "cuda":
            return
        if not self._lock.acquire(blocking=False):
            return  # transcribing: the GPU is busy anyway
        try:
            if self._warm_input is None:
                import ctranslate2

                feats = self._model.feature_extractor(np.zeros(STT_RATE, np.float32))
                feats = np.pad(feats, ((0, 0), (0, max(0, 3000 - feats.shape[1]))))[:, :3000]
                self._warm_input = ctranslate2.StorageView.from_array(
                    np.ascontiguousarray(feats[None], dtype=np.float32)
                )
            self._model.model.encode(self._warm_input, to_cpu=False)
        finally:
            self._lock.release()

    async def transcribe(self, audio: np.ndarray) -> Transcript:
        try:
            return await asyncio.to_thread(self._transcribe_sync, audio)
        except STTError:
            raise
        except Exception as e:
            raise STTError(str(e)) from e
