# JARVIS Suggestions Backlog

Format: idea · benefit · approach · cost/deps · privacy · priority · when · status.

| # | Idea | Benefit | Approach | Cost / deps | Privacy | Priority | When | Status |
|---|---|---|---|---|---|---|---|---|
| S1 | Python Bridge instead of Node | One runtime for voice, UIA, and Claude | FastAPI + asyncio | none | neutral | essential | P1 | adopted (ADR-0002) |
| S2 | Token/speed meter in the UI | See model load and speed; becomes a cost meter if a paid provider is added | Ollama `eval_count`/durations | none | local | high | P1 | planned |
| S3 | Prompt caching for the system prompt and tool list | Cuts repeated input cost a lot in long chats/agent loops | `cache_control` on stable prefix | none | neutral | high | P1/P3 | planned |
| S4 | Origin check + per-launch token on localhost WS | Blocks drive-by web pages from driving JARVIS | Starlette middleware | none | improves | essential | P1 | adopted (Phase 1) |
| S5 | Desktop shell with Tauri (instead of a browser tab) | Tray icon, global hotkey, autostart, always-on-top HUD | Tauri 2 wrapping the Vite app; the Bridge supervised by the app; token through a command, sent as the first WS message | Rust toolchain | improves | medium | P5c | adopted (ADR-0012, Phase 5c) |
| S6 | Claude Agent SDK for a "Coding agent" | Reuse Claude Code's file/bash/edit tools + hooks instead of re-implementing | Spike: `claude-agent-sdk` with `can_use_tool` routed to our permission engine | API key; spawns Claude Code binary | data to Anthropic, same as P1 | high | P3 spike | idea |
| S7 | Local Whisper with accent test set | Measure Indian-English WER on *your* voice before choosing STT | Record 20 phrases, run base/small/medium, compare with Deepgram trial | none / Deepgram free credits | local | high | P2 | idea |
| S8 | Dry-run mode for every mutating tool | "Show me what you plan to move first" becomes a built-in, not a prompt | Tools implement `plan()` and `apply()`; L2 approval shows the plan | none | neutral | essential | P3 | idea |
| S9 | Daily spend cap | Hard stop on runaway cost | Bridge refuses paid calls past a configurable $/day | none | neutral | high | when a paid provider is added | deferred (ADR-0005) |
| S10 | gitleaks pre-commit | Keeps keys out of git | `pre-commit` + gitleaks hook | pre-commit, gitleaks | improves | high | P1 | planned |
| S11 | Reuse MCP servers instead of custom integrations | Less code; Claude Code and JARVIS share the same servers | Bridge acts as MCP client (Python `mcp` SDK) | per server | per server | high | P5 | idea |
| S12 | Phone access via Tailscale (not port-forwarding) | Private, authenticated network path | Tailscale + device auth + scoped "remote" permission profile | Tailscale free tier | needs review | optional | P8 | idea |
| S13 | Hybrid brain: local by default, Claude Haiku 5.5 for hard tasks | Keeps cost near zero while rescuing tasks the local model fails | Router in Bridge; per-request provider choice with user-visible indicator | ~$0.0006/turn on Haiku 5.5 | hard tasks leave laptop | medium | re-evaluate in P3 | idea |
| S14 | VRAM budget manager | LLM + STT share 8 GB | Track loaded models; set Ollama `keep_alive`; fall back to smaller model or CPU STT | none | local | high | P2 | idea |
| S15 | Count cancelled-request cost (paid providers) | Today's cost is slightly low after Stop: tokens generated before a cancel are billed but no usage comes back | Estimate from streamed text length, or count tokens on cancel | none | local | low | when a paid provider is used | idea |
| S16 | Transcript endpoint | Reloading the page loses the visible transcript (the Bridge still has it) | `GET /api/sessions/{id}/messages` returning text-only turns | none | local | medium | P2 | idea |
| S17 | Flagship scenario: "Hey JARVIS, decline this WhatsApp call and message them '…'" | Shows wake word from idle + app control + messaging in one flow | Wake word (2b) → UIA on WhatsApp Desktop: read caller name from the incoming-call toast/window, click Decline, open that chat, type the message, **L2 confirm (show recipient + text) before Send**, verify the message appears as sent | none | message leaves via WhatsApp; caller name read from screen | high | Phase 3 acceptance scenario (after a simpler safe task passes) | planned |
| S18 | Custom-trained "Hey JARVIS" wake model | The stock `hey_jarvis` misses ~20% of the owner's attempts (they score ~0); a gate or verifier can't recover them (ADR-0007, "Tuning results") | Train an openWakeWord model on the RTX 4060 with its training pipeline: thousands of synthetic TTS "hey Jarvis" clips (many voices, speeds, accents) plus the owner's own clips, augmented with room noise; negatives from the owner's talk and JARVIS's Kokoro voice. Accept only at ≥ 9/10 on held-out runs and ≤ 0.2 false/min. **Alternative:** Picovoice Porcupine "Jarvis" (built-in keyword, free personal AccessKey, closed engine) | GPU hours; PyTorch in a separate training env only (not in JARVIS); or a Picovoice account | clips stay local; training is local | medium | after Phase 3, or sooner if misses annoy | idea |
| S20 | Encrypt memory.db at rest | Sessions and memories are plain SQLite today, readable by any process running as the user or from an unencrypted disk copy (SECURITY.md, Memory) | Option A: SQLCipher (`sqlcipher3` wheel) with a random key sealed by Windows DPAPI (`CryptProtectData`, per-user) in `%LOCALAPPDATA%\JARVIS`; option B: keep SQLite, encrypt the text columns with a DPAPI-sealed AES key (FTS then needs a separate approach). Migrate the existing file once | SQLCipher wheel or `cryptography`; pywin32/ctypes for DPAPI | improves | medium | after Phase 4, before memory holds anything sensitive or remote access (Phase 8) | idea |
| S21 | HUD redesign for the desktop app | The Face was built as a browser page; full screen on a laptop it could use the space better: a larger reactor, a glanceable status strip, the transcript and sources as panels that slide in, keyboard-first navigation | Design pass in the app (Phase 5c reused the Face unchanged): a full-screen layout component, the same reducer and protocol; measure that the hidden-window CPU stays near zero (animations pause while hidden) | none | neutral | medium | after 5c, before daily use | idea |
| S22 | Code-sign the installer and exe | Without a signature SmartScreen warns on install ("Unknown publisher") and some antivirus (McAfee) is stricter with unsigned per-user exes; signing also lets Windows tie the Run entry to a publisher | An OV or EV code-signing certificate (or Azure Trusted Signing) in Tauri's `bundle.windows.signCommand`; timestamp every signature; the key never in the repo (Credential Manager or the signing service) | certificate: yearly fee | improves | medium | before sharing the installer with anyone else | idea |
| S19 | SearXNG in Docker as the search backend | One stable JSON API; choose engines; date-sorted news for fresher "latest" answers; no reliance on ddgs scraping | Run SearXNG on loopback in Docker; a `SearxngSearch` provider behind the same `search_parts()` interface; config switch | Docker Desktop | queries still go to the chosen engines, but from one place with no tracking cookies | medium | after 3a, when ddgs is flaky or answers go stale | next: Phase 3a.1 measured why (below) |

Notes on S19 (2026-12-23, Phase 3a.1): ddgs is now the limit on data and freshness.
- Needs-data questions (weather, rates, prices, scores, train times) get a supported
  number in only 0/6 and 4/6 of answers in the final two eval runs (run 6 was first
  scored 1/6; that one was a date read as the figure), and 0/6 to 4/6 across seven runs. The same prompt passes in one run and fails in the next because the result
  list changes: no INR source for "USD to INR", railyatri's 07:15 there in one run and
  gone in the next, CoinMarketCap pages for a PS5 question. When the figure is in the
  results the model mostly uses it (ADR-0009 addendum).
- What freshness still lacks with ddgs: the news `timelimit` ("m") only narrows to the
  last month, and only for the news engines; the dates are the article's, not the
  event's; there's no "sort by date", and web results carry no date, so they can't be
  ranked by freshness at all. The parallel site-limited search ("site:xe.com OR ...") is
  a stopgap that adds a second scraped query per needs-data question.
- What SearXNG should give: date-sorted news (`time_range` plus a date order), engines
  chosen per category (a weather, finance or sports engine for needs-data questions),
  dates on more results, one stable JSON API instead of scraping, and no rate-limit
  surprises from several engines at once. Measure it on the same 12 new tool_eval prompts:
  the supported-number rate is the number to beat.

Notes on S17: WhatsApp has no official desktop automation API, so this relies on UI Automation and will break when WhatsApp's UI changes; selectors must be isolated in one adapter with a verify step. WhatsApp's terms prohibit unauthorized automated or bulk messaging; one user-confirmed message from your own account is low risk, but JARVIS must never send unattended or in bulk. Caller identity comes from what WhatsApp shows (contact name or number); if ambiguous, JARVIS asks. Sending requires per-message approval (L2) in v1; voice-only confirmation is a Phase 3 design question (SECURITY.md: wake word is not identity).
