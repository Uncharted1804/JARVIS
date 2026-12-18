"""Phase 2a voice spike: STT (faster-whisper) on GPU/CPU and TTS (kokoro-onnx) on CPU.

Run:  uv run python scripts/voice_spike.py [--mic] [--no-play] [--device cuda|cpu]

- Never writes audio to disk. Model files are read from / downloaded to models/.
- --mic records 5 s from the default microphone (speak when prompted).
- Without --mic, STT is measured on a sentence synthesized by Kokoro (TTS -> STT).
- --e2e MODEL measures release-to-first-audio for that Ollama model: Kokoro speaks a
  prompt, then (clock starts = "release") Whisper transcribes it on --device, the brain
  streams a reply with the real system prompt, and Kokoro synthesizes the first sentence.
"""

# Dev-only spike: calls nvidia-smi and the local Ollama server on loopback.
# ruff: noqa: S603, S607, S310

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODELS = ROOT / "models"
KOKORO_MODEL = MODELS / "kokoro" / "kokoro-v1.0.onnx"
KOKORO_VOICES = MODELS / "kokoro" / "voices-v1.0.bin"
SENTENCE = "Good evening. The reactor is stable and all systems are running normally."


def register_cuda_wheels() -> list[str]:
    """Add the bin dirs of nvidia-cublas-cu12 / nvidia-cudnn-cu12 wheels (if installed)."""
    added = []
    try:
        import nvidia  # namespace package from the nvidia-* wheels
    except ImportError:
        return added
    for base in list(nvidia.__path__):
        for sub in ("cublas", "cudnn", "cuda_nvrtc", "cuda_runtime"):
            d = Path(base) / sub / "bin"
            if d.is_dir():
                os.add_dll_directory(str(d))
                os.environ["PATH"] = str(d) + os.pathsep + os.environ["PATH"]
                added.append(str(d))
    return added


def smi() -> str:
    q = "--query-gpu=memory.used,memory.total,utilization.gpu"
    try:
        out = subprocess.run(
            ["nvidia-smi", q, "--format=csv,noheader"], capture_output=True, text=True, timeout=10
        ).stdout.strip()
        apps = subprocess.run(
            [
                "nvidia-smi",
                "--query-compute-apps=pid,process_name,used_memory",
                "--format=csv,noheader",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        return f"{out}\n{apps}"
    except Exception as e:
        return f"nvidia-smi failed: {e}"


def ensure_qwen_loaded() -> None:
    import json
    import urllib.request

    body = json.dumps(
        {
            "model": "qwen3:8b",
            "prompt": "hi",
            "stream": False,
            "think": False,
            "keep_alive": "10m",
            "options": {"num_predict": 1},
        }
    ).encode()
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=120).read()
        print("qwen3:8b loaded in Ollama (keep_alive 10m)")
    except Exception as e:
        print(f"could not load qwen3:8b: {e}")


def record(seconds: float):
    import numpy as np
    import sounddevice as sd

    dev = sd.query_devices(kind="input")
    print(f"default input: {dev['name']} (default rate {dev['default_samplerate']:.0f} Hz)")
    print(f">>> SPEAK NOW for {seconds:.0f} s ...", flush=True)
    audio = sd.rec(int(seconds * 16000), samplerate=16000, channels=1, dtype="float32")
    sd.wait()
    print(">>> done recording")
    a = audio[:, 0]
    print(f"recorded {a.size / 16000:.1f} s, rms {float(np.sqrt(np.mean(a**2))):.4f}")
    return a


def tts(play: bool):
    import numpy as np
    from kokoro_onnx import Kokoro

    print("\n=== TTS: kokoro-onnx (CPU) ===")
    import onnxruntime as ort

    print("onnxruntime providers:", ort.get_available_providers())
    t = time.perf_counter()
    k = Kokoro(str(KOKORO_MODEL), str(KOKORO_VOICES))
    print(f"load: {time.perf_counter() - t:.2f} s ({KOKORO_MODEL.name})")
    voices = k.get_voices()
    en = [v for v in voices if v[:2] in ("af", "am", "bf", "bm")]
    print(f"{len(voices)} voices; English: {', '.join(en)}")
    results = {}
    for voice, lang in (("bm_george", "en-gb"), ("bf_emma", "en-gb"), ("am_michael", "en-us")):
        k.create("Warm up.", voice=voice, speed=1.0, lang=lang)  # first call warms ORT
        t = time.perf_counter()
        samples, sr = k.create(SENTENCE, voice=voice, speed=1.0, lang=lang)
        dt = time.perf_counter() - t
        dur = samples.size / sr
        results[voice] = (samples, sr)
        print(f"{voice}: synth {dt:.2f} s for {dur:.2f} s audio @ {sr} Hz -> RTF {dt / dur:.2f}")
    # time to first audio for a two-sentence reply, synthesizing sentence 1 alone
    first = "Good evening."
    t = time.perf_counter()
    _, sr = k.create(first, voice="bm_george", speed=1.0, lang="en-gb")
    print(
        f"time-to-first-audio (first sentence '{first}'): {(time.perf_counter() - t) * 1000:.0f} ms"
    )
    if play:
        import sounddevice as sd

        out = sd.query_devices(kind="output")
        print(f"playing bm_george on default output: {out['name']}")
        samples, sr = results["bm_george"]
        t = time.perf_counter()
        sd.play(samples, sr)
        sd.wait()
        print(f"played {samples.size / sr:.2f} s (wall {time.perf_counter() - t:.2f} s)")
        # stop latency: start playback, stop after 1 s
        sd.play(results["am_michael"][0], sr)
        time.sleep(1.0)
        t = time.perf_counter()
        sd.stop()
        print(f"sd.stop() returned in {(time.perf_counter() - t) * 1000:.0f} ms")
    return np.asarray(results["bm_george"][0]), sr


def stt(audio16k, device: str, compute_type: str) -> None:
    from faster_whisper import WhisperModel

    print(f"\n=== STT: faster-whisper small, device={device}, compute_type={compute_type} ===")
    t = time.perf_counter()
    try:
        model = WhisperModel(
            str(MODELS / "whisper" / "faster-whisper-small"),
            device=device,
            compute_type=compute_type,
        )
        print(f"load: {time.perf_counter() - t:.2f} s")
        for run in (1, 2):
            t = time.perf_counter()
            segments, _info = model.transcribe(
                audio16k, language="en", vad_filter=True, beam_size=5
            )
            text = " ".join(s.text.strip() for s in segments)
            dt = time.perf_counter() - t
            print(
                f"run {run}: {dt * 1000:.0f} ms for {audio16k.size / 16000:.1f} s audio -> {text!r}"
            )
        print("nvidia-smi with STT loaded:\n" + smi())
    except Exception as e:
        print(f"STT FAILED on {device}/{compute_type}: {type(e).__name__}: {e}")


E2E_PROMPTS = [
    "Good evening JARVIS.",
    "What's the difference between TCP and UDP?",
    "Tell me a joke.",
    "Explain recursion simply.",
    "How are you doing today?",
]


def e2e(model_tag: str, device: str) -> None:
    """Release-to-first-audio: STT -> brain (first sentence) -> TTS of that sentence."""
    import asyncio
    import statistics

    import numpy as np
    from faster_whisper import WhisperModel
    from kokoro_onnx import Kokoro

    sys.path.insert(0, str(ROOT / "backend"))
    from jarvis.brain.factory import make_provider
    from jarvis.brain.provider import TextDelta
    from jarvis.config import Settings
    from jarvis.voice.tts import SentenceChunker

    s = Settings()
    s.llm.model = model_tag
    provider = make_provider(s)
    compute = "float16" if device == "cuda" else "int8"
    whisper = WhisperModel(
        str(MODELS / "whisper" / f"faster-whisper-{s.voice.stt.model}"),
        device=device,
        compute_type=compute,
    )
    kokoro = Kokoro(str(KOKORO_MODEL), str(KOKORO_VOICES))
    kokoro.create("Warm up.", voice=s.voice.tts.voice, speed=s.voice.tts.speed, lang="en-gb")

    def to16k(samples, sr):
        n = int(samples.size * 16000 / sr)
        return np.interp(
            np.linspace(0, samples.size - 1, n), np.arange(samples.size), samples
        ).astype("float32")

    async def one(prompt: str) -> tuple[float, float, float, float]:
        samples, sr = kokoro.create(prompt, voice="am_michael", speed=1.0, lang="en-us")
        audio = to16k(samples, sr)
        t0 = time.perf_counter()  # the user lets go of the key
        segments, _ = whisper.transcribe(
            audio, language="en", vad_filter=True, beam_size=s.voice.stt.beam_size
        )
        text = " ".join(x.text.strip() for x in segments)
        t_stt = time.perf_counter()
        chunker = SentenceChunker()
        first = None
        async for ev in provider.stream_chat(
            [{"role": "user", "content": text}], cancel=asyncio.Event()
        ):
            if isinstance(ev, TextDelta):
                ready = chunker.feed(ev.text)
                if ready:
                    first = ready[0]
                    break
        first = first or (chunker.flush() or [""])[0]
        t_llm = time.perf_counter()
        kokoro.create(first, voice=s.voice.tts.voice, speed=s.voice.tts.speed, lang="en-gb")
        t_tts = time.perf_counter()
        return t_stt - t0, t_llm - t_stt, t_tts - t_llm, t_tts - t0

    async def run() -> None:
        await provider.warmup()
        for p in E2E_PROMPTS:  # first pass warms STT, the brain's cache and TTS
            await one(p)
        rows = [await one(p) for p in E2E_PROMPTS]
        for p, (a, b, c, d) in zip(E2E_PROMPTS, rows, strict=True):
            print(
                f"  stt {a * 1000:5.0f} ms  brain {b * 1000:5.0f} ms  tts {c * 1000:5.0f} ms"
                f"  -> first audio {d * 1000:5.0f} ms   {p}"
            )
        med = [statistics.median(r[i] for r in rows) * 1000 for i in range(4)]
        print(
            f"median: stt {med[0]:.0f} ms, brain {med[1]:.0f} ms, tts {med[2]:.0f} ms, "
            f"release-to-first-audio {med[3]:.0f} ms ({model_tag}, STT on {device}/{compute})"
        )

    print(f"\n=== release-to-first-audio: {model_tag}, STT on {device} ===")
    asyncio.run(run())
    print("nvidia-smi:\n" + smi())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mic", action="store_true")
    ap.add_argument("--no-play", action="store_true")
    ap.add_argument("--device", default="both", choices=["cuda", "cpu", "both"])
    ap.add_argument("--e2e", metavar="MODEL", help="measure release-to-first-audio for MODEL")
    args = ap.parse_args()
    if args.e2e:
        register_cuda_wheels()
        for device in ("cuda", "cpu") if args.device == "both" else (args.device,):
            e2e(args.e2e, device)
        return 0
    print(f"python {sys.version.split()[0]}")
    added = register_cuda_wheels()
    print("CUDA wheel dirs registered:", added or "none (voice-gpu extra not installed)")
    ensure_qwen_loaded()
    print("nvidia-smi with qwen3:8b loaded:\n" + smi())

    samples, sr = tts(play=not args.no_play)
    if args.mic:
        audio = record(5.0)
    else:
        import numpy as np

        # resample 24 kHz -> 16 kHz by linear interpolation (spike only)
        n = int(samples.size * 16000 / sr)
        audio = np.interp(
            np.linspace(0, samples.size - 1, n), np.arange(samples.size), samples
        ).astype("float32")
        print(f"\nSTT input: Kokoro audio of {SENTENCE!r}")
    if args.device in ("cuda", "both"):
        stt(audio, "cuda", "float16")
    if args.device in ("cpu", "both"):
        stt(audio, "cpu", "int8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
