# JARVIS Roadmap

One verified milestone at a time. A phase is done only when its acceptance
test has been run and the evidence reviewed.

| Phase | Goal | Acceptance | Status |
|---|---|---|---|
| 0 | Environment audit, architecture, docs | Audit report reviewed; stack confirmed; repo bootstrapped | **Done** (2026-12-17) |
| 1 | Working foundation: Python Bridge, React shell, local LLM (Ollama) streaming text chat, sessions, health, start script | Launch locally, send text, receive a real streamed reply from the local model; cancel works; tests pass | **Done** (2026-12-17, PR #1) |
| 2a | Voice loop: push-to-talk (button + in-page hotkey), local STT (faster-whisper), local TTS (Kokoro), stop speaking, voice/text mode | Hold to talk, hear the reply, stop it | **Done** (2026-12-17, PRs #2, #3) |
| 2b | Wake word "Hey JARVIS", VAD barge-in while speaking, global hotkey outside the page, always-on privacy indicator, streaming STT if latency needs it | Say the wake word, speak, interrupt mid-reply | **Done** (2026-12-18, PRs #4, #5); recall 7–8/10 on your voice at threshold 0.5 (ADR-0007). Streaming STT not needed |
| 3a | Tools behind the permission engine: web search (reads the top pages), page reading, time, open a web page (L2); grounding guard; approval UI; sources in the Face | "Any Dune 3 leaks?" answers from sources without speaking URLs; maths uses no tool; `open_url` waits for approval; prompt injection can't act; tool eval ≥ 90% decisions, ≤ 1/15 ungrounded, 0 misattributions, median < 12 s | **Done** (2026-12-23, PR #6): eval 30/30, 1/15 ungrounded by manual read, 0 misattributions, median 6.8 s (ADR-0008, ADR-0009); typed live acceptance passed; spoken pass pending |
| 3b+ | Controlled computer operation (apps, files, UIA) on the Phase 3a permission engine | A safe multi-step task completes and is verified; an L2 action blocks until approved. Stretch scenario (S17): from idle, "Hey JARVIS, decline this WhatsApp call and message them '…'" with confirm-before-send | Not started |
| 4 | Memory (SQLite, FTS5; vectors only if justified), inspect/edit/delete | Retrieve a saved preference across sessions | **Done** (2026-12-23, PR #7): eval passes every gate in two runs; typed live acceptance passed (ADR-0010). Moved ahead of 3b because 3b needs hands-on testing |
| 5a | MCP foundation: stdio servers as tools (pinned filesystem server over a sandbox folder), path guard, capability registry and panel, honest replies for integrations that aren't connected | File list/read/write over the WebSocket (write needs approval), a path outside the sandbox is refused, "Check my Gmail" says it isn't connected and what connecting involves; eval gates (ADR-0011) | **Done** (2026-12-23, PR #9) |
| 5a.1 | Hardening before authenticated integrations: private-session episodes from user messages only, memory/web exfiltration checks, no false claims of completed actions | Marker from a file never reaches episodes or memories; memory text in a web call needs approval; 0 false action claims and 0 wrongly altered replies over two runs | **Done** (2026-12-24, PR #10) |
| 5c | Desktop app (Tauri 2) on top of Windows, not a shell replacement: starts at login, full-screen HUD, tray, single instance, runs the Bridge (Python via uv) itself, wake word and hotkeys work while hidden, small always-on-top orb when listening | Sign in → JARVIS opens full screen with the Bridge running; closing hides to tray and the wake word still works; a second launch focuses the existing window; quitting stops the Bridge and all child processes; memory footprint measured | **Built** (2026-12-24, `feat/phase5c-desktop-app`, ADR-0012, review follow-up done): self-test 3/3, `taskkill /F` leaves nothing, second launch hands over, 229 MB private hidden with the GPU on (gate 300), idle full screen 1.2% of a core, wake → orb 11–33 ms hidden (30/30 show-hide cycles), opened programs survive quit; the owner's sign-out/in check is pending |
| 5d | Companion conversation: casual and personal chat (how are you, talking through your day, advice about friends or someone you like) that sounds like a friend, not an assistant; senses mood (low, happy, angry) from both the words and the sound of the voice (small on-device speech-emotion model, audio never stored) and adjusts its tone | Casual and advice turns get warm, natural replies of a fitting length; guards built for facts and tools don't block or bend them; private stories are saved only as the owner allows; offline eval set passes | Planned after 5c (owner request 2026-12-24); order still to confirm |
| 5b | Authenticated integrations (Gmail, Calendar, Drive, GitHub, Spotify) through MCP, credentials in Windows Credential Manager | Connect one with the owner signed in, verify a read, an L2 write and a refusal | Not started: after 5c; needs the owner to sign in |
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
