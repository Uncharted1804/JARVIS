# Project Status

_Last updated: 2026-12-17_

## Current phase
Phase 1: working foundation. Code complete on branch `feat/phase1-foundation` (not merged, not pushed); live verification blocked on a Claude credential.

## Done (verified)
- Laptop environment audit (2026-12-17), see `docs/ENVIRONMENT_AUDIT.md`.
- Phase 1 offline checks (2026-12-17): 59 backend tests and 6 frontend tests pass; ruff, tsc and the build are clean; `start-dev.ps1` launches both services; `/ws` rejects a missing or wrong token (4401) and a foreign origin (4403); the Bridge refuses `host = 0.0.0.0`; with no credential the UI shows a clear error; the audit log has no message content; the token is redacted from the access log.

## Done (drafted, not verified)
- Architecture, security model, roadmap, integration registry, suggestions backlog, ADR-0001..0004.

## Next step
Set up a Claude credential, then run the live acceptance checks: the live test (`JARVIS_LIVE_TESTS=1`), a streamed reply in the UI, and Stop during a long answer. Then review and merge `feat/phase1-foundation`.

## Blockers / needs from you
- Claude Console account + credential for the JARVIS runtime (`ANTHROPIC_API_KEY` not set, `ant` CLI not installed).
- Note: bare `python` resolves to 3.11; JARVIS runs through `uv` (pinned to 3.13 in `.python-version`).

## Known issues
- A cancelled request's tokens are billed by the API but not counted in today's cost (no usage is returned for a cancelled stream).
- Transcripts live only in the Bridge's memory, and the UI has no endpoint to reload them: reloading the page shows the session list but empty transcripts.
- On Windows, asyncio logs a harmless `ConnectionResetError` traceback when a browser drops a WebSocket abruptly.

## GitHub status
- Private repo `Uncharted1804/JARVIS`, `main` has the Phase 0 docs and audit commits. `feat/phase1-foundation` is local only.
