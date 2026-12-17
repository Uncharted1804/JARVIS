# ADR-0006: Local voice: Whisper on the GPU, Kokoro on the CPU, explicit model download

Status: accepted (Phase 2a, 2026-12-17)

## Context
Phase 2a adds push-to-talk voice: speech to text, the existing chat pipeline, and
text to speech, all on the laptop (Ryzen, 16 logical CPUs; RTX 4060 Laptop, 8 GB;
Windows 11; Python 3.13). qwen3:8b already takes ~5.2 GB of VRAM, leaving ~2.5 GB.
Constraints: no PyTorch, no audio leaving the laptop, no audio on disk, no silent
downloads.

A spike (`scripts/voice_spike.py`) measured each option on this laptop with
qwen3:8b loaded.

## Decision

### Speech to text: faster-whisper `small`, `device=auto`
- **GPU, float16** when the CUDA 12 cuBLAS and cuDNN 9 DLLs can be loaded;
  otherwise **CPU int8** with a warning in the log (`device = "auto"`).
  `device = "cuda"` makes a missing GPU library an error instead.
- The ctranslate2 Windows wheel bundles cuDNN but not cuBLAS. Without cuBLAS the
  model *loads* and then fails on the first transcription with `Library
  cublas64_12.dll is not found or cannot be loaded`, so the warm-up transcribes
  one second of silence so that the fallback happens at load time.
- cuBLAS comes from either a system CUDA 12 toolkit on `PATH`, or the optional
  `voice-gpu` extra (`nvidia-cublas-cu12` < 12.9.3 on Windows, because 12.9.3 has
  no win_amd64 wheel; `nvidia-cudnn-cu12` 9.x; ~2 GB). The Bridge adds the wheel
  `bin` folders with `os.add_dll_directory` and `PATH`. Verified working with the
  toolkit removed from `PATH`.
- Measured: load 1.2–1.7 s; 0.26–0.35 s warm for 3.8–4.7 s of speech (up to
  0.6 s for the first requests after startup). CPU int8: 2.5–2.7 s. VRAM
  +~0.76 GB → 5.9–6.2 GB of 8.2 GB with qwen3:8b.
- `small` rather than `medium`: `small` transcribed the test phrases exactly at
  a quarter of the latency. `medium` (~1.5 GB) still fits if accuracy on the
  user's voice needs it: `[voice.stt] model = "medium"`.

### Text to speech: kokoro-onnx on the CPU, full-precision model
- `kokoro-v1.0.onnx` (fp32, 326 MB): RTF ~0.37. The int8 model was **~10×
  slower** (RTF ~4) on this CPU, so it is not used.
- ONNX Runtime with `intra_op_num_threads` = half the logical CPUs (8) and
  spinning off: the same RTF as the default (all cores), but it no longer
  starves the audio callback and the Bridge. `[voice.tts] cpu_threads` overrides
  it.
- The GPU is kept for the LLM and STT. `onnxruntime-gpu` would add another CUDA
  stack and compete for VRAM. Not needed at RTF 0.37.
- Default voice `bm_george` (British English, `en-gb`); 54 voices, 8 British.
- Speech is chunked into sentences while the reply streams. The first chunk may
  end at a clause (≥ 3 words, or before but/so/because… after 40 characters)
  because Kokoro synthesises a whole chunk before
  any of it plays. Code blocks are replaced by "I've put the code on screen."

### Model files: explicit, pinned, verified
- `models/` (git-ignored). `scripts/fetch-voice-models.ps1` →
  `python -m jarvis.voice.models fetch` downloads from:
  - Whisper: `huggingface.co/Systran/faster-whisper-<size>` at a pinned
    revision, verified with the LFS SHA-256 (`model.bin`) or git blob SHA-1
    (small files) published by the Hub API.
  - Kokoro: GitHub release `thewh1teagle/kokoro-onnx` `model-files-v1.1`,
    verified with the SHA-256 digests published on the release.
- HTTPS only, written as `.part`, hashed, then renamed; a mismatch leaves
  nothing behind.
- The Bridge **never downloads**: missing files give `voice_models_missing` with
  the command to run. Loading uses local paths, so `HF_HUB_OFFLINE=1` (set on
  this machine) is irrelevant.

### Audio I/O: sounddevice (PortAudio)
- Windows wheels bundle PortAudio. The mic stream is opened only between
  `ptt_start` and `ptt_stop` or the `max_record_s` timeout; nothing is written
  to disk.
- PortAudio's first initialisation takes ~0.75 s here (69 endpoints, mostly
  remembered Bluetooth devices), so the Bridge does it at startup. The output
  stream is opened when a spoken reply begins (~70 ms), before synthesis loads
  the CPU.
- A device delivering exact digital silence (peak < 1e-4) is reported as muted
  rather than "Didn't catch that". The laptop's built-in array mic did this
  during the spike, even though Windows privacy settings allowed it.

## Consequences
- Dependencies: `faster-whisper`, `kokoro-onnx`, `sounddevice` (and what they
  pull in: ctranslate2, onnxruntime, espeakng-loader, phonemizer, numpy). No
  PyTorch. GPU libraries are opt-in via `uv sync --extra voice-gpu`;
  `start-dev.ps1` now syncs with `--inexact` so the extra is not removed.
- `requires-python` is `>=3.12,<3.14` because kokoro-onnx declares `<3.14`.
- ~800 MB of model files on disk (Whisper small 484 MB, Kokoro 326 + 28 MB).
- Release to first audio is ~0.95 s warm (follow-up, 2026-12-17: was ~1.5 s);
  Kokoro on the first clause is now the largest share (~0.54 s). Speech speed
  defaults to 1.15 (same RTF; ~8% less audio to synthesise). A laptop GPU
  clocks down while the user speaks, so a small encoder pass runs each second
  while the mic is open (`voice.stt.keep_gpu_warm`).
