# JARVIS Integration Registry

Status vocabulary: `not installed` · `installed, not configured` ·
`configured, unauthenticated` · `connected` · `verified working`.
"Verified working" requires a safe test run with date and evidence.

Last full audit: **2026-12-17** (see `docs/ENVIRONMENT_AUDIT.md`).

## Runtime dependencies for Phase 1 (minimum viable)

| Name | Purpose | Needed for | Status | Docs |
|---|---|---|---|---|
| Python 3.12+ | Bridge runtime | P1 | installed (3.13, 3.14; bare `python` is 3.11) | https://www.python.org/downloads/windows/ |
| uv | Python env + dependency manager | P1 | installed (0.13.17) | https://docs.astral.sh/uv/ |
| Node.js LTS + npm | Frontend build | P1 | installed (v24.15.0, npm 11.12.1) | https://nodejs.org/ |
| Git | Version control | P1 | installed (2.51.0) | https://git-scm.com/download/win |
| Ollama + `qwen3:8b` | JARVIS brain (ADR-0005) | P1 | **verified working** (2026-12-17): live tests streamed a reply and cancelled within 2 s | https://ollama.com/ |
| Anthropic Console account + credential | Optional Claude provider (dormant, ADR-0003) | — | configured, unauthenticated: no `ANTHROPIC_API_KEY`, no `ant` profile (2026-12-17); not needed for Phase 1 | https://platform.claude.com/ |
| `anthropic` Python SDK | Optional Claude provider | — | optional extra `claude` (`uv sync --extra claude`, 2.22.0); not in the default install; implemented, not verified live, not used by default; request shape verified against a mocked transport | https://github.com/anthropics/anthropic-sdk-python |

## Claude Code environment (development tool, audited 2026-12-17)

| Item | Status | Notes |
|---|---|---|
| Claude Code version | installed (2.1.351) | `claude --version` |
| Configured MCP servers | claude.ai connectors: Claude Docs, Gmail, apify, Indeed, Google Drive connected; Microsoft 365 configured, unauthenticated | `claude mcp list` |
| User / project skills | none | `~/.claude/skills`, `.claude/skills` |
| Plugins | built-in only (7 enabled, 1 disabled) | `claude plugin list` if available |
| GitHub CLI (`gh`) | not installed | `gh --version`, `gh auth status` |

## Later phases (planned, not installed)

| Capability | Candidate | Phase | Account/keys | Notes |
|---|---|---|---|---|
| Wake word | openWakeWord (`hey_jarvis`) / Porcupine | 2 | Porcupine needs free Picovoice AccessKey | openWakeWord models CC BY-NC-SA |
| STT | faster-whisper | 2 | none | GPU needs CUDA 12 + cuDNN 9 |
| TTS | kokoro-onnx | 2 | none | MIT / Apache-2.0 |
| Browser automation | Playwright (Python) | 3 | none | |
| Desktop UIA | pywinauto / uiautomation (spike) | 3 | none | |
| GitHub | `gh` CLI / GitHub MCP server | 5 | GitHub OAuth / fine-grained PAT | |
| Gmail, Calendar, Drive | Google Workspace APIs or MCP | 5 | Google OAuth (Cloud project) | read-only scopes first |
| Notifications | Windows toast (`windows-toasts`/`winotify`, TBD) | 7 | none | |

## Brain (ADR-0005)

| Name | Purpose | Status | Notes |
|---|---|---|---|
| Ollama 0.40.4 | Local LLM server | verified working (2026-12-17), on 127.0.0.1:11434 (`OLLAMA_HOST=127.0.0.1:11434`) | Must bind 127.0.0.1; `check-env.ps1` warns otherwise |
| `qwen3:8b` | Default chat model | verified working (2026-12-17): pulled (5.2 GB, Q4_K_M); live streamed reply + cancel test pass | `ollama pull qwen3:8b` |
| `ollama` Python lib | Client | installed (0.6.5, project `.venv`); mocked-transport tests + live tests pass | https://github.com/ollama/ollama-python |
| Anthropic API | Optional provider (dormant) | not configured (by choice); code implemented, not verified live | ADR-0003, `uv sync --extra claude` |
