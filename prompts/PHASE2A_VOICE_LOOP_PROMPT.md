# Phase 2a — Voice loop: push-to-talk, local STT, local TTS, stop (paste into Claude Code)

**Scope split:** Phase 2 is split in two reviewable milestones.
- **2a (this prompt):** push-to-talk (UI button + in-page hotkey) → local
  speech-to-text → existing chat → local text-to-speech, with Stop
  speaking, voice/text mode toggle, and reactor states. No always-on mic.
- **2b (later):** "Hey JARVIS" wake word, barge-in while speaking, global
  hotkey, privacy indicator for always-on listening.

**Before running** (normal PowerShell):
```powershell
cd "$([Environment]::GetFolderPath('Desktop'))\JARVIS"
git checkout main
git pull
claude
```
Make sure Ollama is running. Downloads in this phase: faster-whisper
`small` (~0.5 GB), Kokoro model + voices (~0.4 GB), and possibly NVIDIA
CUDA 12 runtime wheels (cuBLAS + cuDNN, ~1–1.5 GB). Wired or fast Wi-Fi
helps.

---

You are the lead developer on JARVIS (Windows 11 laptop, see
`docs/ENVIRONMENT_AUDIT.md`). Phase 1 is merged on `main`: FastAPI Bridge,
React Face, local `qwen3:8b` via Ollama, WS protocol v1, audit log. Implement
**Phase 2a: the voice loop** — I press and hold a button (or a key), speak,
JARVIS transcribes locally, answers through the existing chat pipeline, and
speaks the answer locally. I can stop it speaking at any time.

## 0. Before writing code
1. Read `README.md`, `ROADMAP.md`, `PROJECT_STATUS.md`, `SECURITY.md`,
   `docs/ARCHITECTURE.md` (§6 Voice), `docs/ENVIRONMENT_AUDIT.md` (§2 Voice
   feasibility), ADRs 0002–0005, and the existing `backend/jarvis/app.py`,
   `brain/`, `frontend/src/useBridge.ts`, `reducer.ts`, `Reactor.tsx`.
2. `git status` clean; create branch `feat/phase2a-voice-loop` from `main`.
3. Check current official docs/READMEs before writing calls; do not guess:
   - faster-whisper (SYSTRAN/faster-whisper): `WhisperModel`, `device`,
     `compute_type`, `vad_filter`, `language`, GPU requirements (CUDA 12
     cuBLAS + cuDNN 9) and Windows notes.
   - kokoro-onnx (thewh1teagle/kokoro-onnx): model/voices file names and
     official download URLs (GitHub release assets), `Kokoro(...)`,
     `create(...)` / streaming API if any, sample rate, phonemizer/espeak
     handling on Windows, available English voices.
   - sounddevice (python-sounddevice): `InputStream`/`OutputStream`,
     `sd.stop()`, device selection, WASAPI on Windows.

## 1. Spike first (report before building the full feature)
Write `scripts/voice_spike.py` (run with `uv run`) and run it. Report:
1. **STT on GPU:** load faster-whisper `small` with `device="cuda"`,
   `compute_type="float16"`; transcribe a 5-second recording from the
   default mic. If CUDA libs are missing, try the official route for Windows:
   the `nvidia-cublas-cu12` and `nvidia-cudnn-cu12` pip wheels (they publish
   `win_amd64` wheels) added as a **`voice-gpu` optional extra**, with their
   `bin` directories registered via `os.add_dll_directory` at startup. If
   GPU still fails, report the exact error and fall back to `device="cpu"`,
   `compute_type="int8"`. Record load time, transcription time, and VRAM
   while `qwen3:8b` is also loaded (`nvidia-smi`). Budget: STT must fit in
   the ~2.5 GB left next to `qwen3:8b`.
2. **TTS:** synthesize one sentence with kokoro-onnx on CPU
   (`onnxruntime`, not GPU — keep VRAM for the LLM and STT), play it through
   the default output with sounddevice. Record time-to-first-audio and real-
   time factor. Try a British voice if available (e.g. a `bf_*`/`bm_*`
   voice) and report which voices exist.
3. Python 3.13 compatibility of every new package (wheels exist? any build
   from source?). If something has no 3.13 wheel, stop and report.
Show me the spike results, then continue with the build using the
configuration that worked. Model files go in `models/` (already
git-ignored); never commit them.

## 2. Backend
- New subpackage `backend/jarvis/voice/`:
  - `audio_io.py` — mic capture (16 kHz mono float32) into a bounded buffer
    while push-to-talk is active; max recording length (config, default
    30 s); playback via sounddevice with an immediate `stop()`. Device names
    configurable; default devices otherwise.
  - `stt.py` — `SpeechToText` protocol + `FasterWhisperSTT`. Lazy-load model
    on first use (and optionally warm up at startup via config). Runs in a
    worker thread (`asyncio.to_thread`) so the event loop never blocks.
    `vad_filter=True`, language config (`en` default; `auto` allowed).
    Return text + timing. Empty/near-silent audio → no chat request, UI
    message "Didn't catch that".
  - `tts.py` — `TextToSpeech` protocol + `KokoroTTS`. Sentence-chunked
    synthesis so speech starts after the first sentence of the LLM reply
    arrives, not after the whole reply. A cancellable playback queue: Stop
    clears the queue and stops audio within ~200 ms. Strip markdown/code
    fences before speaking; skip speaking code blocks (say "I've put the code
    on screen" instead).
  - `models.py` — downloads model files only from the official URLs you
    verified, to `models/`, with SHA-256 verification where the source
    publishes hashes (otherwise record the hash on first download and verify
    against that afterwards). A `scripts/fetch-voice-models.ps1` triggers
    this explicitly; the Bridge never downloads silently at runtime — if
    files are missing it reports `voice_models_missing` with the command to
    run.
- Config (`config/jarvis.toml`): `voice.enabled`, `voice.stt.model`
  (`small`), `voice.stt.device` (`cuda`/`cpu`/`auto`), `voice.stt.compute_type`,
  `voice.stt.language`, `voice.tts.voice`, `voice.tts.speed`,
  `voice.max_record_s`, input/output device names.
- Protocol (keep `"v": 1`, add message types, document them in
  ARCHITECTURE §4):
  - client → server: `voice.ptt_start {session_id}`, `voice.ptt_stop
    {session_id}`, `voice.stop_speaking`, `voice.mode {mode: "voice"|"text"}`.
  - server → client: `state` gains `listening` and `transcribing`;
    `voice.transcript {session_id, text, stt_ms}`; `voice.speaking
    {active: bool}`; `voice.level {rms}` at ≤15 Hz while listening/speaking
    (for the reactor); `voice.error {code, message}` with codes
    `mic_unavailable`, `stt_failed`, `voice_models_missing`, `tts_failed`.
  - Flow: ptt_start → `listening`; ptt_stop → `transcribing` →
    `voice.transcript` → existing chat flow (`thinking` → `speaking`, with
    chat.delta text on screen AND audio) → `idle`. In text mode, replies are
    not spoken.
  - Existing `chat.cancel` must also stop speech. `voice.stop_speaking`
    stops audio only (the text reply can keep streaming).
- `/health` adds `voice: {enabled, stt: {model, device, loaded}, tts:
  {voice, loaded}, models_present}`.
- Audit log: `voice.transcribed` (chars, stt_ms, no text), `voice.spoken`
  (chars, duration), `voice.stopped`. **Never write audio to disk** and
  never log transcript text unless `audit.log_content=true`.
- Privacy: the mic is opened only between ptt_start and ptt_stop (or the
  max-length timeout). No always-on capture in 2a.

## 3. Frontend
- Big mic button: press-and-hold to talk (pointer events; release or leaving
  the button ends capture). Hotkey: hold **Space** when focus is not in the
  text input (in-page only; global hotkey is Phase 2b). Visible "Listening"
  state and recording timer.
- "Stop speaking" button visible while speaking; **Esc** also stops.
- Voice/text mode toggle in the header; persisted in localStorage.
- Reactor: new `listening` (pulse that follows `voice.level`) and
  `transcribing` states; `speaking` follows `voice.level` while audio plays.
- Show the transcript as the user message in the chat.
- Clear banners for `voice_models_missing` (with the fetch command) and
  `mic_unavailable` (check Windows Settings → Privacy & security →
  Microphone → "Let desktop apps access your microphone").

## 4. Dependencies
Only what's needed: `faster-whisper`, `kokoro-onnx`, `sounddevice`,
`soundfile` (only if needed), `numpy` (likely transitive). GPU CUDA wheels
only in the optional `voice-gpu` extra. Justify anything else. Do not add
PyTorch.

## 5. Tests
- Unit (no mic, no models, no GPU): fake STT/TTS/audio implementations.
  PTT state machine (start/stop/timeout, double start, stop without start);
  empty audio → no chat request; transcript → chat flow; sentence chunking
  and markdown/code stripping; Stop clears queue and emits
  `voice.speaking false`; `chat.cancel` stops speech; text mode doesn't
  speak; audit has no transcript text; `/health` voice shape; model-missing
  error path; protocol validation for new messages.
- Live (`@pytest.mark.live` + `JARVIS_LIVE_TESTS=1`, plus
  `JARVIS_VOICE_LIVE=1` for anything that uses the real mic/speaker):
  STT on a bundled short WAV fixture you generate with Kokoro (TTS → STT
  round trip: transcript must contain the key words); TTS
  time-to-first-audio measured.
- Frontend: reducer tests for new states/messages; `tsc`, build, Vitest.
- ruff clean.

## 6. Docs
README (voice setup: fetch models, GPU extra, mic privacy setting, how to
use PTT), ARCHITECTURE §4 and §6 as built (including the VRAM budget you
measured), SECURITY (mic only during PTT; no audio stored), INTEGRATIONS
(faster-whisper, kokoro-onnx, sounddevice, CUDA wheels with status),
PROJECT_STATUS, CHANGELOG, ROADMAP (2a/2b split). ADR-0006 for the voice
stack choices as built (STT device decision, TTS on CPU, model download
policy).

## 7. Git
Small commits on `feat/phase2a-voice-loop`. No Claude attribution in any
commit (no `Co-Authored-By: Claude`, no "Generated with Claude Code").
Diff stat + tests + secret grep before each commit. **Do not push or merge**
until I approve.

## 8. Acceptance criteria
1. Hold the mic button, say "Good evening JARVIS, what can you do?",
   release: transcript appears, reply streams on screen and is spoken.
2. Speech starts before the full text reply has finished (sentence
   chunking works). Report time from release to first audio.
3. "Stop speaking" / Esc silences audio within ~200 ms; session stays usable.
4. Space-hold PTT works when focus is outside the text box and does not
   trigger while typing.
5. Text mode: replies are not spoken.
6. Silence / very short press → "Didn't catch that", no chat request.
7. Mic access blocked in Windows privacy settings → clear banner, no crash.
8. Models missing → banner with the fetch command, no crash, no silent
   download.
9. Audit log has no transcript text; no audio files are written anywhere.
10. All non-live tests pass; live tests pass when enabled.
11. VRAM with `qwen3:8b` + STT loaded stays under 8 GB (show `nvidia-smi`).

## 9. What to send back
1. Spike results (section 1) including any GPU/CUDA errors.
2. `git log --oneline main..HEAD`, `git diff --stat main..HEAD`.
3. Pytest output (normal + live), frontend test/build tail.
4. Measured: STT time for a ~5 s utterance, release-to-first-audio,
   stop latency, `nvidia-smi` with both models loaded.
5. A short screen recording or screenshots: listening, transcribing,
   speaking, stopped. (If you can't capture, say so.)
6. One audit line each for `voice.transcribed` and `voice.spoken`.
7. Anything not done, and why. Also tell me honestly how accurate the
   transcription was on my voice for 3–4 test phrases.
