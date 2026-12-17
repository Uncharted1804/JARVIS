# Phase 1 — Working foundation (paste into Claude Code)

**Status: DRAFT.** Run this only after I have reviewed your Phase 0 audit. I
will adjust versions/paths in it based on the audit before you run it.

**Where to run:** PowerShell, in the JARVIS repo root, `claude`, paste
everything below the line. Use a feature branch (the prompt creates it).

---

You are the lead developer on JARVIS, a personal AI assistant for this
Windows 11 laptop. Implement **Phase 1: the working foundation** — a local
Python backend ("Bridge"), a React frontend shell ("Face"), and real streamed
text chat with Claude. No voice, no tools, no memory in this phase.

## 0. Before writing code
1. Read: `README.md`, `ROADMAP.md`, `PROJECT_STATUS.md`, `SECURITY.md`,
   `docs/ARCHITECTURE.md`, `docs/ENVIRONMENT_AUDIT.md`,
   `docs/DECISIONS/*.md`. Follow them; if something in them is wrong, say so
   and propose an ADR change instead of silently diverging.
2. Run `git status`; stop and tell me if the tree is dirty.
3. Create branch `feat/phase1-foundation`.
4. For the Claude integration, use the official `anthropic` Python SDK and
   check its current docs (use your `claude-api` skill if available) before
   writing calls. Do not guess method names.

## 1. Scope
In scope: backend service, frontend shell, Claude streaming chat, in-memory
sessions, cancellation, health check, cost meter, basic audit log, startup
script, tests, docs.
Out of scope: voice, tools/computer control, persistent memory, MCP,
Three.js, Tauri, any remote access.

## 2. Backend (`backend/`)
- Python ≥ 3.12, managed with `uv` (`pyproject.toml` at repo root or in
  `backend/` — pick one, document it). Package `backend/jarvis/`.
- Dependencies (only these unless you justify more): `fastapi`,
  `uvicorn[standard]`, `anthropic`, `pydantic`, `pydantic-settings`.
  Dev: `pytest`, `pytest-asyncio`, `httpx`, `ruff`.
- Modules:
  - `config.py` — loads `config/jarvis.toml` then optional
    `config/jarvis.local.toml` (git-ignored) then env vars. Fields: host
    (default `127.0.0.1`; **refuse to start** if set to anything that is not a
    loopback address), port (8765), model (`claude-opus-5-5`), effort
    (`medium`), max_tokens (16000), system prompt path, price table per model
    ($/1M input, output, cache read), daily spend cap in USD (default 5.00),
    allowed UI origins (`http://localhost:5173`, `http://127.0.0.1:5173`).
  - `brain/provider.py` — `LLMProvider` Protocol with
    `async def stream_chat(messages, *, cancel: asyncio.Event) -> AsyncIterator[BrainEvent]`.
    `BrainEvent` = `TextDelta | Done(usage, stop_reason, model) | Error(code, message)`.
  - `brain/claude.py` — `ClaudeProvider` using `anthropic.AsyncAnthropic()`
    with **no key argument** (the SDK resolves `ANTHROPIC_API_KEY` or an
    `ant auth login` profile). Stream with the SDK's async streaming helper.
    Request settings: model/effort/max_tokens from config
    (`output_config={"effort": ...}`), system prompt from
    `config/system_prompt.md` with a `cache_control` breakpoint on it, and
    server-side refusal fallback (`betas=["server-side-fallback-2026-07-01"]`,
    `fallbacks="default"`, via the beta messages namespace) — verify the exact
    parameter shape in the SDK docs. Always check `stop_reason`
    (`end_turn`, `max_tokens`, `refusal`) and surface non-normal ones to the
    UI. Map SDK exceptions most-specific-first (auth error → clear "no
    credential" message; rate limit; overloaded; connection; generic status)
    — never leak raw keys or headers in messages. Cancellation: when `cancel`
    is set, close the stream promptly.
  - `sessions.py` — in-memory sessions (`id`, `created_at`, `title`,
    `messages`). Cap history length per session (configurable) and drop
    oldest turns safely (keep user/assistant alternation valid).
  - `cost.py` — compute $ per response from `usage` and the price table;
    track today's total; refuse new requests past the daily cap with a clear
    error.
  - `audit.py` — append JSONL to `logs/audit-YYYYMMDD.jsonl`: timestamp,
    session id, event type (`chat.request`, `chat.done`, `chat.error`,
    `chat.cancel`), model, token counts, cost. **Do not log message content by
    default** (config flag `audit.log_content=false`). Redaction filter for
    `sk-ant-[A-Za-z0-9_-]+` and `Bearer …` on all log output.
  - `security.py` — per-launch token: `secrets.token_urlsafe(32)` written to
    `%LOCALAPPDATA%\JARVIS\session.token` (create dir; best-effort restrict to
    current user), compared with `hmac.compare_digest`. Origin allowlist check
    for WebSocket.
  - `app.py` — FastAPI app:
    - `GET /health` (no auth): `{status, version, uptime_s, model,
      credential_present: bool}` — determine credential presence without
      making a paid call and without exposing the value.
    - `GET /api/sessions`, `POST /api/sessions`, `DELETE /api/sessions/{id}`
      (token required via `Authorization: Bearer`).
    - `WS /ws?token=…`: reject bad token or origin with close code 4401/4403.
      Client messages: `{"type":"chat.send","session_id","text"}`,
      `{"type":"chat.cancel","session_id"}`. Server messages:
      `state` (`idle|thinking|speaking|error`), `chat.delta`, `chat.done`
      (`usage`, `cost_usd`, `today_cost_usd`, `stop_reason`), `chat.error`
      (`code`, `message`). Include `"v": 1` in every message. Validate input
      with pydantic; reject text over a configurable max length.
    - One in-flight request per session; a second `chat.send` while busy
      returns `chat.error` code `busy`.
  - `__main__.py` — `python -m jarvis` runs uvicorn on configured host/port.
- `config/system_prompt.md`: JARVIS persona (concise, capable, honest; British
  butler tone is fine but don't overdo it). It must state: never claim an
  action was done unless it was executed and verified; in this phase it has no
  tools and cannot act on the computer, and must say so if asked to.

## 3. Frontend (`frontend/`)
- Vite + React + TypeScript (strict). No UI framework beyond what's needed;
  CSS modules or plain CSS. No Three.js yet.
- Get the token from the launcher: the start script passes it via a
  short-lived Vite env var at dev start (`VITE_JARVIS_TOKEN`) — document this
  as a dev-only mechanism; note in SUGGESTIONS that production packaging
  (Tauri) will replace it.
- Layout: dark charcoal/navy, cyan accents. Center: a reactor component
  (CSS/SVG/canvas) whose animation changes with `state` (idle slow pulse,
  thinking fast rotation, speaking/streaming glow, error red). Right or
  bottom: chat transcript with streaming text, input box, Send and **Stop**
  buttons. Header: connection status, model name, today's cost.
  Session list (new / switch / delete).
- Reconnect WebSocket with backoff; show disconnected state clearly.
- Render assistant text as plain text or safe markdown (no raw HTML
  injection).

## 4. Scripts
- `scripts/start-dev.ps1`: checks prerequisites (uv, node), ensures deps
  (`uv sync`, `npm ci`/`npm install` in `frontend/` — it's fine for the script
  to install *project-local* deps), starts the backend, waits for `/health`,
  reads the token file, starts Vite with the token, opens the browser. Ctrl+C
  stops both. No admin rights required. Do not change execution policy;
  document `powershell -ExecutionPolicy Bypass -File scripts\start-dev.ps1` as
  the per-invocation way to run it if policy blocks scripts.
- `scripts/check-env.ps1`: prints versions and whether a credential is
  present (yes/no only).

## 5. Tests
- Backend unit tests with a **fake provider** (no network, no cost):
  config loopback enforcement; token check (good/bad/missing); origin check;
  WS happy path streaming deltas → done; cancel mid-stream; busy rejection;
  daily cap rejection; cost math; audit log has no message content and redacts
  a fake `sk-ant-test…` string; history trimming keeps valid alternation;
  `/health` never contains secret values.
- One **opt-in live test** marked `@pytest.mark.live`, skipped unless
  `JARVIS_LIVE_TESTS=1`, that sends "Reply with the word ready." and asserts a
  non-empty streamed reply. Costs a fraction of a cent.
- Frontend: `npm run build` and `npm run lint`/`tsc --noEmit` must pass. A
  small Vitest test for the WS message reducer is welcome but optional.
- `ruff check` and `ruff format --check` pass.

## 6. Docs to update
- `README.md`: Quick start (prereqs, credential setup — `ant auth login` first,
  or set `ANTHROPIC_API_KEY` as a user env var; never in files), how to run,
  how to run tests.
- `docs/ARCHITECTURE.md`: confirm or correct the protocol section to match
  what you built.
- `PROJECT_STATUS.md`, `CHANGELOG.md`, `docs/INTEGRATIONS.md` (mark
  `anthropic` SDK installed; credential status as observed).
- Add an ADR only if you deviate from ADR-0002..0004.

## 7. Git
- Small, meaningful commits on `feat/phase1-foundation`.
- **No Claude attribution:** no `Co-Authored-By: Claude` trailer, no
  "Generated with Claude Code" footer, in any commit or PR text.
- Before each commit: `git diff --stat`, run tests, and grep staged files for
  `sk-ant-`, `ghp_`, `github_pat_`, `-----BEGIN`.
- **Do not push, do not add a remote, do not merge to main.** I will review
  first.

## 8. Acceptance criteria
1. `scripts\start-dev.ps1` launches both services; browser shows the UI.
2. Typing "Good evening, JARVIS" produces a real, streamed Claude reply; the
   reactor shows thinking → speaking → idle.
3. Stop during a long answer ("Explain TCP congestion control in detail")
   halts streaming within ~1 s and the session stays usable.
4. Header shows model and today's cost; `logs/audit-*.jsonl` has entries with
   no message content.
5. Backend refuses to start with `host = "0.0.0.0"`.
6. Connecting to `/ws` without the token or from another origin is rejected.
7. With no credential configured, the UI shows a clear "no Claude credential"
   error instead of crashing.
8. All non-live tests pass; live test passes when enabled.

## 9. What to send back to me
1. `git log --oneline main..HEAD` and `git diff --stat main..HEAD`.
2. Full pytest output (including the live test run once with
   `JARVIS_LIVE_TESTS=1`).
3. `npm run build` output (last ~20 lines).
4. A screenshot of the UI mid-stream and one after Stop.
5. One sample line from the audit log.
6. Anything you could not complete, and why.
