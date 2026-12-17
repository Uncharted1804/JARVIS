# Project Status

_Last updated: 2026-12-17_

## Current phase
Phase 1: working foundation (not started).

## Done (verified)
- Phase 0: laptop environment audit (2026-12-17), see `docs/ENVIRONMENT_AUDIT.md`; architecture, security model, roadmap, ADR-0001..0005 reviewed.

## Decisions since Phase 0
- ADR-0005: local Ollama (`qwen3:8b`) is the Phase 1 brain; no API key or cost.

## Next step
Run `prompts/PHASE1_FOUNDATION_PROMPT.md` in Claude Code.

## Blockers / needs from you
- Install `uv` (https://docs.astral.sh/uv/getting-started/installation/).
- Start Ollama and `ollama pull qwen3:8b`.
- Note: bare `python` resolves to 3.11; Phase 1 must use uv, not bare `python`.

## Known issues
- None.

## GitHub status
- Private repo `Uncharted1804/JARVIS`, `main` up to date with Phase 0.
