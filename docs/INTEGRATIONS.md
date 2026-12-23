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
| Browser automation | Playwright (Python) | 3 | none | |
| Desktop UIA | pywinauto / uiautomation (spike) | 3 | none | |
| GitHub | `gh` CLI / GitHub MCP server | 5 | GitHub OAuth / fine-grained PAT | |
| Gmail, Calendar, Drive | Google Workspace APIs or MCP | 5 | Google OAuth (Cloud project) | read-only scopes first |
| Notifications | Windows toast (`windows-toasts`/`winotify`, TBD) | 7 | none | |

## Voice (Phase 2a ADR-0006, Phase 2b ADR-0007)

| Name | Purpose | Status | Notes |
|---|---|---|---|
| faster-whisper 1.2.1 (ctranslate2 4.9.3) | Speech to text, `small` | verified (2026-12-17): GPU float16, 0.26–0.6 s per 4–5 s utterance | MIT. https://github.com/SYSTRAN/faster-whisper |
| `voice-gpu` extra: nvidia-cublas-cu12 12.9.2.10, nvidia-cudnn-cu12 9.29 | CUDA libraries for GPU STT | installed (`uv sync --extra voice-gpu`, ~2 GB) | Optional: a system CUDA 12 toolkit on PATH also works; without either, STT uses the CPU |
| kokoro-onnx 0.6.1 (onnxruntime 1.32, espeakng-loader 0.2.4) | Text to speech on the CPU | verified (2026-12-17): RTF ~0.38, voice `bm_george` | MIT code, Apache-2.0 model. https://github.com/thewh1teagle/kokoro-onnx |
| sounddevice 0.5.6 (bundled PortAudio) | Mic capture and playback | verified with the Z50 Pro headset output | MIT. https://python-sounddevice.readthedocs.io/ |
| Model files | Whisper `small` (Systran, pinned revision), Kokoro v1.0 (release `model-files-v1.1`), openWakeWord v0.5.1 release (`hey_jarvis`, feature models, Silero VAD) | fetched + hash-verified into `models/` | `powershell -ExecutionPolicy Bypass -File scripts\fetch-voice-models.ps1` |
| openwakeword 0.6.0 (Phase 2b, ADR-0007) | "Hey JARVIS" wake word + Silero VAD end of speech, ONNX on the CPU | verified (2026-12-17): ~2–4 ms per 80 ms frame; fixtures score 0.998 / 0.000 | Code Apache-2.0; **pretrained models CC BY-NC-SA 4.0 (non-commercial; personal use OK)**. `tflite-runtime` (Linux-only) is overridden away in `pyproject.toml`. https://github.com/dscripka/openWakeWord |
| pynput 1.8.2 (Phase 2b) | System-wide hotkeys (low-level keyboard hook) | verified (2026-12-17): no admin, keys seen with Chrome focused | LGPL-3.0. Pure Python; on Windows only needs `six`. https://pynput.readthedocs.io/ |

## Web tools (Phase 3a, ADR-0008, ADR-0009)

| Name | Purpose | Status | Notes |
|---|---|---|---|
| ddgs 9.16.1 | Web and news search (no account, no key) | verified working (2026-12-18): 15/15 eval searches returned results | MIT. Queries go to the engines ddgs picks; Yahoo sometimes returns 429. https://github.com/deedy5/ddgs |
| trafilatura 2.4.0 | Main-text extraction from fetched pages | verified working (2026-12-18) | Apache-2.0. https://github.com/adbar/trafilatura |
| SearXNG (Docker) | Self-hosted metasearch | not installed | Later option, SUGGESTIONS S19 |

Some sites refuse `User-Agent: JARVIS/0.1`: Wikipedia, AP and The Mac Observer (403),
Reuters (401), Ars Technica (405). `web_search` then reads the next result.

### Capabilities (`GET /capabilities`)

| Tool | Level | Network | Data sent |
|---|---|---|---|
| `web_search` | L1 | public search engines via ddgs; the top result pages (SSRF-guarded) | the search query; GET requests for the top result pages, User-Agent JARVIS/0.1, no cookies |
| `web_fetch` | L1 | the requested public web page (SSRF-guarded) | a GET request for the URL, User-Agent JARVIS/0.1, no cookies |
| `get_time` | L1 | none | nothing |
| `open_url` | L2 (approve each time) | the browser opens the URL | whatever the browser sends to that site |
| `memory_search` | L1 | none | nothing |
| Memory extractor (not a chat tool) | Saves from the user's own words after each reply; a forget is L2 (the card lists exactly what's deleted) | none (local model) | nothing (stored in memory.db on this laptop) |

## Memory (Phase 4, ADR-0010)

| Name | Purpose | Status | Notes |
|---|---|---|---|
| SQLite 3.45.3 (Python's bundled `sqlite3`) | Sessions, messages, memories in `%LOCALAPPDATA%\JARVIS\memory.db` | verified working (2026-12-22) | Public domain. WAL, foreign keys, `PRAGMA user_version` migrations. No new dependency |
| SQLite FTS5 | Full-text memory search, BM25 ranking | verified available in the bundled build (2026-12-22) | Checked at startup; LIKE fallback with a warning if missing |
| Ollama structured output (`format` = JSON schema) | The memory extractor's decisions | verified working with qwen3:8b (2026-12-22) | Same model and `num_ctx` as chat, so Ollama doesn't reload |
| Vector embeddings | Semantic recall | not used | Not until the live notes exceed the recall budget (ADR-0010) |

## Brain (ADR-0005)

| Name | Purpose | Status | Notes |
|---|---|---|---|
| Ollama 0.40.4 | Local LLM server | verified working (2026-12-17), on 127.0.0.1:11434 (`OLLAMA_HOST=127.0.0.1:11434`) | Must bind 127.0.0.1; `check-env.ps1` warns otherwise |
| `qwen3:8b` | Default chat model | verified working (2026-12-17): pulled (5.2 GB, Q4_K_M); live streamed reply + cancel test pass | `ollama pull qwen3:8b` |
| `ollama` Python lib | Client | installed (0.6.5, project `.venv`); mocked-transport tests + live tests pass | https://github.com/ollama/ollama-python |
| Anthropic API | Optional provider (dormant) | not configured (by choice); code implemented, not verified live | ADR-0003, `uv sync --extra claude` |

## Capabilities registry (Phase 5a)

What JARVIS can use, as `GET /capabilities` and the Face's Capabilities panel show it
(ADR-0011). The tables below are generated: run
`uv run python scripts/capabilities.py --markdown` after changing `config/mcp.toml`,
`config/integrations_catalog.toml` or the enabled tools.

- **MCP filesystem server**: installed by `scripts\install-mcp.ps1` (pinned 2.5.0,
  lockfile in `config/mcp`). Status: **verified working** (2026-12-23). Evidence: a
  live `tools/list` (18 tools), the live test, and the WebSocket acceptance on a
  scratch sandbox. Licence: Apache-2.0 (older contributions MIT).
- **Integration catalog**: known services that aren't connected. Asking about one
  ("check my Gmail") gets a plain "isn't connected yet", what connecting involves,
  and a to-do offer, with no tool call and nothing invented. Each setup URL was
  checked on 2026-12-23 (HTTP 200). Connecting any of them is Phase 5b and needs the
  owner to sign in.

<!-- capabilities:begin (generated by scripts/capabilities.py --markdown) -->

### Built-in tools

| Tool | Level | Network |
|---|---|---|
| `web_search` | L1 | public search engines via ddgs; the top result pages (SSRF-guarded) |
| `web_fetch` | L1 | the requested public web page (SSRF-guarded) |
| `get_time` | L1 | none |
| `open_url` | L2 | the browser opens the URL |
| `memory_search` | L1 | none |

### MCP server `files`: `@modelcontextprotocol/server-filesystem@2.5.0` (stdio)

Sandbox: `%USERPROFILE%\JARVIS-Files`. Reported by the server: 2.5.0.

| Tool | JARVIS name | Level | Exposed | Server annotations (information only) |
|---|---|---|---|---|
| `append_file` | `mcp_files_append_file` | L2 | yes | read_only=false, destructive=false, idempotent=false, open_world=false |
| `create_directory` | `mcp_files_create_directory` | L2 | yes | read_only=false, destructive=false, idempotent=true, open_world=false |
| `directory_tree` | `mcp_files_directory_tree` | L1 | yes | read_only=true, destructive=false, idempotent=true, open_world=false |
| `edit_file` | `mcp_files_edit_file` | L2 | yes | read_only=false, destructive=true, idempotent=false, open_world=false |
| `get_file_info` | `mcp_files_get_file_info` | L1 | yes | read_only=true, destructive=false, idempotent=true, open_world=false |
| `list_directory` | `mcp_files_list_directory` | L1 | yes | read_only=true, destructive=false, idempotent=true, open_world=false |
| `move_file` | `mcp_files_move_file` | L2 | yes | read_only=false, destructive=true, idempotent=false, open_world=false |
| `read_text_file` | `mcp_files_read_text_file` | L1 | yes | read_only=true, destructive=false, idempotent=true, open_world=false |
| `search_files` | `mcp_files_search_files` | L1 | yes | read_only=true, destructive=false, idempotent=true, open_world=false |
| `write_file` | `mcp_files_write_file` | L2 | yes | read_only=false, destructive=true, idempotent=true, open_world=false |
| `copy_file` | - | - | hidden | read_only=false, destructive=false, idempotent=true, open_world=false |
| `delete_directory` | - | - | hidden | read_only=false, destructive=true, idempotent=true, open_world=false |
| `delete_file` | - | - | hidden | read_only=false, destructive=true, idempotent=true, open_world=false |
| `list_allowed_directories` | - | - | hidden | read_only=true, destructive=false, idempotent=true, open_world=false |
| `list_directory_with_sizes` | - | - | hidden | read_only=true, destructive=false, idempotent=true, open_world=false |
| `read_file` | - | - | hidden | read_only=true, destructive=false, idempotent=true, open_world=false |
| `read_media_file` | - | - | hidden | read_only=true, destructive=false, idempotent=true, open_world=false |
| `read_multiple_files` | - | - | hidden | read_only=true, destructive=false, idempotent=true, open_world=false |

### Integration catalog (not connected yet)

| Integration | Connected | Would let JARVIS | Needs | Proposed levels | Setup |
|---|---|---|---|---|---|
| Gmail | no | read and search your email; draft replies for you to send | a Google account sign-in (OAuth) with Gmail access; a Google Cloud project with the Gmail API turned on | read L1, draft L2, send L3 | https://developers.google.com/workspace/gmail/api/quickstart/python |
| Google Calendar | no | see your events and free time; add or move events, with your approval | a Google account sign-in (OAuth) with Calendar access; a Google Cloud project with the Calendar API turned on | read L1, create L2, delete L3 | https://developers.google.com/workspace/calendar/api/quickstart/python |
| Google Drive | no | find and read your Drive files; save files to Drive, with your approval | a Google account sign-in (OAuth) with Drive access; a Google Cloud project with the Drive API turned on | read L1, write L2, delete L3 | https://developers.google.com/workspace/drive/api/quickstart/python |
| GitHub | no | see your repositories, issues and pull requests; comment or open issues, with your approval | a GitHub fine-grained personal access token, kept in Windows Credential Manager; the GitHub MCP server installed and pinned | read L1, comment L2, merge L3 | https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens |
| Spotify | no | play, pause and skip music; see and add to your playlists | a Spotify account sign-in (OAuth); a Spotify developer app (client ID); Spotify Premium for playback control | read L1, play L1, playlist_edit L2 | https://developer.spotify.com/documentation/web-api/tutorials/getting-started |
| WhatsApp | no | read and send WhatsApp messages (a business number only) | a WhatsApp Business account and a Meta developer app; personal WhatsApp has no official API (SUGGESTIONS S17) | read L1, send L2 | https://developers.facebook.com/documentation/business-messaging/whatsapp/get-started |

<!-- capabilities:end -->
