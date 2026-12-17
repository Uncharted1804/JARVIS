# Changelog
Format: Keep a Changelog. Versions follow SemVer once code exists.

## [Unreleased]
### Added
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
- `anthropic` moved to the optional extra `claude` and is imported lazily; the Claude provider is dormant (implemented, not verified live, not used by default). Cost meter and daily cap apply only to it.
- Config: `model`/`effort`/`max_tokens` moved into the `[llm]` table; `jarvis.credcheck` replaced by `jarvis.envcheck`.
- System prompt: JARVIS is a local model, may be wrong, and should flag uncertainty.

### Added (Phase 1 first build)
- Tests: fake-provider unit and WebSocket tests, SDK mock-transport tests, an opt-in live test, and Vitest reducer tests.
