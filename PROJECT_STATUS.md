# Project Status

_Last updated: 2026-12-17_

## Current phase
Phase 2a, the push-to-talk voice loop, is **built and verified on this laptop**, on
branch `feat/phase2a-voice-loop` (local only: not pushed, not merged). It still
needs one check only you can do: your own voice through a working microphone (see
"Needs from you").

## Done (verified)
- Phase 0: environment audit, architecture, security model, roadmap, ADR-0001..0005.
- Phase 1 (PR #1, merged): FastAPI Bridge + React Face + local Ollama `qwen3:8b`
  streaming chat, sessions, Stop, health banners, audit log.
- Phase 2a (2026-12-17), with qwen3:8b on an RTX 4060 Laptop GPU:
  - Spike: Whisper `small` loads on the GPU in 1.2–1.7 s and transcribes 3.8–4.7 s
    of speech in 0.26–0.6 s (CPU int8: ~2.6 s). Kokoro on the CPU: RTF ~0.38,
    54 voices. VRAM: qwen3:8b + Whisper = 5.9–6.2 GB of 8.2 GB.
  - Full loop in the UI (a recorded phrase fed in as the mic, because this laptop's
    built-in mic is muted): "Good evening Jarvis. Please set a timer for ten
    minutes." transcribed exactly; the reply streamed and was spoken.
    Release to first audio: 1.53–1.58 s, and speech started ~0.7 s before the
    text reply finished.
  - With the real speaker and mic: Space-hold and mouse-hold both start
    listening; Space while typing types a space; Esc stopped speech in 26 ms (9–12
    ms in the live test) while the text kept streaming; the session stayed usable;
    Text mode stayed silent; a tap showed "Didn't catch that" and sent no chat; the
    muted mic produced a clear banner.
  - Models missing (empty `models` folder): banner with the fetch command, no
    crash, nothing downloaded.
  - Audit: `voice.transcribed`/`voice.spoken` carry counts and timings only; no
    transcript text in the log; no audio files written.
  - 120 backend tests (8 skipped: live), ruff clean; 6 live tests pass (Ollama,
    STT, TTS, speaker, mic); 16 Vitest tests, tsc and the build clean.

## Decisions since Phase 1
- ADR-0006: Whisper `small` on the GPU (CPU fallback), Kokoro on the CPU with
  the full-precision model, models fetched only by an explicit, hash-checked script.

## Next step
Review `feat/phase2a-voice-loop`; test it with your own voice; then approve push
and merge. After that: Phase 2b (wake word, barge-in, global hotkey).

## Needs from you
- **Your voice:** the built-in "Microphone Array (AMD Audio Dev…)" records pure
  digital silence (likely the mic mute key or Settings → System → Sound → Input).
  Unmute it, or plug in a headset mic and set `[voice] input_device`, then try 3–4
  phrases so transcription accuracy on your voice can be judged.
- **Blocked-mic banner:** turn off "Let desktop apps access your microphone",
  press the mic button, check the banner, then turn it back on. Not done for you,
  because it changes your Windows settings. It is covered by a unit test.
- Approval to push and merge the branch.

## Known issues
- (Claude only) A cancelled request's tokens are billed by the API but not counted in today's cost.
- qwen3:8b can state wrong facts confidently, and claims actions it cannot take
  (it said "I'll set a timer" before saying it can't). Tools arrive in Phase 3.
- Transcripts live only in the Bridge's memory: reloading the page shows the
  session list but empty transcripts.
- On Windows, asyncio logs a harmless `ConnectionResetError` traceback when a browser drops a WebSocket abruptly.
- sounddevice 0.5.6 emits a NumPy 2.5 `DeprecationWarning` ("Setting the shape on
  a NumPy array"); harmless, upstream.
- `HF_HUB_OFFLINE=1` is set in your user environment; JARVIS doesn't need the HF
  cache, but other tools that download from Hugging Face will fail while it's set.
- Bare `python` resolves to 3.11; JARVIS runs through `uv` (3.13).

## GitHub status
- Private repo `Uncharted1804/JARVIS`; `main` has Phases 0–1.
  `feat/phase2a-voice-loop` is local only.
