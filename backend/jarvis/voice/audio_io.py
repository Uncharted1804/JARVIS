"""Microphone capture and speaker playback through sounddevice (PortAudio).

Privacy: the microphone stream exists only between `Recorder.start()` and
`Recorder.stop()` (push-to-talk). Audio stays in memory and is never written to disk.

The PortAudio callbacks run on a real-time audio thread: they only copy samples and
update a level value, never block.
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Protocol

import numpy as np

STT_RATE = 16_000

# Peak below this over a whole recording means the device sent digital silence: a
# muted mic or a blocked device, not a quiet room (room noise is far above 1 LSB).
DIGITAL_SILENCE_PEAK = 1e-4


class MicUnavailable(RuntimeError):
    """The microphone could not be opened (missing, busy, or blocked by Windows)."""


class AudioOutputError(RuntimeError):
    """The output device could not be opened."""


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if x.size else 0.0


def resample(x: np.ndarray, src: int, dst: int) -> np.ndarray:
    """Linear resampling. Good enough for speech recognition input."""
    if src == dst or x.size == 0:
        return x.astype(np.float32, copy=False)
    n = round(x.size * dst / src)
    return np.interp(np.linspace(0, x.size - 1, n), np.arange(x.size), x).astype(np.float32)


class Recorder(Protocol):
    @property
    def level(self) -> float: ...
    @property
    def active(self) -> bool: ...
    def start(self) -> None: ...
    def stop(self) -> np.ndarray: ...  # mono float32 at 16 kHz


class Player(Protocol):
    @property
    def level(self) -> float: ...
    def prepare(self, sample_rate: int) -> None: ...  # open the output stream early
    def enqueue(self, samples: np.ndarray, sample_rate: int) -> None: ...
    def wait_drained(self, timeout: float | None = None) -> bool: ...
    def stop(self) -> None: ...  # discard everything, silence now


def init_portaudio() -> int:
    """Import sounddevice, which initialises PortAudio and enumerates every endpoint.
    With many remembered Bluetooth devices this took ~750 ms here, so the Bridge does it
    during warm-up instead of on the first press (it would clip the first words)."""
    import sounddevice as sd

    return len(sd.query_devices())


def _device(name: str, kind: str) -> int | str | None:
    """Resolve a configured name substring (or "" for the system default)."""
    if not name:
        return None
    import sounddevice as sd

    return int(sd.query_devices(name, kind=kind)["index"])


class SoundDeviceRecorder:
    """Push-to-talk capture into a bounded in-memory buffer."""

    def __init__(self, device: str = "", max_seconds: float = 30.0) -> None:
        self.device_name = device
        self.max_seconds = max_seconds
        self._stream = None
        self._chunks: list[np.ndarray] = []
        self._frames = 0
        self._max_frames = 0
        self._rate = STT_RATE
        self._level = 0.0
        self._lock = threading.Lock()

    @property
    def level(self) -> float:
        return self._level

    @property
    def active(self) -> bool:
        return self._stream is not None

    def _callback(self, indata, frames, time, status) -> None:
        mono = indata[:, 0]
        self._level = rms(mono)
        with self._lock:
            room = self._max_frames - self._frames
            if room > 0:
                take = mono[:room].copy()
                self._chunks.append(take)
                self._frames += take.size

    def start(self) -> None:
        import sounddevice as sd

        if self._stream is not None:
            return
        self._chunks, self._frames, self._level = [], 0, 0.0
        try:
            dev = _device(self.device_name, "input")
            info = sd.query_devices(dev, kind="input")
        except Exception as e:
            raise MicUnavailable(str(e)) from e
        # Ask for 16 kHz; if the device/host API refuses, use its native rate and resample.
        for rate in (STT_RATE, int(info["default_samplerate"])):
            try:
                stream = sd.InputStream(
                    samplerate=rate,
                    channels=1,
                    dtype="float32",
                    device=dev,
                    callback=self._callback,
                )
                stream.start()
            except Exception as e:
                last = e
                continue
            self._rate = rate
            self._max_frames = int(self.max_seconds * rate)
            self._stream = stream
            return
        raise MicUnavailable(str(last))

    def stop(self) -> np.ndarray:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()
        with self._lock:
            audio = np.concatenate(self._chunks) if self._chunks else np.zeros(0, np.float32)
            self._chunks, self._frames = [], 0
        self._level = 0.0
        return resample(audio, self._rate, STT_RATE)


class SoundDevicePlayer:
    """One output stream per utterance; sentence chunks are appended as they arrive.

    `stop()` drops queued audio and aborts the stream (no waiting for buffers), so
    sound stops within one audio block.
    """

    def __init__(self, device: str = "") -> None:
        self.device_name = device
        self._stream = None
        self._rate: int | None = None
        self._queue: deque[np.ndarray] = deque()
        self._current: np.ndarray | None = None
        self._pos = 0
        self._level = 0.0
        self._lock = threading.Lock()
        self._drained = threading.Event()
        self._drained.set()

    @property
    def level(self) -> float:
        return self._level

    def _callback(self, outdata, frames, time, status) -> None:
        filled = 0
        with self._lock:
            while filled < frames:
                if self._current is None or self._pos >= self._current.size:
                    if not self._queue:
                        break
                    self._current, self._pos = self._queue.popleft(), 0
                n = min(frames - filled, self._current.size - self._pos)
                outdata[filled : filled + n, 0] = self._current[self._pos : self._pos + n]
                self._pos += n
                filled += n
            if filled < frames:
                outdata[filled:, 0] = 0
            busy = bool(self._queue) or (
                self._current is not None and self._pos < self._current.size
            )
        self._level = rms(outdata[:filled, 0]) if filled else 0.0
        if not busy:
            self._drained.set()

    def _ensure_stream(self, rate: int) -> None:
        import sounddevice as sd

        if self._stream is not None and self._rate == rate:
            return
        self._close()
        try:
            self._stream = sd.OutputStream(
                samplerate=rate,
                channels=1,
                dtype="float32",
                device=_device(self.device_name, "output"),
                callback=self._callback,
            )
            self._stream.start()
        except Exception as e:
            self._stream = None
            raise AudioOutputError(str(e)) from e
        self._rate = rate

    def prepare(self, sample_rate: int) -> None:
        """Open the stream before audio exists (plays silence until then). Opening it
        later, while synthesis saturates the CPU, measured ~735 ms instead of ~70 ms."""
        self._ensure_stream(sample_rate)

    def enqueue(self, samples: np.ndarray, sample_rate: int) -> None:
        with self._lock:
            self._drained.clear()
            self._queue.append(np.asarray(samples, dtype=np.float32))
        self._ensure_stream(sample_rate)

    def wait_drained(self, timeout: float | None = None) -> bool:
        return self._drained.wait(timeout)

    def _close(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.abort()  # immediate: does not play pending buffers
            finally:
                stream.close()

    def stop(self) -> None:
        with self._lock:
            self._queue.clear()
            self._current, self._pos = None, 0
        self._close()
        self._level = 0.0
        self._drained.set()

    def close(self) -> None:
        self.stop()
