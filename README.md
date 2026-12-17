# JARVIS

A personal, voice-first AI operating system for a Windows 11 laptop, powered by
a local LLM (Ollama) with an optional Claude upgrade path. It understands instructions, plans, asks for approval when needed,
acts through permissioned tools, verifies results, and reports honestly.

> Status: Phase 1 (foundation) in progress: local streamed text chat. The brain
> is a local model through Ollama (ADR-0005). No voice, tools or memory yet.
> See [PROJECT_STATUS.md](PROJECT_STATUS.md).

## Docs
- [Architecture](docs/ARCHITECTURE.md)
- [Roadmap](ROADMAP.md)
- [Security model](SECURITY.md)
- [Integration registry](docs/INTEGRATIONS.md)
- [Suggestions backlog](docs/SUGGESTIONS.md)
- [Decisions (ADRs)](docs/DECISIONS/)

## Quick start

## Brain and credentials
Phase 1 uses a local model through Ollama, so there is no API key and no
cost. If a Claude provider is added later it needs a Claude Console API
account (a claude.ai subscription does not cover it). Never commit keys; see
[SECURITY.md](SECURITY.md).

### 1. Prerequisites
- [uv](https://docs.astral.sh/uv/getting-started/installation/). It provides
  Python 3.13 for the project; don't rely on bare `python`, which is 3.11 on
  this laptop.
- [Node.js LTS](https://nodejs.org/) (v20 or newer) with npm
- Git

Check them with `powershell -ExecutionPolicy Bypass -File scripts\check-env.ps1`.
It prints versions and whether a Claude credential is present (yes/no only).

### 2. Optional: Claude credential (only if you switch provider to Claude)
JARVIS calls the Claude API and needs a **Claude Console** account (pay per
use). This is separate from claude.ai: a Pro/Max subscription does not power
the JARVIS runtime.

1. **Preferred:** install Anthropic's `ant` CLI (see the
   [CLI quickstart](https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart)),
   then run `ant auth login` in your own terminal and approve the sign-in in the
   browser tab it opens. No key to copy. The SDK picks up the profile automatically.
2. **Or:** create an API key in the Console and set it as a *user* environment
   variable (System Properties → Environment Variables → User variables →
   `ANTHROPIC_API_KEY`), then open a new terminal.

Never put a key in a file in this repo, `.env`, or `config/`. See
[SECURITY.md](SECURITY.md).

### 3. Run
```powershell
powershell -ExecutionPolicy Bypass -File scripts\start-dev.ps1
```
The script installs project-local dependencies (`uv sync`, `npm ci`), starts the
Bridge on `http://127.0.0.1:8765`, waits for `/health`, starts the UI on
`http://127.0.0.1:5173` and opens the browser. **Ctrl+C stops both.** It needs
no admin rights and does not change your execution policy; the `-ExecutionPolicy
Bypass` flag applies to that one invocation only. Options: `-NoBrowser`, `-SkipInstall`.

The UI gets the Bridge's per-launch token through `VITE_JARVIS_TOKEN`, set only
in the Vite child process. This is a **dev-only** mechanism; packaging (Tauri)
will replace it.

Run the Bridge alone with `uv run python -m jarvis`.

### Configuration
`config/jarvis.toml` holds the model (`claude-opus-5-5`), effort, max_tokens,
prices, the daily spend cap ($5.00), allowed UI origins and history length.
Override settings in `config/jarvis.local.toml` (git-ignored) or with `JARVIS_*`
environment variables, e.g. `JARVIS_DAILY_SPEND_CAP_USD=2`. The Bridge refuses
to start on any non-loopback host.

The audit log goes to `logs/audit-YYYYMMDD.jsonl` (git-ignored). It records
events, token counts and cost, and never message text unless you set
`[audit] log_content = true`.

### Tests
```powershell
uv run pytest                      # backend; fake provider, no network, no cost
uv run ruff check backend; uv run ruff format --check backend
$env:JARVIS_LIVE_TESTS = "1"; uv run pytest -m live   # one real call, a fraction of a cent
cd frontend; npm run lint; npm test; npm run build
```
