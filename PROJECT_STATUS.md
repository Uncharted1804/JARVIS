# Project Status

_Last updated: 2026-12-17_

## Current phase
Phase 1: working foundation. Bridge and Face built on branch `feat/phase1-foundation` (not merged, not pushed) with a Claude provider; ADR-0005 makes local Ollama the default brain, so the Ollama provider is being added (Phase 1b).

## Done (verified)
- Phase 0: laptop environment audit (2026-12-17), see `docs/ENVIRONMENT_AUDIT.md`; architecture, security model, roadmap, ADR-0001..0005 reviewed.
- Phase 1 offline checks (2026-12-17): 59 backend tests and 6 frontend tests pass; ruff, tsc and the build are clean; `start-dev.ps1` launches both services; `/ws` rejects a missing or wrong token (4401) and a foreign origin (4403); the Bridge refuses `host = 0.0.0.0`; with no credential the UI shows a clear error; the audit log has no message content; the token is redacted from the access log.

## Decisions since Phase 0
- ADR-0005: local Ollama (`qwen3:8b`) is the Phase 1 brain; no API key or cost.

## Next step
Run `prompts/PHASE1B_SWITCH_TO_OLLAMA_PROMPT.md`: add the Ollama provider (ADR-0005) and verify Phase 1 live against local `qwen3:8b`. Then review and merge `feat/phase1-foundation`.

## Blockers / needs from you
- Start Ollama and `ollama pull qwen3:8b`.
- Note: bare `python` resolves to 3.11; JARVIS runs through `uv` (pinned to 3.13 in `.python-version`).

## Known issues
- A cancelled request's tokens are billed by the API but not counted in today's cost (no usage is returned for a cancelled stream).
- Transcripts live only in the Bridge's memory, and the UI has no endpoint to reload them: reloading the page shows the session list but empty transcripts.
- On Windows, asyncio logs a harmless `ConnectionResetError` traceback when a browser drops a WebSocket abruptly.

## GitHub status
- Private repo `Uncharted1804/JARVIS`, `main` has Phase 0 and ADR-0005. `feat/phase1-foundation` is local only.
