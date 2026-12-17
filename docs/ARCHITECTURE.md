# JARVIS Architecture (v0.1, Phase 0 draft)

Status: **accepted for Phase 1** (audit done 2026-12-17; brain changed to local Ollama by ADR-0005). Section 4 reflects the built protocol. Anything marked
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

## 4. Bridge protocol (Phase 1, as built)

- HTTP:
  - `GET /health` (no auth): `{status, version, uptime_s, model, credential_present}`.
    `credential_present` asks the `anthropic` SDK whether it can resolve a
    credential (env var or `ant auth login` profile); no network call, no value.
  - `GET /api/sessions` → `{sessions, today_cost_usd, daily_cap_usd, model}`,
    `POST /api/sessions` (optional `{title}`) → 201 + summary,
    `DELETE /api/sessions/{id}` → 204 / 404. All need `Authorization: Bearer <token>`.
  - CORS allows only the configured UI origins.
- WebSocket `/ws?token=…`. Bad/missing token → close `4401`; missing or
  non-allowlisted `Origin` → close `4403` (the socket is accepted first so the
  client sees the code). Every server message carries `"v": 1`.
  - client → server (validated with pydantic; text capped at `max_input_chars`):
    `chat.send {session_id, text}`, `chat.cancel {session_id}`
  - server → client:
    - `hello {model, today_cost_usd, daily_cap_usd}` on connect
    - `state {state: idle|thinking|speaking|error, session_id?}`
      (`executing` arrives with tools in Phase 3)
    - `chat.delta {session_id, text}`
    - `chat.done {session_id, stop_reason, model, usage, cost_usd, today_cost_usd, detail}`;
      `stop_reason` is the API's (`end_turn`, `max_tokens`, `refusal`, …) or
      `cancelled` after Stop (then `usage`/`cost_usd` are `null`)
    - `chat.error {session_id, code, message}`; codes: `no_credential`,
      `auth_failed`, `permission_denied`, `rate_limited`, `overloaded`,
      `bad_request`, `timeout`, `connection`, `api_error`, `internal`, `busy`,
      `daily_cap`, `too_long`, `bad_message`, `not_found`
  - One in-flight request per session; sessions run independently.
  - Stop cancels the stream task immediately (also during the silent thinking
    phase). A partial reply is kept in history marked `[interrupted]`; an
    empty one rolls the user turn back so roles still alternate.
- Binding: loopback only; `config.py` refuses to start on any non-loopback
  host. The per-launch token (`secrets.token_urlsafe(32)`) is written to
  `%LOCALAPPDATA%\JARVIS\session.token` (inherited ACLs removed, current user
  only, best effort) and compared with `hmac.compare_digest`. The token is
  redacted from uvicorn's access log.
- Dev-only token handoff: `scripts/start-dev.ps1` reads the token file and
  starts Vite with `VITE_JARVIS_TOKEN` in that child process's environment.
  Vite inlines it into the dev bundle served on loopback. Tauri packaging
  replaces this (SUGGESTIONS S5).

### Claude request settings (`brain/claude.py`)
- `anthropic.AsyncAnthropic()` with no key argument; SDK 2.x.
- `client.beta.messages.stream(...)` with `model`, `max_tokens`,
  `output_config={"effort": ...}`, system prompt as a text block with
  `cache_control: ephemeral`, adaptive thinking, and betas
  `server-side-fallback-2026-07-01` (`fallbacks="default"`: on a policy
  refusal the API retries on a server-chosen model, and cost is summed per
  attempt from `usage.iterations`) and `thinking-binding-controls-2026-08-01`
  with `prefix_mismatch_behavior: "drop_block"`. The second is needed because
  history trimming drops old turns, and Opus 5.5 ties thinking blocks to the
  exact prefix that produced them; `drop_block` makes the API drop those
  blocks instead of possibly returning a 400.
- Assistant turns are stored as the full response content (thinking blocks
  included, per the API's guidance), minus blocks that must not be echoed
  from before a mid-output fallback boundary.
- The system prompt (~200 tokens) is under Opus 5.5's 512-token minimum
  cacheable prefix, so the cache breakpoint is currently a no-op; it starts
  paying off once the prompt or tool list grows.

_Per ADR-0005 the default brain is local Ollama; the Claude provider above stays in the code as an optional, dormant provider (see section 3)._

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
  .env.example .gitignore pyproject.toml uv.lock .python-version
```

`pyproject.toml` lives at the repo root (one `uv sync` from the root; the
`uv_build` backend maps the `jarvis` package to `backend/jarvis`). Tests run
with `uv run pytest` from the root.

Other directories from the master prompt (voice/, computer_control/, memory/,
task_engine/, mcp/ …) are created when their phase starts, as subpackages of
`backend/jarvis/` rather than top-level folders, so imports stay simple.
