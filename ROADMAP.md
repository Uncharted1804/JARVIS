# JARVIS Roadmap

One verified milestone at a time. A phase is done only when its acceptance
test has been run and the evidence reviewed.

| Phase | Goal | Acceptance | Status |
|---|---|---|---|
| 0 | Environment audit, architecture, docs | Audit report reviewed; stack confirmed; repo bootstrapped | **Done** (2026-12-17) |
| 1 | Working foundation: Python Bridge, React shell, local LLM (Ollama) streaming text chat, sessions, health, start script | Launch locally, send text, receive a real streamed reply from the local model; cancel works; tests pass | **Done** (2026-12-17, PR #1) |
| 2a | Voice loop: push-to-talk (button + in-page hotkey), local STT (faster-whisper), local TTS (Kokoro), stop speaking, voice/text mode | Hold to talk, hear the reply, stop it | **Done** (2026-12-17, PRs #2, #3) |
| 2b | Wake word "Hey JARVIS", VAD barge-in while speaking, global hotkey outside the page, always-on privacy indicator, streaming STT if latency needs it | Say the wake word, speak, interrupt mid-reply | **Built, in review** (branch `feat/phase2b-wake-word`); on your voice: recall 7–8/10, 0 false triggers, UI checks pass; shipped at threshold 0.5 (ADR-0007). Streaming STT not needed |
| 3 | Controlled computer operation + permission engine + approval UI + audit log | A safe multi-step task completes and is verified; an L2 action blocks until approved. Stretch scenario (S17): from idle, "Hey JARVIS, decline this WhatsApp call and message them '…'" with confirm-before-send | Not started |
| 4 | Memory (SQLite, FTS5; vectors only if justified), inspect/edit/delete | Retrieve a saved preference across sessions | Not started |
| 5 | MCP framework, capability registry, GitHub, research, Google Workspace | Detect a missing integration, guide setup, verify it | Not started |
| 6 | Task engine + orchestrator (specialist agents only where justified) | Multi-step task across several tools with persistence and recovery | Not started |
| 7 | Scheduler, notifications, briefings | A recurring task runs, records, notifies | Not started |
| 8 | Polish, reliability, backups, remote access (after security review) | Reliable daily use | Not started |

## Changes from the master prompt
- **Permission engine moved earlier, into Phase 3 as a prerequisite**, not a
  later add-on: no tool that writes or executes ships without it.
- **Audit log starts in Phase 1** (chat events only), so the format is stable
  before tools exist.
- **Local-first brain (ADR-0005)**: Phase 1 runs on Ollama at zero cost; a
  paid provider is reconsidered in Phase 3 if tool-use reliability requires it.
- **Token/speed meter in Phase 1** (dollars once a paid provider exists).
- Directory structure is created per phase as subpackages of `backend/jarvis/`.
