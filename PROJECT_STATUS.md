# Project Status

_Last updated: 2026-12-18_

## Current phase
Phase 2b (hands-free: "Hey JARVIS", voice barge-in, global hotkeys, always-on
privacy controls) is **built** on branch `feat/phase2b-wake-word` (pushed; no PR).
It ships at wake threshold 0.5 with no custom verifier. On your voice, recall is
7–8/10 with 0 false triggers, and every UI check passed (ADR-0007, "Tuning
results"). Phase 2a is merged (PRs #2, #3).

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
    Release to first audio: 1.53–1.58 s at first; after the latency follow-up
    ~0.95 s warm median, ~1.2 s on the first press after startup.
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
- Phase 2b (2026-12-17), ADR-0007:
  - openWakeWord 0.6.0 on Python 3.13 (ONNX; one Linux-only dependency
    overridden). `hey_jarvis` runs at 2–4 ms per 80 ms frame, ~5% of one core.
  - Fixtures: "Hey Jarvis" scores 0.998 and the non-wake phrase 0.000. Detection
    comes 30–140 ms after the phrase ends.
  - Real Bridge, real models, fixture speech streamed in as the mic:
    - "Hey Jarvis, what's the capital of Australia?" answered "Canberra.",
      Japan → "Tokyo.". Wake → first audio 2.9–3.5 s (includes ~2 s of saying
      the question); end of speech → first audio 1.2–1.3 s.
    - Barge-in during a spoken answer: audio stopped 27–34 ms after detection;
      "stop. What time zone is India in?" was answered ("UTC+05:30").
  - Self-trigger through the laptop speakers: 1 line of 18 triggered once
    ("Evening. Jarvis here…"). An own-name gate was added for that.
  - Hotkeys: the pynput hook works unelevated with Chrome in the foreground.
  - Persona: messaging and call examples. 0/32 false promises on the standing
    probe, and 0/32 on 8 held-out messaging/call prompts.
  - 164 backend tests (12 skipped: live), ruff clean. Live tests: 7 voice
    (including 3 new wake tests). 21 Vitest tests, tsc and the build clean.
  - Your voice (2026-12-17/18), all at threshold 0.5:
    - recall 7/10 and 8/10, with 0 false triggers in 5 min and 0 self-triggers;
    - minimised browser, barge-in, the three hotkeys and the mic icon all passed.
  - Tuning (2026-12-18):
    - A threshold sweep and a held-out custom-verifier sweep found no setting
      with ≥ 9/10 recall and ≤ 0.2 false triggers/min.
    - About 20% of your attempts score near 0 on the stock model, so no gate or
      verifier can recover them. Shipped at 0.5, with no verifier.

## Decisions since Phase 1
- ADR-0006: Whisper `small` on the GPU (CPU fallback), Kokoro on the CPU with
  the full-precision model, models fetched only by an explicit, hash-checked script.
- ADR-0007: openWakeWord `hey_jarvis` (CC BY-NC-SA models), one shared mic
  stream, barge-in = stop audio then cancel, pynput hotkeys.

## Next step
Run the voice checks below, review `feat/phase2b-wake-word`, then open a PR and
merge. After that: Phase 3 (computer control + permission engine).

## Needs from you
- **Your saved voice clips:** `%LOCALAPPDATA%\JARVIS\wake_clips` holds the
  tuning recordings. Delete them when you no longer need them:
  `uv run python scripts\wake_spike.py purge`.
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
- **Wake word misses about 1 in 5 attempts** on your voice: recall is 7–8/10 at
  threshold 0.5.
  - Those attempts score close to 0 on the stock `hey_jarvis` model. Lowering
    the threshold or adding a custom verifier did not help without many false
    triggers (ADR-0007, "Tuning results").
  - Workaround: say it again, or hold Ctrl+Alt+J.
  - Fix later: a custom-trained wake model, or Porcupine (SUGGESTIONS S18).
- Hotkeys probably don't fire while an elevated (admin) window is focused
  (Windows UIPI; not verified).

## GitHub status
- Private repo `Uncharted1804/JARVIS`; `main` has Phases 0–2a.
  `feat/phase2b-wake-word` is pushed, with no PR.
