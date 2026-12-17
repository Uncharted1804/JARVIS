# JARVIS

A personal, voice-first AI operating system for a Windows 11 laptop, powered by
a local LLM (Ollama) with an optional Claude upgrade path. It understands instructions, plans, asks for approval when needed,
acts through permissioned tools, verifies results, and reports honestly.

> Status: Phase 0 done; Phase 1 (foundation) next. Nothing runs yet.
> See [PROJECT_STATUS.md](PROJECT_STATUS.md).

## Docs
- [Architecture](docs/ARCHITECTURE.md)
- [Roadmap](ROADMAP.md)
- [Security model](SECURITY.md)
- [Integration registry](docs/INTEGRATIONS.md)
- [Suggestions backlog](docs/SUGGESTIONS.md)
- [Decisions (ADRs)](docs/DECISIONS/)

## Quick start
Added in Phase 1.

## Brain and credentials
Phase 1 uses a local model through Ollama, so there is no API key and no
cost. If a Claude provider is added later it needs a Claude Console API
account (a claude.ai subscription does not cover it). Never commit keys; see
[SECURITY.md](SECURITY.md).
