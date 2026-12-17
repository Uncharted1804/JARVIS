# Changelog
Format: Keep a Changelog. Versions follow SemVer once code exists.

## [Unreleased]
### Added
- Phase 2b hands-free (ADR-0007):
  - "Hey JARVIS" wake word: openWakeWord `hey_jarvis`, ONNX on the CPU, on its own thread.
  - After the wake word, a soft chime and listening until ~0.7 s of silence (Silero VAD, max 15 s).
  - Off by default. Switched by the Face, Ctrl+Alt+M or `voice.wake.enabled`.
- Voice barge-in: "Hey JARVIS" while JARVIS speaks stops the audio (~30 ms), cancels the reply and takes the new question. Self-trigger guards:
  - a higher threshold while speaking;
  - detections ignored for 300 ms after each spoken chunk starts;
  - detections ignored while JARVIS says its own name.
- System-wide hotkeys (pynput, no admin): hold Ctrl+Alt+J to talk, Ctrl+Alt+K to stop, Ctrl+Alt+M to toggle listening. Configurable in `[voice.hotkeys]`.
- Privacy:
  - one shared mic stream, open only while listening is on and a Face is connected;
  - a ≤ 2 s in-memory ring buffer; no audio on disk or in logs;
  - a red "Mic on · Listening for Hey JARVIS" header badge;
  - audit events `voice.wake_detected` (score only) and `voice.listening_toggled`.
- Protocol:
  - server → client: `voice.wake`, `voice.listening_mode`;
  - client → server: `voice.set_listening`, `session.focus`;
  - `/health` adds `voice.wake` and `voice.hotkeys`.
- Face: an always-listening switch, a Reactor flash on the wake word, a hotkey help line.
- `scripts/wake_spike.py` (recall / false triggers / self-trigger).
- The wake model files are in the pinned fetch manifest.
- Persona style examples for messaging and calls.
- Tests: 29 wake/hotkey/barge-in tests with fakes, and 3 live wake tests with Kokoro fixtures.
- Wake-word tuning tools in `scripts/wake_spike.py` (dev only, not used by the app):
  - device, host API and dBFS diagnostics;
  - opt-in clip capture (`recall --save-clips`, `negatives`, `kokoro-negatives`, `purge`) to `%LOCALAPPDATA%\JARVIS\wake_clips`;
  - an offline threshold `sweep`, and a held-out custom-verifier sweep (`sweep --verifier`).
  - Result: shipped at threshold 0.5 with no verifier (ADR-0007, "Tuning results").
- `.gitignore` refuses `*.wav` (except test fixtures) and `*.pkl`.
- Phase 2a voice loop (ADR-0006): push-to-talk in the Face (hold the mic button, or hold Space outside the text box), local speech-to-text with faster-whisper `small` (GPU float16, CPU int8 fallback), the transcript sent through the normal chat pipeline, and replies spoken sentence by sentence with Kokoro (`bm_george`) while they stream. "Stop speaking" button and Esc; `chat.cancel` also stops speech.
- Voice/text mode toggle (persisted); the reactor gains `listening` (follows the mic level) and `transcribing`, and speaking follows the playback level.
- Protocol: `voice.ptt_start/ptt_stop/stop_speaking/mode` from the client; `voice.transcript/speaking/level/error` and the `listening`/`transcribing` states from the Bridge; `/health` gains `voice`.
- Banners for missing voice models (with the fetch command), a blocked microphone (Windows privacy settings) and a muted one (digital silence); "Didn't catch that" for silence or a tap.
- `scripts/fetch-voice-models.ps1` (`python -m jarvis.voice.models fetch|verify|status`): pinned official URLs and published hashes. The Bridge never downloads.
- Audit events `voice.listen`, `voice.transcribed`, `voice.spoken`, `voice.stopped` (counts and timings, no text).
- Optional `voice-gpu` extra (cuBLAS/cuDNN wheels); `check-env.ps1` reports voice models, GPU libraries and audio devices; `scripts/voice_spike.py`.
- Tests: 37 fake-device voice tests, live STT/TTS/speaker/mic tests (`JARVIS_LIVE_TESTS=1`, `JARVIS_VOICE_LIVE=1`) with a Kokoro-generated WAV fixture, and 8 Vitest voice reducer tests.
- Phase 1b: `OllamaProvider` (local `qwen3:8b` via the `ollama` library) is the default brain; provider chosen by `llm.provider` (`ollama` | `claude`) through a small factory; `llm.base_url` must be loopback.
- `/health` reports `llm: {provider, model, reachable, model_present}`; the UI shows "Ollama isn't running" and "ollama pull" banners and polls health every 15 s.
- Header shows the model and the last reply's tokens/s for Ollama (no "$"); `chat.done` carries `prompt_tokens`, `output_tokens`, `tokens_per_s`, `done_reason`.
- `scripts/start-dev.ps1` exits early if Ollama is down; `scripts/check-env.ps1` reports Ollama reachability, whether the model is pulled, and warns on a non-loopback `OLLAMA_HOST`.
- Redaction of generic `sk-…` keys and `ghp_…` tokens; Ollama mocked-transport and live tests.
- ADR-0005: local Ollama model as Phase 1 brain; docs and Phase 1 prompt updated.
- Phase 0 documentation: README, ARCHITECTURE, ROADMAP, SECURITY, PROJECT_STATUS, INTEGRATIONS, SUGGESTIONS, ADR-0001..0004.
- Environment audit report (`docs/ENVIRONMENT_AUDIT.md`).
- Phase 1 Bridge (`backend/jarvis`): FastAPI on loopback, Claude streaming via the `anthropic` SDK with effort, a cached system prompt and server-side refusal fallback, in-memory sessions, cancellation, `/health`, a cost meter with a daily spend cap, a JSONL audit log (no content by default, secrets redacted), a per-launch token and Origin checks.
- Phase 1 Face (`frontend/`): React + TypeScript shell with an animated reactor, streaming chat, Stop, a session list, and a header showing connection, model and today's cost.
- `scripts/start-dev.ps1`, `scripts/check-env.ps1`.
### Changed
- Persona: a conversational system prompt (short, spoken-style, honest about having no tools), the owner's name from `persona.user_name`, and six style examples in `config/persona_examples.toml` sent before every chat (never trimmed; old turns are trimmed to fit `num_ctx`).
- Voice latency: release to first audio ~1.5 s → ~0.95 s (LLM warm-up with a pre-filled prompt, GPU kept clocked up while listening, Whisper without timestamps, shorter first spoken chunk); speech speed 1.15; per-reply timing in `voice.spoken`.
### Fixed
- The mic could stay open if push-to-talk was cancelled while the device was opening.
- `requires-python` is `>=3.12,<3.14` (kokoro-onnx); `start-dev.ps1` runs `uv sync --inexact` so optional extras stay installed.
- `anthropic` moved to the optional extra `claude` and is imported lazily; the Claude provider is dormant (implemented, not verified live, not used by default). Cost meter and daily cap apply only to it.
- Config: `model`/`effort`/`max_tokens` moved into the `[llm]` table; `jarvis.credcheck` replaced by `jarvis.envcheck`.
- System prompt: JARVIS is a local model, may be wrong, and should flag uncertainty.

### Added (Phase 1 first build)
- Tests: fake-provider unit and WebSocket tests, SDK mock-transport tests, an opt-in live test, and Vitest reducer tests.
