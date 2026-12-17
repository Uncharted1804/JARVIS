"""Phase 2b spike: openWakeWord "hey_jarvis" on this laptop's microphone.

    uv run python scripts/wake_spike.py recall     # say "Hey JARVIS" when prompted (10x)
    uv run python scripts/wake_spike.py false 300  # talk / play a video for 300 s
    uv run python scripts/wake_spike.py self       # Kokoro says "Jarvis" through speakers

Needs models/openwakeword (scripts/fetch-voice-models.ps1). Audio stays in memory;
nothing is written to disk. Prints the max score per second, detections, CPU use, and
(recall) the delay from the end of the phrase to the detection.
"""

from __future__ import annotations

import argparse
import queue
import sys
import threading
import time
from pathlib import Path

import numpy as np
import sounddevice as sd
from openwakeword.model import Model

ROOT = Path(__file__).resolve().parents[1]
OWW = ROOT / "models" / "openwakeword"
FRAME = 1280  # 80 ms at 16 kHz
RATE = 16_000


def load_model() -> tuple[Model, str]:
    t = time.perf_counter()
    m = Model(
        wakeword_models=[str(OWW / "hey_jarvis_v0.1.onnx")],
        inference_framework="onnx",
        melspec_model_path=str(OWW / "melspectrogram.onnx"),
        embedding_model_path=str(OWW / "embedding_model.onnx"),
    )
    key = next(iter(m.models))
    print(f"model loaded in {time.perf_counter() - t:.2f} s (key {key})")
    return m, key


class Detector:
    """Mic -> 80 ms int16 frames -> scores, with detections (threshold + cooldown)."""

    def __init__(self, threshold: float, cooldown: float, device: str | None) -> None:
        self.model, self.key = load_model()
        self.threshold, self.cooldown = threshold, cooldown
        self.frames: queue.Queue[np.ndarray] = queue.Queue()
        self.device = device
        self.log: list[tuple[float, float, float]] = []  # (t, score, rms)
        self.detections: list[tuple[float, float]] = []  # (t, score)
        self._last = -1e9

    def _cb(self, indata, frames, t, status) -> None:
        self.frames.put(indata[:, 0].copy())

    def run(self, seconds: float, on_tick=None) -> None:
        t0 = time.monotonic()
        cpu0 = time.process_time()
        infer = 0.0
        sec_max, sec_start = 0.0, t0
        with sd.InputStream(
            samplerate=RATE,
            channels=1,
            dtype="int16",
            blocksize=FRAME,
            device=self.device,
            callback=self._cb,
        ):
            while (now := time.monotonic()) - t0 < seconds:
                try:
                    x = self.frames.get(timeout=0.5)
                except queue.Empty:
                    continue
                a = time.perf_counter()
                s = float(self.model.predict(x)[self.key])
                infer += time.perf_counter() - a
                now = time.monotonic()
                r = float(np.sqrt(np.mean(np.square(x.astype(np.float64))))) / 32768
                self.log.append((now - t0, s, r))
                sec_max = max(sec_max, s)
                if s >= self.threshold and now - self._last >= self.cooldown:
                    self._last = now
                    self.detections.append((now - t0, s))
                    print(f"  ** DETECTED at {now - t0:5.1f} s  score {s:.3f}")
                if now - sec_start >= 1.0:
                    bar = "#" * int(sec_max * 40)
                    print(f"  {now - t0:5.1f} s  max {sec_max:.3f} {bar}")
                    sec_max, sec_start = 0.0, now
                if on_tick:
                    on_tick(now - t0)
        wall = time.monotonic() - t0
        cpu = time.process_time() - cpu0
        n = len(self.log)
        print(
            f"\nframes {n}, inference {infer / max(n, 1) * 1000:.1f} ms/frame, "
            f"process CPU {cpu / wall * 100:.1f}% of one core "
            f"({cpu / wall * 100 / (__import__('os').cpu_count() or 1):.2f}% of all cores)"
        )


def end_of_phrase_delay(log, t_det: float) -> float | None:
    """Delay from the end of speech (frame energy back near the noise floor) to the
    detection. Negative: detected while still speaking."""
    before = [(t, r) for t, _, r in log if t_det - 3.0 <= t <= t_det]
    after = [(t, r) for t, _, r in log if t_det < t <= t_det + 1.5]
    window = before + after
    if len(window) < 10:
        return None
    floor = float(np.percentile([r for _, r in window], 15))
    speech = max(floor * 4, 0.003)
    last_speech = None
    for t, r in window:
        if r >= speech:
            last_speech = t
        elif last_speech is not None and t > t_det and t - last_speech > 0.24:
            break  # 3 quiet frames after the detection: the phrase is over
    return None if last_speech is None else t_det - last_speech


def recall(args) -> None:
    d = Detector(args.threshold, 2.0, args.input)
    n, every = 10, 6.0
    print(f'\nSay "Hey JARVIS" at normal distance each time you see SAY ({n} times).\n')
    time.sleep(1)
    prompts: list[float] = []

    def tick(t: float) -> None:
        k = int((t - 2.0) // every)
        if 0 <= k < n and len(prompts) == k:
            prompts.append(t)
            print(f'\n>>> SAY "Hey JARVIS" now ({k + 1}/{n})\n')

    d.run(2.0 + n * every + 2.0, tick)
    hits, delays = 0, []
    for k, p in enumerate(prompts):
        found = [(t, s) for t, s in d.detections if p <= t < p + every]
        if found:
            hits += 1
            delay = end_of_phrase_delay(d.log, found[0][0])
            if delay is not None:
                delays.append(delay)
            print(
                f"  prompt {k + 1}: detected after {found[0][0] - p:.2f} s, score "
                f"{found[0][1]:.3f}, end of phrase -> detection "
                f"{'?' if delay is None else f'{delay * 1000:.0f} ms'}"
            )
        else:
            best = max((s for t, s, _ in d.log if p <= t < p + every), default=0)
            print(f"  prompt {k + 1}: MISSED (best score {best:.3f})")
    extra = len(d.detections) - hits
    print(f"\nrecall {hits}/{n} at threshold {args.threshold}; extra detections {extra}")
    if delays:
        print(
            f"end of phrase -> detection: median {np.median(delays) * 1000:.0f} ms, "
            f"range {min(delays) * 1000:.0f}-{max(delays) * 1000:.0f} ms"
        )


def false_triggers(args) -> None:
    d = Detector(args.threshold, 2.0, args.input)
    print(f"\nTalk normally / play a video for {args.seconds:.0f} s. Don't say the wake word.\n")
    d.run(args.seconds)
    per_min = len(d.detections) / (args.seconds / 60)
    print(
        f"\nfalse triggers: {len(d.detections)} in {args.seconds:.0f} s "
        f"= {per_min:.2f}/min at threshold {args.threshold}"
    )
    top = sorted((s for _, s, _ in d.log), reverse=True)[:5]
    print("highest scores:", ", ".join(f"{s:.3f}" for s in top))


SELF_LINES = [
    "Evening. Jarvis here, what can I do for you?",
    "I'm Jarvis, your assistant. Everything runs on this laptop.",
    "TCP checks that every packet arrives, in order. UDP just sends them and hopes for "
    "the best, which is why games and calls use it.",
    "Jarvis can't set reminders yet, so that one's for your phone.",
    "You can wake me by saying hey Jarvis.",  # worst case: the wake phrase itself
]


def self_trigger(args) -> None:
    from kokoro_onnx import Kokoro

    k = Kokoro(
        str(ROOT / "models/kokoro/kokoro-v1.0.onnx"), str(ROOT / "models/kokoro/voices-v1.0.bin")
    )
    clips = []
    for line in SELF_LINES:
        a, sr = k.create(line, voice="bm_george", speed=1.15, lang="en-gb")
        clips.append((line, a.astype(np.float32), sr))
    out = sd.query_devices(args.speaker, kind="output")
    print(f"playing through: {out['name']} (Windows volume as set)")
    d = Detector(args.threshold, 2.0, args.input)
    marks: list[tuple[float, float, str]] = []
    t0 = [0.0]

    def player() -> None:
        # One persistent stream, as the Bridge's player uses: sd.play() opens and
        # closes a stream per clip, and its blocking finish stalled the mic up to 1.3 s.
        sr = clips[0][2]
        with sd.OutputStream(samplerate=sr, channels=1, dtype="float32", device=out["index"]) as o:
            time.sleep(2.0)
            for line, a, _ in clips:
                start = time.monotonic() - t0[0]
                o.write(a.reshape(-1, 1))
                marks.append((start, time.monotonic() - t0[0], line))
                o.write(np.zeros((int(sr * 1.5), 1), np.float32))

    t0[0] = time.monotonic()
    th = threading.Thread(target=player, daemon=True)
    th.start()
    total = 2.0 + sum(a.size / sr + 1.7 for _, a, sr in clips) + 8.0
    d.run(total)
    th.join(5)
    print()
    for start, end, line in marks:
        best = max((s for t, s, _ in d.log if start <= t <= end + 1.0), default=0)
        peak = max((r for t, _, r in d.log if start <= t <= end), default=0)
        trig = [s for t, s in d.detections if start <= t <= end + 1.0]
        print(
            f"  {start:5.1f}-{end:5.1f} s  max {best:.3f}  mic rms {peak:.3f}  "
            f"{'TRIGGERED' if trig else 'ok':9s}  {line}"
        )
    print(
        f"\nself-triggers: {len(d.detections)} of {len(marks)} lines at threshold {args.threshold}"
    )


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("phase", choices=["recall", "false", "self"])
    p.add_argument("seconds", nargs="?", type=float, default=60.0)
    p.add_argument("--threshold", type=float, default=0.5)
    p.add_argument("--input", default=None, help="input device name (default: system)")
    p.add_argument(
        "--speaker", default="Speaker (Realtek(R) Audio), MME", help="output device for 'self'"
    )
    args = p.parse_args()
    if not (OWW / "hey_jarvis_v0.1.onnx").exists():
        print("models/openwakeword missing: run scripts/fetch-voice-models.ps1")
        return 1
    {"recall": recall, "false": false_triggers, "self": self_trigger}[args.phase](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
