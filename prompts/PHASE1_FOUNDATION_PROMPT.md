# Phase 1 — Working foundation (paste into Claude Code)

**Status: FINAL for this machine.** Adjusted after the Phase 0 audit
(2026-12-17: HP OMEN 16, Ryzen 7 7840HS, 16 GB RAM, RTX 4060 8 GB, Windows 11
Home build 26300, PowerShell 5.1, Node 24.15, Git 2.51, Python 3.13/3.14
installed but bare `python` = 3.11.9) and ADR-0005 (local Ollama brain).

**Before running, in a normal PowerShell window:**
```powershell
cd "$([Environment]::GetFolderPath('Desktop'))\JARVIS"
git pull
uv --version                # must print a version
ollama --version            # must NOT warn "could not connect" (start the Ollama app if it does)
ollama pull qwen3:8b        # ~5.2 GB, one-time
ollama run qwen3:8b "Say ready."   # sanity check, then Ctrl+D if it stays open
```

**Where to run:** same window, `claude`, then paste everything below the line.

---

You are the lead developer on JARVIS, a personal AI assistant for this
Windows 11 laptop. Implement **Phase 1: the working foundation** — a local
Python backend ("Bridge"), a React frontend shell ("Face"), and real streamed
text chat with a **local LLM served by Ollama**. No voice, no tools, no
memory in this phase. No cloud LLM and no API keys.

## 0. Before writing code
1. Read: `README.md`, `ROADMAP.md`, `PROJECT_STATUS.md`, `SECURITY.md`,
   `docs/ARCHITECTURE.md`, `docs/ENVIRONMENT_AUDIT.md`,
   `docs/DECISIONS/*.md` (especially ADR-0005). Follow them; if something is
   wrong, say so and propose an ADR change instead of silently diverging.
2. Run `git status`; stop and tell me if the tree is dirty.
3. Create branch `feat/phase1-foundation` from `main`.
4. Use the official `ollama` Python library (https://github.com/ollama/ollama-python).
   Check its current README/API before writing calls, in particular: async
   streaming with `AsyncClient().chat(..., stream=True)`, the `think`
   parameter, `keep_alive`, `options` (e.g. `num_ctx`), the final chunk's
   `done`, `done_reason`, `prompt_eval_count`, `eval_count`, `eval_duration`,
   and the exception types (`ResponseError`, connection errors). Do not guess.

## Machine facts from the audit (respect these)
- PowerShell 5.1 only (no `pwsh`). Scripts must work in PS 5.1: no `&&`/`||`
  pipeline chain operators, no ternary, no `-Parallel`.
- **Never call bare `python` or `pip`**: on PATH they are 3.11.9. Use `uv`
  for everything (`uv sync`, `uv run …`). `requires-python = ">=3.12"`, pin
  `.python-version` to `3.13`; let uv find or fetch the interpreter.
- Node v24.15.0 / npm 11.12.1 are installed; use as-is.
- Ollama 0.40.4 is installed; the model is `qwen3:8b` on an 8 GB RTX 4060.
- 16 GB RAM: keep dev processes light.
- McAfee is the active antivirus; if a file write or port bind is blocked,
  report the exact error instead of working around it.

## 1. Scope
In scope: backend service, frontend shell, local-LLM streaming chat,
in-memory sessions, cancellation, health check, token/speed meter, basic
audit log, startup script, tests, docs.
Out of scope: voice, tools/computer control, persistent memory, MCP, any
cloud LLM provider, Three.js, Tauri, remote access.

## 2. Backend (`backend/`)
- Python 3.13 via `uv` (`pyproject.toml` at repo root or in `backend/` —
  pick one, document it). Package `backend/jarvis/`.
- Dependencies (only these unless you justify more): `fastapi`,
  `uvicorn[standard]`, `ollama`, `pydantic`, `pydantic-settings`.
  Dev: `pytest`, `pytest-asyncio`, `httpx`, `ruff`.
- Modules:
  - `config.py` — loads `config/jarvis.toml`, then optional
    `config/jarvis.local.toml` (git-ignored), then env vars. Fields:
    - `host` (default `127.0.0.1`; **refuse to start** if not a loopback
      address), `port` (8765), allowed UI origins
      (`http://localhost:5173`, `http://127.0.0.1:5173`).
    - `llm.provider = "ollama"`, `llm.base_url = "http://127.0.0.1:11434"`
      (**refuse to start** if this is not loopback — JARVIS must not send
      chats to a remote Ollama in this phase), `llm.model = "qwen3:8b"`,
      `llm.think = false`, `llm.num_ctx = 8192`, `llm.keep_alive = "10m"`,
      `llm.request_timeout_s = 120`, system prompt path.
    - `chat.max_input_chars`, `chat.max_history_messages`.
  - `brain/provider.py` — `LLMProvider` Protocol:
    `async def stream_chat(messages, *, cancel: asyncio.Event) -> AsyncIterator[BrainEvent]`
    and `async def health() -> ProviderHealth`.
    `BrainEvent = TextDelta | Done(prompt_tokens, output_tokens, tokens_per_s, done_reason, model) | Error(code, message)`.
  - `brain/ollama_provider.py` — `OllamaProvider` using `ollama.AsyncClient(host=base_url)`.
    Stream chat with the system prompt as the first message, pass `think`,
    `keep_alive`, `options={"num_ctx": ...}`. If `think` is ever enabled,
    thinking text must NOT be shown as the answer (emit it as a separate
    optional event or drop it). Compute tokens/s from `eval_count` and
    `eval_duration`. Cancellation: when `cancel` is set, stop iterating and
    close the stream promptly (verify the library's way to abort; closing
    the async generator / cancelling the task is acceptable if it really
    stops generation — check Ollama stops producing tokens).
    Error mapping (clear, actionable messages for the UI):
    - Ollama not reachable → code `llm_unavailable`, "Ollama isn't running.
      Start the Ollama app and try again."
    - Model not found (404 / ResponseError) → code `model_missing`, "Model
      qwen3:8b isn't downloaded. Run: ollama pull qwen3:8b".
    - Timeout → `llm_timeout`. Other → `llm_error` (no stack traces to UI).
    `health()` checks the server and whether the configured model is in the
    local model list (no generation, no model load).
  - `sessions.py` — in-memory sessions (`id`, `created_at`, `title`,
    `messages`). Trim to `max_history_messages`, dropping oldest turns while
    keeping user/assistant alternation valid.
  - `audit.py` — append JSONL to `logs/audit-YYYYMMDD.jsonl`: timestamp,
    session id, event (`chat.request`, `chat.done`, `chat.error`,
    `chat.cancel`), model, token counts, tokens/s. **No message content by
    default** (`audit.log_content = false`). Redaction filter on all log
    output for token-like strings (`sk-[A-Za-z0-9_-]{16,}`, `Bearer \S+`,
    `ghp_\w+`) as a safeguard for future providers.
  - `security.py` — per-launch token `secrets.token_urlsafe(32)` written to
    `%LOCALAPPDATA%\JARVIS\session.token` (create dir; best-effort restrict
    to current user), compared with `hmac.compare_digest`; WebSocket Origin
    allowlist.
  - `app.py` — FastAPI:
    - `GET /health` (no auth): `{status, version, uptime_s, llm: {provider,
      model, reachable, model_present}}` — no secrets, no paths.
    - `GET/POST /api/sessions`, `DELETE /api/sessions/{id}` (Bearer token).
    - `WS /ws?token=…`: reject bad token/origin with close codes 4401/4403.
      Client: `{"type":"chat.send","session_id","text"}`,
      `{"type":"chat.cancel","session_id"}`. Server: `state`
      (`idle|thinking|speaking|error`), `chat.delta`, `chat.done`
      (`prompt_tokens`, `output_tokens`, `tokens_per_s`, `done_reason`),
      `chat.error` (`code`, `message`). Every message has `"v": 1`. Validate
      with pydantic; reject text over `max_input_chars`.
    - One in-flight request per session; a second `chat.send` while busy →
      `chat.error` code `busy`.
  - `__main__.py` — `uv run python -m jarvis` starts uvicorn on host/port.
- `config/system_prompt.md`: JARVIS persona — concise, capable, honest,
  light British-butler tone. It must say: never claim an action was done
  unless it was executed and verified; in this phase JARVIS has no tools and
  cannot act on the computer, and must say so plainly when asked to; it runs
  as a local model and may be wrong, so flag uncertainty.

## 3. Frontend (`frontend/`)
- Vite + React + TypeScript (strict). Plain CSS or CSS modules. No Three.js.
- Token handoff: the start script passes it via `VITE_JARVIS_TOKEN` at dev
  start (dev-only mechanism; note in `docs/SUGGESTIONS.md` that Tauri
  packaging will replace it).
- Layout: dark charcoal/navy, cyan accents. Center: reactor component
  (CSS/SVG/canvas) animated by `state` (idle slow pulse, thinking fast
  rotation, speaking glow while streaming, error red). Chat transcript with
  streaming text, input, Send and **Stop**. Header: connection status, model
  name, last reply's tokens/s. Session list (new / switch / delete).
- When `/health` says the LLM is unreachable or the model is missing, show a
  clear banner with the fix (start Ollama / `ollama pull qwen3:8b`).
- Reconnect WebSocket with backoff; clear disconnected state.
- Render assistant text as plain text or safe markdown (no raw HTML).

## 4. Scripts (PowerShell 5.1 compatible)
- `scripts/start-dev.ps1`: checks uv, node, and that Ollama answers on
  127.0.0.1:11434 (if not, print "Start the Ollama app" and exit 1; do not
  try to install or launch services); runs `uv sync` and `npm install` in
  `frontend/` (project-local only); starts the backend; waits for `/health`;
  reads the token file; starts Vite with the token; opens the browser.
  Ctrl+C stops both child processes. No admin rights. Do not change
  execution policy (CurrentUser is already RemoteSigned).
- `scripts/check-env.ps1`: prints uv/node/ollama versions, whether Ollama
  is reachable, whether `qwen3:8b` is pulled, and warns if `OLLAMA_HOST` is
  set to anything non-loopback.

## 5. Tests
- Backend unit tests with a **fake provider** (no Ollama needed): config
  loopback enforcement for `host` and `llm.base_url`; token check
  (good/bad/missing); origin check; WS streaming deltas → done; cancel
  mid-stream; busy rejection; history trimming keeps alternation; audit log
  has no message content and redacts a fake `sk-test…` string; `/health`
  contains no secrets; error mapping for unreachable / model-missing.
- **Opt-in live test** marked `@pytest.mark.live`, skipped unless
  `JARVIS_LIVE_TESTS=1`, against the real local Ollama: send "Reply with
  the word ready." and assert a non-empty streamed reply and a positive
  `tokens_per_s`. Also a live cancel test: ask for a long answer, cancel
  after the first deltas, assert it stops within 2 s.
- Frontend: `npm run build` and `tsc --noEmit` pass; lint if configured.
- `uv run ruff check` and `uv run ruff format --check` pass.

## 6. Docs to update
- `README.md`: Quick start (prereqs: uv, Node, Ollama + `ollama pull
  qwen3:8b`), how to run, how to run tests, how to change the model in
  `config/jarvis.local.toml`.
- `docs/ARCHITECTURE.md`: make the protocol section match what you built.
- `PROJECT_STATUS.md`, `CHANGELOG.md`, `docs/INTEGRATIONS.md`.
- Add an ADR only if you deviate from ADR-0002, -0004, or -0005.

## 7. Git
- Small, meaningful commits on `feat/phase1-foundation`.
- **No Claude attribution:** no `Co-Authored-By: Claude` trailer and no
  "Generated with Claude Code" footer in any commit or PR text.
- Before each commit: `git diff --stat`, run tests, grep staged files for
  `sk-ant-`, `ghp_`, `github_pat_`, `-----BEGIN`.
- **Do not push, do not merge to main.** I will review first.

## 8. Acceptance criteria
1. `scripts\start-dev.ps1` launches both services; browser shows the UI.
2. Typing "Good evening, JARVIS" produces a real streamed reply from
   `qwen3:8b`; the reactor shows thinking → speaking → idle.
3. Stop during a long answer ("Explain TCP congestion control in detail")
   halts streaming within ~2 s and the session stays usable.
4. Header shows model and tokens/s; `logs/audit-*.jsonl` entries contain no
   message content.
5. Backend refuses to start with `host = "0.0.0.0"` or a non-loopback
   `llm.base_url`.
6. Connecting to `/ws` without the token or from another origin is rejected.
7. With Ollama stopped, the UI shows "Ollama isn't running…" instead of
   crashing; with a non-existent model configured, it shows the pull command.
8. All non-live tests pass; live tests pass when enabled.

## 9. What to send back to me
1. `git log --oneline main..HEAD` and `git diff --stat main..HEAD`.
2. Full pytest output, plus one run with `JARVIS_LIVE_TESTS=1`.
3. `npm run build` output (last ~20 lines).
4. Screenshots: UI mid-stream, after Stop, and the "Ollama isn't running"
   banner.
5. One audit log line.
6. `nvidia-smi` output while a reply is streaming (to confirm GPU use and
   VRAM headroom for Phase 2).
7. Anything not completed, and why.
