# Project Status

_Last updated: 2026-12-17_

## Current phase
Phase 1: working foundation, **verified live on local Ollama** (`qwen3:8b`, ADR-0005) on branch `feat/phase1-foundation` (not merged, not pushed). The Claude provider stays in the code as an optional extra: implemented, not verified live, not used by default.

## Done (verified)
- Phase 0: laptop environment audit (2026-12-17), see `docs/ENVIRONMENT_AUDIT.md`; architecture, security model, roadmap, ADR-0001..0005 reviewed.
- Phase 1b live checks (2026-12-17), with Ollama 0.40.4 + `qwen3:8b` on an RTX 4060 Laptop GPU:
  - 83 backend tests pass without the `claude` extra (4 skipped: 3 live, 1 Claude module); the 12 Claude tests pass with `uv sync --extra claude`. ruff, tsc, 8 Vitest tests and the build are clean.
  - Live tests: streamed "ready." at 21–45 tok/s; Stop closed the stream in ~1 ms and a follow-up replied in 0.11 s. The Claude live test is skipped.
  - In the UI, "Good evening, JARVIS" streamed a real reply (reactor thinking → speaking → idle), and the header shows `qwen3:8b | 45.0 tok/s` with no "$".
  - Stop during "Explain TCP congestion control in detail" went idle in 30 ms with no further text, and the session kept working (follow-up in 1.2 s).
  - Banners: Ollama unreachable → "Ollama isn't running…" (the Bridge stays up); `llm.model = "does-not-exist"` in `jarvis.local.toml` → "…Run: ollama pull does-not-exist".
  - `start-dev.ps1` exits 1 with "Start the Ollama app" when Ollama is down; the Bridge refuses a non-loopback `host` or `llm.base_url` (exit 2).
  - Audit lines carry token counts and tokens/s, never content. GPU: 95% utilisation, 5.5 GB VRAM while streaming.
- Phase 1 offline checks (2026-12-17): 59 backend tests and 6 frontend tests pass; ruff, tsc and the build are clean; `start-dev.ps1` launches both services; `/ws` rejects a missing or wrong token (4401) and a foreign origin (4403); the Bridge refuses `host = 0.0.0.0`; with no credential the UI shows a clear error; the audit log has no message content; the token is redacted from the access log.

## Decisions since Phase 0
- ADR-0005: local Ollama (`qwen3:8b`) is the Phase 1 brain; no API key or cost.

## Next step
Review `feat/phase1-foundation` and decide whether to push it and merge it to main. Then Phase 2 (voice) per ROADMAP.

## Blockers / needs from you
- Your review of the branch, and approval to push and merge it.
- Optional: quit the Ollama app once and reload the UI to see the "Ollama isn't running" banner with the real app stopped. It was verified with an unreachable loopback port, which is the same code path.
- Note: bare `python` resolves to 3.11; JARVIS runs through `uv` (pinned to 3.13 in `.python-version`).

## Known issues
- (Claude only) A cancelled request's tokens are billed by the API but not counted in today's cost.
- qwen3:8b can state wrong facts confidently; the system prompt asks it to flag uncertainty, but nothing checks this.
- Transcripts live only in the Bridge's memory, and the UI has no endpoint to reload them: reloading the page shows the session list but empty transcripts.
- On Windows, asyncio logs a harmless `ConnectionResetError` traceback when a browser drops a WebSocket abruptly.

## GitHub status
- Private repo `Uncharted1804/JARVIS`, `main` has Phase 0 and ADR-0005. `feat/phase1-foundation` is local only.
