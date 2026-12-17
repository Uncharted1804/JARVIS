# Project Status

_Last updated: 2026-12-17_

## Current phase
Phase 0: environment audit and architecture.

## Done (verified)
- Laptop environment audit (2026-12-17), see `docs/ENVIRONMENT_AUDIT.md`.

## Done (drafted, not verified)
- Architecture, security model, roadmap, integration registry, suggestions backlog, ADR-0001..0004.

## Next step
Resolve the blockers below, then start Phase 1.

## Blockers / needs from you
- Claude Console account + credential for the JARVIS runtime (`ANTHROPIC_API_KEY` not set, `ant` CLI not installed).
- Install `uv` (https://docs.astral.sh/uv/getting-started/installation/).
- Note: bare `python` resolves to 3.11; Phase 1 must use uv / `py -3.13`, not bare `python`.

## Known issues
- None.

## GitHub status
- Private repo `Uncharted1804/JARVIS`, `main` has the Phase 0 docs commit.
