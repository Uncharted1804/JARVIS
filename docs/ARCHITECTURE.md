# JARVIS Architecture (v0.1, Phase 0 draft)

Status: **accepted for Phase 1** (audit done 2026-12-17; brain changed to local Ollama by ADR-0005). Anything marked
_(audit-dependent)_ may change once we see the laptop's hardware and tooling.

## 1. Shape of the system

```
 ┌──────────────────────────── Windows 11 laptop ───────────────────────────────┐
 │                                                                              │
 │  The Face (React + TS, Vite)          The Bridge (Python, FastAPI)           │
 │  ┌──────────────────────┐  WS + token ┌──────────────────────────────────┐   │
 │  │ reactor / state viz  │◄───────────►│ session manager                  │   │
 │  │ chat + streaming     │ 127.0.0.1   │ event bus (typed events)         │   │
 │  │ approvals UI (P3)    │             │ permission engine (P3)           │   │
 │  │ activity / health    │             │ task engine (P6)  scheduler (P7) │   │
 │  └──────────────────────┘             │ audit log (JSONL)                │   │
 │                                       └──────┬─────────────┬─────────────┘   │
 │                                              │             │                 │
 │                     ┌────────────────────────┘             └──────────┐      │
 │                     ▼                                                 ▼      │
 │        The Brain (provider interface)                      Tools / capabilities│
 │        OllamaProvider → 127.0.0.1:11434 (local, Phase 1)   fs, shell, apps,   │
 │        (later, optional: ClaudeProvider for hard tasks)    browser, UIA, MCP  │
 │                                                                              │
 │        Voice pipeline (P2, local by default):                                │
 │        mic → wake word → VAD → STT → Bridge → TTS → speaker                  │
 └──────────────────────────────────────────────────────────────────────────────┘
```

Single process for the Bridge in Phase 1 (FastAPI + asyncio). Voice runs in
the same process at first; it moves to its own worker process only if audio
work starts blocking the event loop.

## 2. Why Python for the Bridge

The hardest parts of JARVIS are voice and Windows control, and their best
maintained libraries are Python-first: faster-whisper (STT), openWakeWord or
Porcupine (wake word), kokoro-onnx (TTS), pywinauto / Windows UIA, Playwright
(has Python bindings), psutil. Claude has first-class Python SDKs (both the
client SDK `anthropic` and the `claude-agent-sdk`). A TypeScript backend would
force a Python sidecar for voice anyway, i.e. two runtimes and an IPC layer
for no gain. See ADR-0002.

The frontend is TypeScript/React because that is where the UI ecosystem
(Three.js via react-three-fiber, Framer Motion) lives.

## 3. The Brain

**Phase 1 decision (ADR-0005): local model via Ollama, default `qwen3:8b`, zero cost, no data leaves the laptop.** The analysis below of Claude surfaces is kept for when a Claude provider is added for harder tasks.

### Claude surfaces (reference)

There are four ways to put Claude behind JARVIS. They differ in who owns the
agent loop and how you pay.

| Option | What it is | Auth / billing | Fit for JARVIS |
|---|---|---|---|
| Claude Code CLI | The terminal app you use to *build* JARVIS | claude.ai subscription or API | Dev tool, not a runtime for JARVIS |
| **Client SDK (`anthropic`)** | Raw Messages API; we write the tool loop | Console account, pay per token | **Phase 1 choice.** Full control of streaming, approvals, logging |
| Claude Agent SDK (`claude-agent-sdk`) | Claude Code as a library: built-in file/bash/web tools, MCP, hooks, subagents, permission callbacks | **API key required.** Anthropic does not allow claude.ai subscription login for products built on it unless approved | Strong candidate for the Coding/File agent in Phase 3/6; spike before adopting |
| Managed Agents | Anthropic hosts the loop *and* a cloud sandbox | Console account, tokens + session runtime | Wrong fit: JARVIS must act on *your* laptop, not a cloud container |

Important consequence: **your Claude Pro/Max subscription cannot power the
JARVIS runtime.** JARVIS needs a Claude Console (API) account. Building
JARVIS *with* Claude Code can still use your subscription.

Claude model prices if/when a Claude provider is added:

| Role | Model | Price in/out per 1M tokens (Dec 2026) |
|---|---|---|
| Main reasoning | `claude-opus-5-5` (effort `medium` for chat) | $4 / $20 |
| Optional cheaper route (your call) | `claude-sonnet-5-5` | $2 / $10 |
| Optional cheap classifier / summaries | `claude-haiku-5-5` | $0.10 / $0.50 |

Rough cost: a chat turn of ~3K input + ~500 output tokens on Opus 5.5 is
about $0.022. 100 such turns a day is ~$2.20/day before prompt caching, which
cuts repeated system-prompt cost substantially. Agentic tasks with many tool
calls cost several times more per task. Phase 1 shows token counts and tokens/second instead of dollars.

Provider abstraction: a thin `LLMProvider` protocol (`stream_chat(messages)
-> AsyncIterator[Event]`) with one implementation (`OllamaProvider`) in
Phase 1. A second implementation is added only when there is a real use case.

## 4. Bridge protocol (Phase 1)

- HTTP: `GET /health` (no auth, returns version + uptime + provider status
  without secrets), `GET /api/sessions`, `POST /api/sessions`.
- WebSocket `/ws?token=…`: one connection per UI. Messages are JSON with a
  `type` field and a schema version.
  - client → server: `chat.send {session_id, text}`, `chat.cancel {session_id}`
  - server → client: `chat.delta {text}`, `chat.done {usage, tokens_per_s}`,
    `chat.error {code, message}`, `state {idle|thinking|speaking|executing|error}`
- Binding: `127.0.0.1` only. A random token is generated per launch, written
  to a user-only file, and handed to the UI by the launcher. Origin header is
  checked against the Vite/dev origin allowlist.

## 5. Data and storage

| Data | Where | Phase |
|---|---|---|
| Config (non-secret) | `config/jarvis.toml` (+ `jarvis.local.toml` git-ignored) | 1 |
| Secrets | Environment / `ant auth login` profile / Windows Credential Manager via `keyring` (later) | 1 |
| Session transcripts | In memory only in Phase 1 | 1 |
| Audit log | `logs/audit-YYYYMMDD.jsonl`, git-ignored, secrets redacted | 1 (basic), 3 (full) |
| Memory | SQLite (`data/jarvis.db`, git-ignored), FTS5 first, vectors only if needed | 4 |
| Task state | Same SQLite DB | 6 |

## 6. Voice (Phase 2, audit-dependent)

Default plan is local-first, so audio never leaves the laptop until text is
sent to Claude:

| Stage | Primary | Fallback / alternative | Notes |
|---|---|---|---|
| Wake word | openWakeWord, pretrained `hey_jarvis` | Picovoice Porcupine (built-in "Jarvis" keyword, needs free AccessKey) | openWakeWord's last release is v0.6.0 (Feb 2024) and its pretrained models are CC BY-NC-SA 4.0, fine for personal non-commercial use. On Windows it runs ONNX only. |
| VAD | Silero VAD (bundled with faster-whisper) | webrtcvad | |
| STT | faster-whisper 1.2.x (`small`/`medium` on GPU, `base`/`small` int8 on CPU) | Deepgram streaming (cloud, paid, lower latency) | GPU needs CUDA 12 + cuDNN 9. Indian English accuracy to be tested on your voice, not assumed. |
| TTS | kokoro-onnx 0.6.x (MIT code, Apache-2.0 model, ~80 MB quantized) | ElevenLabs (cloud, paid) | |
| Barge-in | Wake word / VAD while speaking stops playback immediately | | |

Push-to-talk and a global hotkey are always available, so the always-on mic is
optional and visibly indicated.

## 7. Computer control (Phase 3, preview)

Prefer structured APIs over GUI scripting, in this order: Python stdlib/
filesystem → PowerShell (constrained, allowlisted cmdlets) → app-specific
APIs/CLIs (`code`, `git`, `gh`) → Playwright for browsers → Windows UI
Automation (pywinauto `uia` backend, or the `uiautomation` package) → Claude
computer-use screenshots as a last resort. Every action verifies its result.
Library choice for UIA will be decided in a Phase 3 spike (pywinauto's last
release is old; we'll compare it with alternatives then).

## 8. Repository layout (Phase 1 subset)

```
JARVIS/
  backend/jarvis/        # python package: app.py, config.py, brain/, ws/, audit/
  backend/tests/
  frontend/              # vite + react + ts
  config/jarvis.toml
  scripts/               # start-dev.ps1, check-env.ps1
  docs/  (ARCHITECTURE, INTEGRATIONS, SUGGESTIONS, DECISIONS/)
  README.md ROADMAP.md PROJECT_STATUS.md CHANGELOG.md SECURITY.md
  .env.example .gitignore pyproject.toml
```

Other directories from the master prompt (voice/, computer_control/, memory/,
task_engine/, mcp/ …) are created when their phase starts, as subpackages of
`backend/jarvis/` rather than top-level folders, so imports stay simple.
