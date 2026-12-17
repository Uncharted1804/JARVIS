# Changelog
Format: Keep a Changelog. Versions follow SemVer once code exists.

## [Unreleased]
### Added
- ADR-0005: local Ollama model as Phase 1 brain; docs and Phase 1 prompt updated.
- Phase 0 documentation: README, ARCHITECTURE, ROADMAP, SECURITY, PROJECT_STATUS, INTEGRATIONS, SUGGESTIONS, ADR-0001..0004.
- Environment audit report (`docs/ENVIRONMENT_AUDIT.md`).
- Phase 1 Bridge (`backend/jarvis`): FastAPI on loopback, Claude streaming via the `anthropic` SDK with effort, a cached system prompt and server-side refusal fallback, in-memory sessions, cancellation, `/health`, a cost meter with a daily spend cap, a JSONL audit log (no content by default, secrets redacted), a per-launch token and Origin checks.
- Phase 1 Face (`frontend/`): React + TypeScript shell with an animated reactor, streaming chat, Stop, a session list, and a header showing connection, model and today's cost.
- `scripts/start-dev.ps1`, `scripts/check-env.ps1`.
- Tests: fake-provider unit and WebSocket tests, SDK mock-transport tests, an opt-in live test, and Vitest reducer tests.
