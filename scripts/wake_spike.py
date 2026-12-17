"""Phase 2b spike: openWakeWord "hey_jarvis" on this laptop's microphone.

    uv run python scripts/wake_spike.py recall [--save-clips]  # say "Hey JARVIS" 10x
    uv run python scripts/wake_spike.py false 300   # talk / play a video for 300 s
    uv run python scripts/wake_spike.py self        # Kokoro says "Jarvis" through speakers
    uv run python scripts/wake_spike.py negatives 180  # record normal talk as 3 s clips
    uv run python scripts/wake_spike.py sweep       # replay saved clips at several thresholds
    uv run python scripts/wake_spike.py kokoro-negatives  # ~60 s of JARVIS's own voice as clips
    uv run python scripts/wake_spike.py sweep --verifier  # held-out custom-verifier grid
    uv run python scripts/wake_spike.py purge       # delete every saved clip

Needs models/openwakeword (scripts/fetch-voice-models.ps1).

Audio stays in memory unless you ask for clips: `recall --save-clips` and `negatives`
write 16 kHz mono WAVs to %LOCALAPPDATA%\\JARVIS\\wake_clips (outside the repo; `purge`
deletes them). The microphone is opened the same way as the Bridge: 16 kHz float32 if
the host API accepts it, else the device's own rate, resampled.
"""

from __future__ import annotations

import argparse
import os
import queue
import shutil
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
OWW = ROOT / "models" / "openwakeword"
FRAME = 1280  # 80 ms at 16 kHz
RATE = 16_000
COOLDOWN_S = 2.0
SWEEP_THRESHOLDS = (0.05, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5)
NEG_CLIP_S = 3.0
VERIFIER_GATES = (0.01, 0.02, 0.05, 0.1)  # Model(custom_verifier_threshold=...)
VERIFIER_THRESHOLDS = (0.3, 0.5, 0.7)  # detection threshold on the verifier's output
POS_FEATURE_THRESHOLD = 0.01  # base score needed to take a positive frame's features
POS_FEATURE_N = 5


# ---------------------------------------------------------------- pure helpers (tested)


def dbfs(rms: float) -> float:
    """RMS of a [-1, 1] signal in dB relative to full scale; floored at -120."""
    return 20.0 * float(np.log10(max(rms, 1e-6)))


def frame_rms(frame: np.ndarray) -> float:
    """RMS of an int16 frame, as a fraction of full scale."""
    return float(np.sqrt(np.mean(np.square(frame.astype(np.float64))))) / 32768.0


def count_detections(scores, threshold: float, cooldown_frames: int) -> int:
    """Detections in a per-frame score stream: score >= threshold, then a cooldown."""
    n, last = 0, -(10**9)
    for i, s in enumerate(scores):
        if s >= threshold and i - last >= cooldown_frames:
            n, last = n + 1, i
    return n


def sweep_table(
    pos: dict[str, list[list[float]]], neg: list[list[float]], thresholds, cooldown_frames: int
) -> list[dict]:
    """For each threshold: positives detected per run, and detections in the negatives.

    `pos` maps a run name to its clips' score streams; `neg` is a list of score streams.
    """
    rows = []
    for th in thresholds:
        runs = {
            run: (sum(1 for c in clips if max(c, default=0.0) >= th), len(clips))
            for run, clips in pos.items()
        }
        false = sum(count_detections(c, th, cooldown_frames) for c in neg)
        rows.append({"threshold": th, "runs": runs, "false": false})
    return rows


def gated_scores(base, verified, gate: float) -> list[float]:
    """openWakeWord's custom-verifier rule (Model.predict, 0.6.0): a frame whose base score
    reaches `gate` takes the verifier's probability instead. `verified[i]` is None where the
    verifier wasn't run (base below every gate)."""
    return [v if b >= gate and v is not None else b for b, v in zip(base, verified, strict=True)]


def halves(items: list) -> tuple[list, list]:
    """First and second half, kept contiguous (neighbouring clips of one recording are alike)."""
    k = len(items) // 2
    return items[:k], items[k:]


def clip_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "JARVIS" / "wake_clips"


def write_wav(path: Path, frames: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(frames.astype(np.int16).tobytes())


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
            raise ValueError(f"{path.name}: not 16 kHz mono int16")
        return np.frombuffer(w.readframes(w.getnframes()), np.int16)


# ---------------------------------------------------------------- model and mic


def load_model():
    from openwakeword.model import Model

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

    def __init__(
        self, threshold: float, cooldown: float, device: str | None, keep_audio: bool = False
    ) -> None:
        self.model, self.key = load_model()
        self.threshold, self.cooldown = threshold, cooldown
        self.blocks: queue.Queue[np.ndarray] = queue.Queue()
        self.device = device
        self.keep_audio = keep_audio
        self.audio: list[np.ndarray] = []  # int16 frames, aligned with self.log
        self.log: list[tuple[float, float, float]] = []  # (t, score, rms)
        self.detections: list[tuple[float, float]] = []  # (t, score)
        self._last = -1e9

    def _cb(self, indata, frames, t, status) -> None:
        self.blocks.put(indata[:, 0].copy())

    def _open(self):
        """Open the mic as the Bridge does and print what was opened."""
        import sounddevice as sd

        info = sd.query_devices(self.device, kind="input")
        api = sd.query_hostapis(info["hostapi"])["name"]
        native = int(info["default_samplerate"])
        print(
            f"input device: {info['name']}\n"
            f"  host API: {api}; default sample rate: {native} Hz; "
            f"channels: {info['max_input_channels']}"
        )
        last: Exception | None = None
        for rate in (RATE, native):
            try:
                s = sd.InputStream(
                    samplerate=rate,
                    channels=1,
                    dtype="float32",
                    device=info["index"],
                    callback=self._cb,
                )
            except Exception as e:
                last = e
                continue
            how = (
                "opened natively at 16 kHz (no resampling here"
                + (
                    f"; {api} may convert from {native} Hz inside Windows)"
                    if native != RATE
                    else ")"
                )
                if rate == RATE
                else f"16 kHz refused ({last}); opened at {rate} Hz and resampled here"
            )
            print(f"  stream: {how}")
            return s, rate
        raise SystemExit(f"could not open the mic: {last}")

    def run(self, seconds: float, on_tick=None, quiet: bool = False) -> None:
        stream, rate = self._open()
        t0 = time.monotonic()
        cpu0 = time.process_time()
        infer = 0.0
        sec_max, sec_start = 0.0, t0
        pending = np.zeros(0, np.float32)
        with stream:
            while (now := time.monotonic()) - t0 < seconds:
                try:
                    block = self.blocks.get(timeout=0.5)
                except queue.Empty:
                    continue
                if rate != RATE:
                    n = round(block.size * RATE / rate)
                    block = np.interp(
                        np.linspace(0, block.size - 1, n), np.arange(block.size), block
                    ).astype(np.float32)
                pending = np.concatenate([pending, block])
                while pending.size >= FRAME:
                    x = (np.clip(pending[:FRAME], -1, 1) * 32767).astype(np.int16)
                    pending = pending[FRAME:]
                    a = time.perf_counter()
                    s = float(self.model.predict(x)[self.key])
                    infer += time.perf_counter() - a
                    now = time.monotonic()
                    self.log.append((now - t0, s, frame_rms(x)))
                    if self.keep_audio:
                        self.audio.append(x)
                    sec_max = max(sec_max, s)
                    if s >= self.threshold and now - self._last >= self.cooldown:
                        self._last = now
                        self.detections.append((now - t0, s))
                        print(f"  ** DETECTED at {now - t0:5.1f} s  score {s:.3f}")
                    if now - sec_start >= 1.0:
                        if not quiet:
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
            f"({cpu / wall * 100 / (os.cpu_count() or 1):.2f}% of all cores)"
        )

    def window(self, start: float, end: float) -> list[int]:
        return [i for i, (t, _, _) in enumerate(self.log) if start <= t < end]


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


# ---------------------------------------------------------------- phases


def recall(args) -> None:
    d = Detector(args.threshold, COOLDOWN_S, args.input, keep_audio=args.save_clips)
    n, every = 10, 6.0
    print(f'\nSay "Hey JARVIS" each time you see SAY ({n} times).\n')
    time.sleep(1)
    prompts: list[float] = []

    def tick(t: float) -> None:
        k = int((t - 2.0) // every)
        if 0 <= k < n and len(prompts) == k:
            prompts.append(t)
            print(f'\n>>> SAY "Hey JARVIS" now ({k + 1}/{n})\n')

    d.run(2.0 + n * every + 2.0, tick)
    run = time.strftime("%Y%m%d-%H%M%S")
    out = clip_dir() / "pos"
    hits, delays, bests = 0, [], []
    print()
    for k, p in enumerate(prompts):
        idx = d.window(p, p + every)
        best = max((d.log[i][1] for i in idx), default=0.0)
        rms = [d.log[i][2] for i in idx] or [0.0]
        bests.append(best)
        found = [(t, s) for t, s in d.detections if p <= t < p + every]
        line = (
            f"  prompt {k + 1:2d}: best {best:.3f}  peak {dbfs(max(rms)):6.1f} dBFS  "
            f"median {dbfs(float(np.median(rms))):6.1f} dBFS  "
            f"{'DETECTED' if found else 'missed'}"
        )
        if found:
            hits += 1
            delay = end_of_phrase_delay(d.log, found[0][0])
            if delay is not None:
                delays.append(delay)
                line += f" ({delay * 1000:.0f} ms after the phrase)"
        print(line)
        if args.save_clips and idx:
            write_wav(out / f"{run}_p{k + 1:02d}.wav", np.concatenate([d.audio[i] for i in idx]))
    extra = len(d.detections) - hits
    print(f"\nrecall {hits}/{n} at threshold {args.threshold}; extra detections {extra}")
    print("best scores, sorted:", ", ".join(f"{s:.3f}" for s in sorted(bests)))
    if delays:
        print(
            f"end of phrase -> detection: median {np.median(delays) * 1000:.0f} ms, "
            f"range {min(delays) * 1000:.0f}-{max(delays) * 1000:.0f} ms"
        )
    if args.save_clips:
        print(f"\nsaved {len(prompts)} clips (run {run}) to {out}")


def false_triggers(args) -> None:
    d = Detector(args.threshold, COOLDOWN_S, args.input)
    print(f"\nTalk normally / play a video for {args.seconds:.0f} s. Don't say the wake word.\n")
    d.run(args.seconds)
    per_min = len(d.detections) / (args.seconds / 60)
    print(
        f"\nfalse triggers: {len(d.detections)} in {args.seconds:.0f} s "
        f"= {per_min:.2f}/min at threshold {args.threshold}"
    )
    top = sorted((s for _, s, _ in d.log), reverse=True)[:5]
    print("highest scores:", ", ".join(f"{s:.3f}" for s in top))


def negatives(args) -> None:
    d = Detector(args.threshold, COOLDOWN_S, args.input, keep_audio=True)
    print(
        f"\nTalk normally for {args.seconds:.0f} s (read something aloud, chat, think "
        "aloud). Don't say the wake word. Saving it as 3 s clips.\n"
    )
    d.run(args.seconds, quiet=False)
    audio = np.concatenate(d.audio) if d.audio else np.zeros(0, np.int16)
    run = time.strftime("%Y%m%d-%H%M%S")
    out = clip_dir() / "neg"
    step = int(NEG_CLIP_S * RATE)
    n = 0
    for i in range(0, audio.size - step + 1, step):
        n += 1
        write_wav(out / f"{run}_n{n:03d}.wav", audio[i : i + step])
    rms = [r for _, _, r in d.log] or [0.0]
    print(
        f"\nsaved {n} clips of {NEG_CLIP_S:.0f} s to {out}\n"
        f"level: peak {dbfs(max(rms)):.1f} dBFS, median {dbfs(float(np.median(rms))):.1f} dBFS; "
        f"live detections at {args.threshold}: {len(d.detections)}"
    )


def score_clip(model, key: str, audio: np.ndarray) -> list[float]:
    """Scores for one clip from a freshly reset model. One second of silence goes first
    so the feature buffers are past their start-up frames when the clip begins."""
    np.random.seed(0)  # Model.reset() fills the feature buffer from random noise
    model.reset()
    x = np.concatenate([np.zeros(RATE, np.int16), audio])
    scores = []
    for i in range(0, x.size - FRAME + 1, FRAME):
        s = float(model.predict(x[i : i + FRAME])[key])
        if i >= RATE:
            scores.append(s)
    return scores


def sweep(args) -> None:
    base = clip_dir()
    pos_files = sorted((base / "pos").glob("*.wav"))
    neg_files = sorted(f for f in (base / "neg").glob("*.wav") if not f.name.startswith("kokoro_"))
    if not pos_files:
        print(f"no positive clips in {base / 'pos'}: run `recall --save-clips` first")
        return
    model, key = load_model()
    if args.verifier:
        verifier_sweep(model, key, base)
        return
    pos: dict[str, list[list[float]]] = {}
    print(f"\npositives ({len(pos_files)} clips in {base / 'pos'}):")
    for f in pos_files:
        run = f.stem.rsplit("_", 1)[0]
        s = score_clip(model, key, read_wav(f))
        pos.setdefault(run, []).append(s)
        print(f"  {f.name}: max {max(s, default=0):.3f}")
    neg = [score_clip(model, key, read_wav(f)) for f in neg_files]
    neg_s = len(neg_files) * NEG_CLIP_S
    top = sorted((max(c, default=0) for c in neg), reverse=True)[:5]
    print(
        f"negatives: {len(neg_files)} clips ({neg_s / 60:.1f} min) in {base / 'neg'}; "
        f"highest clip scores: {', '.join(f'{s:.3f}' for s in top) or '-'}"
    )
    runs = list(pos)
    cooldown = round(COOLDOWN_S * RATE / FRAME)
    rows = sweep_table(pos, neg, SWEEP_THRESHOLDS, cooldown)
    head = "  ".join(f"{r[-6:]:>8s}" for r in runs)
    print(f"\nthreshold  {head}     all  false (neg)  false/min")
    for row in rows:
        cells = "  ".join(f"{h:>4d}/{t:<3d}" for h, t in (row["runs"][r] for r in runs))
        hit = sum(h for h, _ in row["runs"].values())
        tot = sum(t for _, t in row["runs"].values())
        per_min = row["false"] / (neg_s / 60) if neg_s else float("nan")
        print(
            f"  {row['threshold']:>5.2f}    {cells}  {hit:>3d}/{tot:<3d}  "
            f"{row['false']:>8d}     {per_min:6.2f}"
        )
    print(f"\n(runs by start time: {', '.join(runs)}; a detection needs score >= threshold)")


# ---------------------------------------------------------------- custom verifier


def frame_features(model, key: str, audio: np.ndarray, min_gate: float):
    """Base score per frame (after 1 s of silence, as score_clip) and, where the score
    reaches `min_gate`, the features a custom verifier would see for that frame."""
    np.random.seed(0)
    model.reset()
    x = np.concatenate([np.zeros(RATE, np.int16), audio])
    base, feats = [], []
    for i in range(0, x.size - FRAME + 1, FRAME):
        s = float(model.predict(x[i : i + FRAME])[key])
        if i < RATE:
            continue
        base.append(s)
        feats.append(
            model.preprocessor.get_features(model.model_inputs[key]) if s >= min_gate else None
        )
    return base, feats


def training_features(model, key: str, audio: np.ndarray, positive: bool) -> np.ndarray:
    """Features as openWakeWord's train_custom_verifier collects them, called directly:
    positives with a low score threshold (weak detections still count), negatives every frame.
    """
    from openwakeword.custom_verifier_model import get_reference_clip_features

    np.random.seed(0)
    model.reset()
    if positive:
        x = np.concatenate([np.zeros(RATE, np.int16), audio])
        return get_reference_clip_features(
            x, model, key, threshold=POS_FEATURE_THRESHOLD, N=POS_FEATURE_N
        )
    return get_reference_clip_features(audio, model, key, threshold=0.0, N=1)


def train(pos_feats: list[np.ndarray], neg_feats: list[np.ndarray]):
    from openwakeword.custom_verifier_model import train_verifier_model

    p, n = np.vstack(pos_feats), np.vstack(neg_feats)
    labels = np.array([1] * p.shape[0] + [0] * n.shape[0])
    return train_verifier_model(np.vstack([p, n]), labels)


def verify(clf, feats: list) -> list[float | None]:
    idx = [i for i, f in enumerate(feats) if f is not None]
    out: list[float | None] = [None] * len(feats)
    if idx:
        probs = clf.predict_proba(np.vstack([feats[i] for i in idx]))[:, -1]
        for i, p in zip(idx, probs, strict=True):
            out[i] = float(p)
    return out


def verifier_sweep(model, key: str, base: Path) -> None:
    """Leave one recall run out x one half of the negatives out; train on the rest with the
    library's own feature extraction and classifier; score the held-out clips."""
    pos_runs: dict[str, list[Path]] = {}
    for f in sorted((base / "pos").glob("*.wav")):
        pos_runs.setdefault(f.stem.rsplit("_", 1)[0], []).append(f)
    neg_all = sorted((base / "neg").glob("*.wav"))
    neg_user = [f for f in neg_all if not f.name.startswith("kokoro_")]
    neg_kok = [f for f in neg_all if f.name.startswith("kokoro_")]
    if len(pos_runs) < 2 or len(neg_user) < 2:
        print("need at least 2 recall runs and some negatives for a held-out sweep")
        return
    print(
        f"verifier sweep: {len(pos_runs)} recall runs "
        f"({sum(len(v) for v in pos_runs.values())} clips), {len(neg_user)} talk clips, "
        f"{len(neg_kok)} Kokoro clips"
    )
    t = time.perf_counter()
    pos_all = [f for fs in pos_runs.values() for f in fs]
    audio = {f: read_wav(f) for f in [*pos_all, *neg_all]}
    min_gate = min(VERIFIER_GATES)
    tests = {f: frame_features(model, key, a, min_gate) for f, a in audio.items()}
    pos_set = set(pos_all)
    trains = {f: training_features(model, key, a, f in pos_set) for f, a in audio.items()}
    print(f"features extracted in {time.perf_counter() - t:.1f} s")
    empty = [f.name for f in pos_set if trains[f].shape[0] == 0]
    if empty:
        print(
            f"{len(empty)} positives never reach base score {POS_FEATURE_THRESHOLD} "
            f"and give no training features: {', '.join(sorted(empty))}"
        )

    user_halves, kok_halves = halves(neg_user), halves(neg_kok)
    cooldown = round(COOLDOWN_S * RATE / FRAME)
    grid = [(g, v) for g in VERIFIER_GATES for v in VERIFIER_THRESHOLDS]
    # results[(gate, vth)] -> per left-out run: hits, clips; talk detections; kokoro detections
    res = {
        k: {
            "hits": dict.fromkeys(pos_runs, 0),
            "n": dict.fromkeys(pos_runs, 0),
            "talk": 0,
            "kok": 0,
        }
        for k in grid
    }
    talk_s = kok_s = 0.0
    for run in pos_runs:
        for h in (0, 1):
            train_pos = [f for r, fs in pos_runs.items() if r != run for f in fs]
            train_neg = user_halves[1 - h] + kok_halves[1 - h]
            clf = train([trains[f] for f in train_pos], [trains[f] for f in train_neg])
            ver = {
                f: verify(clf, tests[f][1])
                for f in [*pos_runs[run], *user_halves[h], *kok_halves[h]]
            }
            talk_s += len(user_halves[h]) * NEG_CLIP_S
            kok_s += len(kok_halves[h]) * NEG_CLIP_S
            for g, v in grid:
                r = res[(g, v)]
                for f in pos_runs[run]:
                    r["hits"][run] += max(gated_scores(tests[f][0], ver[f], g), default=0) >= v
                    r["n"][run] += 1
                for f in user_halves[h]:
                    r["talk"] += count_detections(gated_scores(tests[f][0], ver[f], g), v, cooldown)
                for f in kok_halves[h]:
                    r["kok"] += count_detections(gated_scores(tests[f][0], ver[f], g), v, cooldown)

    runs = list(pos_runs)
    head = "  ".join(f"{r[-6:]:>6s}" for r in runs)
    print(
        "\nheld-out recall per left-out run (out of 10, mean of the 2 negative halves);\n"
        "false/min on the held-out half of your talk; Kokoro = detections on JARVIS's voice\n"
    )
    print(f" gate  v_th  {head}   mean/10  false/min  Kokoro")
    for g, v in grid:
        r = res[(g, v)]
        rec = [10 * r["hits"][x] / r["n"][x] for x in runs]
        print(
            f" {g:4.2f}  {v:4.1f}  "
            + "  ".join(f"{x:6.1f}" for x in rec)
            + f"   {np.mean(rec):7.1f}  {r['talk'] / (talk_s / 60):9.2f}  {r['kok']:6d}"
        )
    print(
        f"\n(held-out audio: {talk_s / 60:.1f} min of talk, {kok_s / 60:.1f} min of Kokoro, "
        f"summed over {2 * len(runs)} trainings)"
    )


KOKORO_NEG_LINES = [
    "Evening. Jarvis here, what can I do for you?",
    "I'm Jarvis, your assistant. Everything runs on this laptop.",
    "Jarvis can't set reminders yet, so that one's for your phone.",
    "You can wake me by saying hey Jarvis.",
    "Jarvis is listening. Go ahead.",
    "Good morning. Jarvis online, all systems normal.",
    "This is Jarvis. I can't send messages yet, so that one's a quick text from you.",
    "Jarvis here. Canberra is the capital of Australia.",
    "Sure. Jarvis will keep it short: DNS turns names into addresses.",
    "Hey, it's Jarvis. I didn't catch that, could you say it again?",
    "Jarvis can't make calls yet. Your phone's the one for that.",
    "Right, Jarvis speaking. Tokyo is the capital of Japan.",
    "As Jarvis, I run entirely on this machine, nothing leaves it.",
    "Jarvis is a local assistant, so I might be wrong. Worth double checking.",
    "No timers yet, and Jarvis can't keep time either. Ten minutes, on your phone.",
    "Jarvis here again. India is on UTC plus five thirty.",
    "That's all from Jarvis for now.",
    "Hey Jarvis is the phrase that wakes me up.",
]


def kokoro_negatives(args) -> None:
    """~60 s of JARVIS's own voice (bm_george, speed 1.15) saying 'Jarvis', as 3 s clips."""
    from kokoro_onnx import Kokoro

    k = Kokoro(
        str(ROOT / "models/kokoro/kokoro-v1.0.onnx"), str(ROOT / "models/kokoro/voices-v1.0.bin")
    )
    parts = []
    for line in KOKORO_NEG_LINES:
        a, sr = k.create(line, voice="bm_george", speed=1.15, lang="en-gb")
        n = round(a.size * RATE / sr)
        a16 = np.interp(np.linspace(0, a.size - 1, n), np.arange(a.size), a)
        parts += [a16, np.zeros(int(0.3 * RATE))]
    audio = (np.clip(np.concatenate(parts), -1, 1) * 32767).astype(np.int16)
    out = clip_dir() / "neg"
    for old in out.glob("kokoro_*.wav"):
        old.unlink()
    step = int(NEG_CLIP_S * RATE)
    n = 0
    for i in range(0, audio.size - step + 1, step):
        n += 1
        write_wav(out / f"kokoro_n{n:03d}.wav", audio[i : i + step])
    print(f"saved {n} clips ({audio.size / RATE:.0f} s of bm_george) to {out}")


def purge(args) -> None:
    base = clip_dir()
    if not base.exists():
        print(f"nothing to delete: {base} does not exist")
        return
    n = sum(1 for _ in base.rglob("*.wav"))
    shutil.rmtree(base)
    print(f"deleted {base} ({n} clips)")


SELF_LINES = [
    "Evening. Jarvis here, what can I do for you?",
    "I'm Jarvis, your assistant. Everything runs on this laptop.",
    "TCP checks that every packet arrives, in order. UDP just sends them and hopes for "
    "the best, which is why games and calls use it.",
    "Jarvis can't set reminders yet, so that one's for your phone.",
    "You can wake me by saying hey Jarvis.",  # worst case: the wake phrase itself
]


def self_trigger(args) -> None:
    import sounddevice as sd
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
    d = Detector(args.threshold, COOLDOWN_S, args.input)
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
    p.add_argument(
        "phase",
        choices=["recall", "false", "self", "negatives", "kokoro-negatives", "sweep", "purge"],
    )
    p.add_argument("seconds", nargs="?", type=float, default=60.0)
    p.add_argument("--threshold", type=float, default=0.5)
    p.add_argument("--input", default=None, help="input device name (default: system)")
    p.add_argument(
        "--save-clips",
        action="store_true",
        help="recall: save each prompt's 6 s as a WAV under %%LOCALAPPDATA%%\\JARVIS\\wake_clips",
    )
    p.add_argument("--verifier", action="store_true", help="sweep: held-out custom-verifier grid")
    p.add_argument(
        "--speaker", default="Speaker (Realtek(R) Audio), MME", help="output device for 'self'"
    )
    args = p.parse_args()
    if args.phase == "purge":
        purge(args)
        return 0
    if not (OWW / "hey_jarvis_v0.1.onnx").exists():
        print("models/openwakeword missing: run scripts/fetch-voice-models.ps1")
        return 1
    {
        "recall": recall,
        "false": false_triggers,
        "self": self_trigger,
        "negatives": negatives,
        "kokoro-negatives": kokoro_negatives,
        "sweep": sweep,
    }[args.phase](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
