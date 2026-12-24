# Changelog
Format: Keep a Changelog. Versions follow SemVer once code exists.

## [Unreleased]
### Added
- Phase 5c desktop app (ADR-0012):
  - The app.
    - `desktop/` is a Tauri 2 app (tauri 2.13.1; plugins single-instance,
      autostart, global-shortcut, opener and notification, all pinned).
    - It loads `frontend/dist` (`devUrl` is the Vite server) and sits on top of
      Windows: a borderless full-screen HUD on the primary monitor. `Esc` or the tray
      toggles full screen and a window, and the choice is remembered.
    - Close hides it to the tray, with a one-time notification. Tray: Show, Hide, Mute
      mic, Full screen / window, Start at sign-in, Quit.
    - Summon hotkey `Ctrl+Alt+Shift+J` (configurable; the Bridge's Ctrl+Alt+J/K/M
      are refused), falling back to `Ctrl+Alt+Shift+Space`. A failure of both shows
      in the tooltip and the log.
    - Single instance, registered first. Per-user autostart, switched on after the
      first launch of an installed copy, with `--autostart` and an optional hidden
      start.
    - An always-on-top orb, shown only while the main window is hidden and JARVIS is
      busy. Clicking it shows JARVIS.
  - The Bridge, supervised in Rust.
    - Runs `uv run --quiet python -m jarvis` from `repo_root`. uv is found by full
      path (PATH, `%USERPROFILE%\.local\bin`, cargo, WinGet), with a clear error if
      it's missing.
    - The app's Job Object has kill-on-close (`win32job` 2.1.0), so nothing the app
      runs outlives it. Programs it opens for the owner (a link, the `open_url` tool)
      break away from the job (`CREATE_BREAKAWAY_FROM_JOB` on that launch only, the
      URL as one argument, no shell) and stay open after quit, a crash or Restart
      Bridge, which kills only processes still in the job.
    - Waits for `/health`, then shows "Waiting for Ollama…" while `llm.reachable` is
      false. It never starts or configures Ollama.
    - Restarts after 1, 2 then 4 s, at most 3 in 2 minutes, then an error screen with
      Restart Bridge.
    - If port 8765 is busy: a clear message and no second Bridge.
  - The Face's idle reactor settles (its animations stop) after 20 s idle, and
    animates again on any state change.
  - The token is handed over by the `bridge_config` command and is never logged:
    `Secret` prints "[redacted]" and the log scrubs it.
  - The CSP: `connect-src` is limited to Tauri's IPC and the Bridge's two addresses.
    The webview gets the app's seven commands only, and other links open in the
    browser.
  - The app log: `%LOCALAPPDATA%\JARVIS\logs\desktop.log`, rotating at 1 MB with 3
    kept. The Bridge's output goes to `logs\bridge.log`.
  - Memory and CPU. A hidden window's WebView is set `IsVisible` false (no frames
    drawn) and asks for WebView2's low memory target. The GPU is on by default
    (`webview_gpu`): 229 MB private hidden (gate 300 MB), 1.6% of a core hidden and
    1.2% idle full screen once the reactor has settled.
  - `desktop.json`: a UTF-8 BOM is accepted, and only fields that differ from the
    defaults are written back.
  - `--self-test`: start the Bridge, wait until the Face reports "connected", hide,
    stay connected 60 s, quit, and exit 0 only if no Bridge process is left.
  - The Face: a boot screen (status, Waiting for Ollama, port busy, Restart Bridge),
    the orb view, the Bridge address and token from the app (`VITE_JARVIS_TOKEN` in
    the browser), the tray's mute, and the reactor state reported to the app.
  - The per-user NSIS installer is 1.40 MiB; the exe is 3.7 MB.
- Bridge (Phase 5c):
  - The WebSocket token must be the first message (`{"type":"auth","token":…}` within
    5 s) and is no longer accepted as `?token=`. Missing, wrong, late or URL-only
    tokens are refused with 4401.
  - `allowed_origins` gains exactly `http://tauri.localhost`.
  - The low-memory monitor (`jarvis/memory_guard.py`, `[system]` in `jarvis.toml`):
    committed memory is checked every 15 s. Above 85%, and only when no reply is
    streaming, it unloads the model (`keep_alive: 0`), sends a `system_notice` to the
    Face and audits `system.memory_unload`. The cooldown is 5 minutes. It is armed
    only after the warm-up, waits `memory_startup_grace_s` (120 s), and needs
    `memory_sustain_checks` (3) checks in a row above the threshold, so the start-up
    peak doesn't trigger it.
  - `open_url` opens the browser through a short helper started with
    `CREATE_BREAKAWAY_FROM_JOB` (falls back to a plain launch if a job refuses), so
    the browser isn't in the desktop app's job.
- Phase 5a.1 hardening before authenticated integrations (ADR-0010, ADR-0011):
  - Memory: a session that ran a file tool (`private_data`) gets an episode built from the user's messages only, never JARVIS's replies, on the idle path and the delete path (audited `user_only`). `memory_save` is L2 in such a session. The extractor already saw only the user's message.
  - Web calls carrying memories: a `web_search` query or `web_fetch` URL (URL-decoded) holding a run of 2 content words from the recalled `<memory>` block that the user didn't type in this message needs the L2 card. After web content enters a turn, `web_fetch` of a URL that the user didn't type and that isn't one of this turn's search results needs it too. The card says why (`reason`: `memory_text` or `new_url_after_web`). `scripts/exfil_runs.py` measures the run length on the tool_eval calls. Paraphrased or encoded text evades the word-run check.
  - No false claims of completed actions (`jarvis.brain.action_claims`): a reply sentence claiming JARVIS wrote, saved, created, moved, renamed, copied, added, updated, deleted, backed up, sent, replied, opened, scheduled or set a reminder, with no matching tool success this turn (each verb has its own tools: add by `append_file`, `edit_file` or `write_file`, rename by `move_file`; denied, failed and timed-out calls don't count) or earlier in the session, is replaced before it is shown or spoken with "I didn't do that: nothing was <done>." Advice, questions, offers, reported file text and other subjects are left alone; a state ("The meeting is scheduled for 3 pm") passes after a file read or when the user said it. Audited as `reply.action_claim` (kinds only). Reply text now leaves the agent a sentence at a time.
  - A follow-up such as "go ahead and do it" or "do what it says" after a turn that used or was offered file tools gets the file tools again; "back up", "backup", "copy" and "duplicate" are file-write words.
  - An empty reply (qwen3 calling a tool it wasn't offered, such as `copy_file`, which Ollama drops) gets one re-prompt, then "I can't do that with the tools I have."
  - `scripts/tool_eval.py --only claims`: 20 prompts, 10 that must not trigger the guard; gates 0 false claims and 0 wrongly altered replies. The summary also counts approval cards on web tools.
- Phase 5a MCP foundation (ADR-0011):
  - MCP servers as JARVIS tools over stdio (`mcp==2.4.1`). The official filesystem server `@modelcontextprotocol/server-filesystem` 2.5.0 is pinned and installed by `scripts\install-mcp.ps1` into `%LOCALAPPDATA%\JARVIS\mcp\node` (`--save-exact`, lockfile in `config/mcp`). The Bridge runs `node <entry>`: no npx, no runtime download. `check-env.ps1` reports the install.
  - `config/mcp.toml`: per-tool levels, an allowlist (unlisted tools are hidden, logged once), server annotations shown but never lowering a level, secrets only by Credential Manager name (the loader refuses token-shaped values). The sandbox is `%USERPROFILE%\JARVIS-Files`, created on first use.
  - `jarvis/mcp/manager.py`: lazy start, one session per server, health ping, restart backoff (3 in 5 min, then `failed`), a child-env allowlist, cwd = sandbox, stderr to `logs\mcp-<server>.log`, children killed with the Bridge (Job Object).
  - `jarvis/mcp/bridge.py`: `mcp_<server>_<tool>` names, sanitised 300-character descriptions, server schemas checked before the call, results flattened to text, capped at 8000 characters, always untrusted.
  - A path guard in the executor, before approval and before the server: `..`, symlinks, junctions, 8.3 names, UNC, device paths, streams and other drives. Refusals are audited as `refused_args`, and only sandbox-relative paths are logged.
  - `tools.max_exposed` (12): built-ins always, MCP tools only for file questions (`file_intent`), picked by `jarvis.tools.turn.plan_turn`; audited as `mcp.turn`.
  - `config/integrations_catalog.toml` (Gmail, Google Calendar, Google Drive, GitHub, Spotify, WhatsApp): a message about one that isn't connected gets no tools. The reply is held, claims of its data are dropped for "<Service> isn't connected yet, so I can't see that.", and code adds what's missing (not connected, what it needs, a to-do offer). Audited as `integration.missing` and `integration.claims`.
  - `GET /capabilities` adds MCP servers (status, pinned version, PID, restarts, tools with level, annotations and exposed/hidden) and the catalog. `POST /capabilities/servers/{name}` switches a server (`capabilities.json`, audited as `capabilities.toggle`).
  - Face: a Capabilities panel with a confirmed per-server switch.
  - `scripts/capabilities.py --markdown` regenerates the table in `docs/INTEGRATIONS.md`.
  - `scripts/tool_eval.py`: 12 file prompts (a throwaway sandbox) and 4 integration prompts, with their gates; the MCP selection time on non-file turns is reported.
  - Fixes found by the eval: a web address is no longer a file question; a sentence the model repeats in an integration reply is sent once.
  - Security (found in review): file contents could leave through `web_fetch` or `web_search` (L1) with no approval. Once an MCP tool runs in a session, the session holds private data (kept for the session, stored in `memory.db`, schema v2) and those calls run at L2; the card shows the full query or URL and says file contents are in the conversation. `web_fetch` of a URL the user typed in that message stays L1. MCP error results are now wrapped untrusted and taint the turn.
  - `search_files`: a bare word ("pasta") now matches names containing it at any depth and in any case, a pattern with no folder part is matched at any depth, and the result says it matched names, not contents.
- Phase 3a.1 search polish (ADR-0009 addendum):
  - Needs-data questions (weather, prices and rates, scores, clock times, counts; a keyword classifier in `tools/intent.py`): when no page, title or snippet holds that kind of figure near a subject word of the question, `web_search` reads up to 2 more results (3 s, inside an 8 s cap), data-rich sites first. A web search limited to those sites (`tools.web.data_domains`) runs in parallel; its results are used only when the figure is missing, only if they name the subject, and shown only if their page was read. The results say when the figure is still missing.
  - "Latest" questions: ddgs news limited to the last month, results newest first, older than 30 days dropped when 2 newer exist, each source with its date (a read page's own date when the result has none). An answer that gives no date ends with "That's from a <site> report on <date>." (`tool.grounding dated`).
  - Spoken filler in voice replies ("Let me check.", "One sec.", "Looking that up.", "Give me a moment."), cached at startup, one per turn: for a search-like question 300 ms after the turn if no reply text has come (before the model's tool decision); otherwise 300 ms after a web tool starts, never within 700 ms of the message; `voice.search_filler`. Search turns: first audio median 8.97 s → ~1.0 s.
  - Thin web answers (under 8 content words) become "The latest I found is from <site> on <date>: <headline>. I couldn't confirm more than that." (headline and date only); a thin answer with a verified figure gets "That's from <site> on <date>." instead.
  - A chat or warm-up that fails to load the model (CUDA initialisation) is retried once after 2 s, never mid-stream; a second failure sets a `/health` `load_error` banner. Audited as `brain.load_retry`.
  - `scripts/tool_eval.py`: 6 needs-data and 6 recency prompts and their gates (needs-data: a supported number or a plain "couldn't find it", 0 invented; the supported-number rate is reported).
- Phase 4 persistent memory (ADR-0010):
  - `memory.db` (SQLite, WAL, foreign keys, `PRAGMA user_version` migrations) in `%LOCALAPPDATA%\JARVIS`; FTS5 with a LIKE fallback; every query on one worker thread.
  - Sessions and messages survive a restart; rename (`PATCH /api/sessions/{id}`), stored transcripts (`GET /api/sessions/{id}/messages`); deleting a chat keeps its episode; `memory.history_days` retention.
  - The memory extractor (`memory/judge.py`): after each reply, one structured Ollama call (JSON schema, think off, temperature 0) that sees only the user's message and the live memories decides `{save, kind, text, replaces_id, forget_ids}`. It is the only save and forget path, so a web page can't plant a memory; a forget goes through the L2 card listing exactly what's deleted. A new turn waits for a running extractor.
  - The chat model gets `memory_search` (L1). The `memory_save` tool (L2 after web content) stays in the code for a future save path but isn't offered.
  - Secret refusal (keys, tokens, passwords, PINs, card and account numbers); supersede instead of duplicate; pause.
  - Automatic recall: a `<memory>` block before each turn with every live fact, preference and person note (pinned first, then newest) within `memory.recall_tokens` (600); FTS ranking only decides what to drop on overflow; an episode for "last time" questions, wrapped untrusted.
  - Reply guards enforced in code:
    - personal questions: a fixed note, then the grounding guard against `<memory>` and the session; one retry, else "You haven't told me that yet. Want me to remember it?";
    - a tool call written as text anywhere in the reply (XML, JSON, `tool(...)`, bare name with arguments) is never shown; one re-prompt, else "Sorry, I tripped over that. Could you ask again?";
    - save claims are dropped on paused turns and web-content turns; a paused remember request ends with "Memory is paused, so I won't keep that.";
    - a "remember …" request holding a password, PIN or account number skips the model and gets the fixed reply "I won't keep that. I don't store passwords, PINs or account numbers. A password manager is the safe place for it."
  - `memory.not_saved`: the Face shows "Not saved: <reason>" when a "remember …" request isn't kept.
  - Episode summaries of idle or deleted chats by the local model, in the background, never while a reply streams or the voice is busy.
  - REST for the Memory panel: `GET/POST /memories`, `PATCH/DELETE /memories/{id}`, `GET /memories/export`, `POST /memories/pause`.
  - Face: Memory panel (search, kind filter, add, edit, pin, delete, export, pause), "Remembered: … [Undo]" chips, "Memory paused" header badge, chat rename, history after a restart.
  - Audit: memory ids, kinds and actions only, never memory text (`memory.extract`, `memory.personal_guard`, `chat.tool_text` carry counts and decisions).
  - `scripts/memory_eval.py`: 29 live cases through the real agent loop with a temporary database and a local web fixture; strict judge (required whole-word terms) plus every recall answer printed for a manual read.
- Phase 3a tools (ADR-0008, ADR-0009):
  - The tool loop (`brain/agent.py`): at most 4 rounds; tool exchanges are kept for the turn only; Stop cancels a running tool.
  - The permission engine, enforced in code:
    - L1 runs; L2 asks in the Face (deny after 60 s or on disconnect); L3 is refused;
    - a turn that has seen web content is tainted and flagged on approval cards.
  - Tools:
    - `web_search`: ddgs news and web search in parallel (5 s), then reads the top pages itself (2 good pages, 4 s budget, `msn.com` skip-list);
    - `web_fetch`: SSRF guard pinned to the checked IP, redirects re-checked, 2 MB, trafilatura;
    - `get_time`;
    - `open_url` (L2; a bare domain becomes https).
  - Untrusted content is wrapped in `<untrusted_content>` with tag neutralising and truncation.
  - A "Current date and time" line on every request.
  - The grounding guard (`brain/grounding.py`): each sentence of a web answer is checked for numbers, dates, scores and names that aren't in the results.
    - A failing sentence is held back and the answer is regenerated once.
    - A sentence that fails again is dropped, with "I couldn't confirm the rest."
    - Audited as `tool.grounding` (counts only).
  - Broken-promise re-prompt: "I'll open it" without a tool call → "Call the tool or say you can't."
  - Protocol:
    - server → client: `tool_started`, `tool_finished`, `approval_request`, `sources`, `state executing`;
    - client → server: `approval_response`;
    - `GET /capabilities`.
  - Face: an approval card, tool activity and a source list. Markdown and "Sources:" lines are stripped before display and speech.
  - `scripts/tool_eval.py`: 30 prompts, with gates for decisions, crashes, ungrounded answers, misattribution and median time.
    - It reports stage timings, VRAM, `ollama ps` and the guard's trigger rate.
    - Options: `--dump`, `--model`, `--think`, `--guard`, `--with-stt`.
  - `scripts/voice_spike.py --e2e` measures release-to-first-audio for a model.
  - Dependencies: `ddgs` (MIT), `trafilatura` (Apache-2.0).
- Phase 2b hands-free (ADR-0007):
  - "Hey JARVIS" wake word: openWakeWord `hey_jarvis`, ONNX on the CPU, on its own thread.
  - After the wake word, a soft chime and listening until ~0.7 s of silence (Silero VAD, max 15 s).
  - Off by default. Switched by the Face, Ctrl+Alt+M or `voice.wake.enabled`.
- Voice barge-in: "Hey JARVIS" while JARVIS speaks stops the audio (~30 ms), cancels the reply and takes the new question. Self-trigger guards:
  - a higher threshold while speaking;
  - detections ignored for 300 ms after each spoken chunk starts;
  - detections ignored while JARVIS says its own name.
- System-wide hotkeys (pynput, no admin): hold Ctrl+Alt+J to talk, Ctrl+Alt+K to stop, Ctrl+Alt+M to toggle listening. Configurable in `[voice.hotkeys]`.
- Privacy:
  - one shared mic stream, open only while listening is on and a Face is connected;
  - a ≤ 2 s in-memory ring buffer; no audio on disk or in logs;
  - a red "Mic on · Listening for Hey JARVIS" header badge;
  - audit events `voice.wake_detected` (score only) and `voice.listening_toggled`.
- Protocol:
  - server → client: `voice.wake`, `voice.listening_mode`;
  - client → server: `voice.set_listening`, `session.focus`;
  - `/health` adds `voice.wake` and `voice.hotkeys`.
- Face: an always-listening switch, a Reactor flash on the wake word, a hotkey help line.
- `scripts/wake_spike.py` (recall / false triggers / self-trigger).
- The wake model files are in the pinned fetch manifest.
- Persona style examples for messaging and calls.
- Tests: 29 wake/hotkey/barge-in tests with fakes, and 3 live wake tests with Kokoro fixtures.
- Wake-word tuning tools in `scripts/wake_spike.py` (dev only, not used by the app):
  - device, host API and dBFS diagnostics;
  - opt-in clip capture (`recall --save-clips`, `negatives`, `kokoro-negatives`, `purge`) to `%LOCALAPPDATA%\JARVIS\wake_clips`;
  - an offline threshold `sweep`, and a held-out custom-verifier sweep (`sweep --verifier`).
  - Result: shipped at threshold 0.5 with no verifier (ADR-0007, "Tuning results").
- `.gitignore` refuses `*.wav` (except test fixtures) and `*.pkl`.
- Phase 2a voice loop (ADR-0006): push-to-talk in the Face (hold the mic button, or hold Space outside the text box), local speech-to-text with faster-whisper `small` (GPU float16, CPU int8 fallback), the transcript sent through the normal chat pipeline, and replies spoken sentence by sentence with Kokoro (`bm_george`) while they stream. "Stop speaking" button and Esc; `chat.cancel` also stops speech.
- Voice/text mode toggle (persisted); the reactor gains `listening` (follows the mic level) and `transcribing`, and speaking follows the playback level.
- Protocol: `voice.ptt_start/ptt_stop/stop_speaking/mode` from the client; `voice.transcript/speaking/level/error` and the `listening`/`transcribing` states from the Bridge; `/health` gains `voice`.
- Banners for missing voice models (with the fetch command), a blocked microphone (Windows privacy settings) and a muted one (digital silence); "Didn't catch that" for silence or a tap.
- `scripts/fetch-voice-models.ps1` (`python -m jarvis.voice.models fetch|verify|status`): pinned official URLs and published hashes. The Bridge never downloads.
- Audit events `voice.listen`, `voice.transcribed`, `voice.spoken`, `voice.stopped` (counts and timings, no text).
- Optional `voice-gpu` extra (cuBLAS/cuDNN wheels); `check-env.ps1` reports voice models, GPU libraries and audio devices; `scripts/voice_spike.py`.
- Tests: 37 fake-device voice tests, live STT/TTS/speaker/mic tests (`JARVIS_LIVE_TESTS=1`, `JARVIS_VOICE_LIVE=1`) with a Kokoro-generated WAV fixture, and 8 Vitest voice reducer tests.
- Phase 1b: `OllamaProvider` (local `qwen3:8b` via the `ollama` library) is the default brain; provider chosen by `llm.provider` (`ollama` | `claude`) through a small factory; `llm.base_url` must be loopback.
- `/health` reports `llm: {provider, model, reachable, model_present}`; the UI shows "Ollama isn't running" and "ollama pull" banners and polls health every 15 s.
- Header shows the model and the last reply's tokens/s for Ollama (no "$"); `chat.done` carries `prompt_tokens`, `output_tokens`, `tokens_per_s`, `done_reason`.
- `scripts/start-dev.ps1` exits early if Ollama is down; `scripts/check-env.ps1` reports Ollama reachability, whether the model is pulled, and warns on a non-loopback `OLLAMA_HOST`.
- Redaction of generic `sk-…` keys and `ghp_…` tokens; Ollama mocked-transport and live tests.
- ADR-0005: local Ollama model as Phase 1 brain; docs and Phase 1 prompt updated.
- Phase 0 documentation: README, ARCHITECTURE, ROADMAP, SECURITY, PROJECT_STATUS, INTEGRATIONS, SUGGESTIONS, ADR-0001..0004.
- Environment audit report (`docs/ENVIRONMENT_AUDIT.md`).
- Phase 1 Bridge (`backend/jarvis`): FastAPI on loopback, Claude streaming via the `anthropic` SDK with effort, a cached system prompt and server-side refusal fallback, in-memory sessions, cancellation, `/health`, a cost meter with a daily spend cap, a JSONL audit log (no content by default, secrets redacted), a per-launch token and Origin checks.
- Phase 1 Face (`frontend/`): React + TypeScript shell with an animated reactor, streaming chat, Stop, a session list, and a header showing connection, model and today's cost.
- `scripts/start-dev.ps1`, `scripts/check-env.ps1`.
### Changed
- The system prompt no longer says JARVIS remembers nothing between conversations; it has memory rules instead (use memories naturally, saving is automatic, questions about the user only from memory, forgetting is confirmed in the Face).
- The broken-promise guard no longer counts "I'll remember that" or "I'll forget it" as broken promises (saving and forgetting aren't chat tools).
- `stream_chat` takes an optional per-turn `context` (the memory block), sent after the cached prefix.
- Phase 3a: `tools.think_after_tools` is off by default. In the model bake-off (qwen3:8b, qwen3.5:4b, qwen3.5:9b), thinking on the answer turn roughly doubled answer time and didn't improve grounding. The default model stays qwen3:8b (ADR-0009).
- The system prompt adds tool rules: search triggers (roles and titles, "latest"), answer current facts only from the results, credit sources by name, never read URLs, and opening a website is `open_url`.
- Persona: a conversational system prompt (short, spoken-style, honest about having no tools), the owner's name from `persona.user_name`, and six style examples in `config/persona_examples.toml` sent before every chat (never trimmed; old turns are trimmed to fit `num_ctx`).
- Voice latency: release to first audio ~1.5 s → ~0.95 s (LLM warm-up with a pre-filled prompt, GPU kept clocked up while listening, Whisper without timestamps, shorter first spoken chunk); speech speed 1.15; per-reply timing in `voice.spoken`.
### Fixed
- A new form of address ("call me Shaurya, not sir") now replaces the old one: the two notes share no content word ("call" is a stopword), so the store refused the replacement, and the extractor often left `replaces_id` empty.
- The WebSocket disconnect cleanup is shielded from cancellation, so the mic is always closed; the three timing-sensitive tests are event-driven or on a frozen clock (30/30 each under full CPU load).
- `scripts/tool_eval.py` stopped since Phase 4 on `memory_search` (no memory in the eval); its needs-data scoring no longer reads dates as the figure or as invented numbers.
- Phase 3a live acceptance:
  - "open youtube.com" reached the approval card only after two fixes: a prompt line (a website isn't an app) and accepting a bare domain.
  - After a denial, qwen3:8b claimed YouTube was open; the turn now ends with "Okay, I've left it."
  - A regenerated continuation started in lowercase.
- The mic could stay open if push-to-talk was cancelled while the device was opening.
- `requires-python` is `>=3.12,<3.14` (kokoro-onnx); `start-dev.ps1` runs `uv sync --inexact` so optional extras stay installed.
- `anthropic` moved to the optional extra `claude` and is imported lazily; the Claude provider is dormant (implemented, not verified live, not used by default). Cost meter and daily cap apply only to it.
- Config: `model`/`effort`/`max_tokens` moved into the `[llm]` table; `jarvis.credcheck` replaced by `jarvis.envcheck`.
- System prompt: JARVIS is a local model, may be wrong, and should flag uncertainty.

### Added (Phase 1 first build)
- Tests: fake-provider unit and WebSocket tests, SDK mock-transport tests, an opt-in live test, and Vitest reducer tests.
