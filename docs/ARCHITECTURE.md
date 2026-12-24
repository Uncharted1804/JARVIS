# JARVIS Architecture (v0.1, Phase 0 draft)

Status: **accepted for Phase 1** (audit done 2026-12-17; brain changed to local Ollama by ADR-0005). Section 4 reflects the built protocol; section 6 the voice loop as built (ADR-0006, ADR-0007). Anything marked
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

### Processes in the desktop app (Phase 5c, ADR-0012)

```
 sign-in ──► HKCU Run "JARVIS" ──► jarvis-desktop.exe --autostart   (Tauri 2, Rust)
                                    │  Job Object, KILL_ON_JOB_CLOSE: everything below
                                    │  dies with the app (crash, taskkill /F, Quit)
                                    │
     ┌──────────────────────────────┼───────────────────────────────────────┐
     │                              │                                       │
  WebView2 "main"            WebView2 "orb"                    uv.exe run python -m jarvis
  the Face (frontend/dist)   88 px, always on top,               └─ python.exe  Bridge :8765
  boot screen → App          shown only while main is              ├─ pynput Ctrl+Alt+J/K/M
     │  IPC (ipc.localhost):  hidden and JARVIS is busy             ├─ wake word / STT / TTS
     │  bridge_status,          │  IPC: show_main                   └─ node.exe  MCP files
     │  bridge_config (token),  │  event: orb-state                    (started lazily)
     │  face_state, …           │
     └── WS 127.0.0.1:8765 (Origin http://tauri.localhost, token as 1st message) ──┘

  Rust side: tray (Show, Hide, Mute mic, Full screen, Start at sign-in, Quit),
  summon hotkey Ctrl+Alt+Shift+J (global-shortcut), single instance (second launch
  focuses the first), Bridge supervisor (/health, "Waiting for Ollama", restarts
  1/2/4 s, at most 3 in 2 min, port-busy check), desktop.log.
```

- **Programs JARVIS opens leave the job.** A link from the Face goes through
  `jarvis-desktop.exe --open-url <url>`, and the `open_url` tool through a short Python
  helper, each started with `CREATE_BREAKAWAY_FROM_JOB`, so the browser stays open
  after Quit, a crash or Restart Bridge (which kills only processes still in the job).
- **The dev path is unchanged:** `scripts\start-dev.ps1` runs the Bridge and Vite, and
  the Face runs in a browser.
- **Close only hides the main window.** Its webview stays loaded and connected, so the
  Bridge's wake word and hotkeys keep working. The Face's reactor state reaches the
  orb through the app (`face_state` → `orb-state`).
- **Quit** stops the Bridge's process tree and then exits.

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

Provider abstraction (as built): a thin `LLMProvider` protocol in
`brain/provider.py` with `name`, `model`, `paid`, `stream_chat(messages, *,
cancel) -> AsyncIterator[TextDelta | Done | Error]` and `health()`.
`brain/factory.py` picks the implementation from `llm.provider` at startup:

- `OllamaProvider` (`brain/ollama_provider.py`), **default**: `ollama.AsyncClient`
  on `llm.base_url` (loopback only; config refuses anything else), `think=false`,
  `options.num_ctx=8192`, `keep_alive="10m"`, a request timeout (connect 5 s).
  Only `message.content` is streamed; `message.thinking` is never shown.
  tokens/s = `eval_count / (eval_duration / 1e9)` from the final chunk. Stop
  closes the HTTP stream, which makes Ollama abort generation. `health()` calls
  `/api/tags` only (never loads the model). Errors: `llm_unavailable`
  (connection refused), `model_missing` (404 / "not found"), `llm_timeout`,
  `llm_error` (anything else, redacted, no internals).
- `ClaudeProvider` (`brain/claude.py`): **implemented, not verified live, not
  used by default.** Needs `uv sync --extra claude`; `anthropic` is imported
  lazily, so the default install works without it. Only this provider is
  `paid`, so only it gets the cost meter and daily cap.

## 4. Bridge protocol (Phase 1, as built)

- HTTP:
  - `GET /health` (no auth): `{status, version, uptime_s, llm: {provider, model,
    reachable, model_present}, voice: {enabled, stt: {model, device, loaded}, tts:
    {voice, loaded}, models_present, wake: {enabled, model, loaded, listening,
    models_present}, hotkeys: {enabled, running, push_to_talk, stop,
    toggle_listening, error}}}` (`stt.device` is the configured value until
    the model loads, then the device actually used; `wake.enabled` is the
    always-listening switch, `wake.listening` whether the mic is open for it). For Ollama, `reachable`/`model_present` come
    from `/api/tags` (`model_present` is `null` when unreachable). For Claude
    both are `null` and `llm.credential_present` (bool) is added: the SDK is
    asked whether it can resolve a credential; no network call, no value.
  - `GET /api/sessions` → `{sessions, model, provider, paid}` plus
    `today_cost_usd, daily_cap_usd` only when `paid`,
    `POST /api/sessions` (optional `{title}`) → 201 + summary,
    `DELETE /api/sessions/{id}` → 204 / 404. All need `Authorization: Bearer <token>`.
  - CORS allows only the configured UI origins.
- WebSocket `/ws`; the first message is `{"type": "auth", "token": …}` (within 5 s;
  never in the URL, Phase 5c). Bad/missing token → close `4401`; missing or
  non-allowlisted `Origin` → close `4403` (the socket is accepted first so the
  client sees the code). Every server message carries `"v": 1`.
  - client → server (validated with pydantic; text capped at `max_input_chars`):
    `chat.send {session_id, text}`, `chat.cancel {session_id}` (also stops speech);
    voice (Phase 2a): `voice.ptt_start {session_id}`, `voice.ptt_stop {session_id}`,
    `voice.stop_speaking` (audio only; the text keeps streaming), `voice.mode {mode:
    voice|text}` (only `voice` mode speaks replies; the Face sends it on every connect);
    Phase 2b: `voice.set_listening {always_on}` (the always-listening switch, any
    client; not persisted) and `session.focus {session_id}` (the session this Face
    shows; sent on connect and on every selection change: hands-free and hotkey
    turns go to the most recently focused Face's session, and are spoken even in
    text mode)
  - server → client:
    - `hello {model, provider, paid}` on connect, plus `today_cost_usd,
      daily_cap_usd` when `paid`; then `state {idle}` and
      `voice.listening_mode {always_on}`
    - `state {state: idle|listening|transcribing|thinking|speaking|error, session_id?}`
      (`executing` while a tool runs, Phase 3a)
    - voice: `voice.transcript {session_id, text, stt_ms, audio_s}` (empty `text` =
      nothing understood, no chat request), `voice.speaking {active, session_id,
      release_to_audio_ms?}`, `voice.level {rms}` (≤ 12 Hz while listening or
      speaking), `voice.error {session_id, code, message}` with codes
      `mic_unavailable`, `stt_failed`, `voice_models_missing`, `tts_failed`,
      `voice_disabled`, `wake_failed`
    - Phase 2b: `voice.wake {score, session_id}` (wake word heard; a `state
      listening` follows), `voice.listening_mode {always_on}` (to every client, on
      connect and on each change, including an automatic switch-off when the mic
      fails); `voice.speaking` adds `wake_to_audio_ms` on hands-free turns
    - `chat.delta {session_id, text}`
    - `chat.done {session_id, stop_reason, model, prompt_tokens, output_tokens, detail, …}`
      - Ollama adds `tokens_per_s` and `done_reason`; Claude adds `usage`,
        `cost_usd`, `today_cost_usd`. After Stop the counts are `null`.
      - **Naming:** `stop_reason` is the normalised field the UI uses, in the
        Claude vocabulary (`end_turn`, `max_tokens`, `refusal`, …, or
        `cancelled` after Stop). Ollama's `done_reason` is mapped
        `stop → end_turn`, `length → max_tokens`, and the raw value is also
        sent as `done_reason` (informational; `null` for Claude and after Stop).
    - `chat.error {session_id, code, message}`; Ollama codes:
      `llm_unavailable` ("Ollama isn't running. Start the Ollama app and try
      again."), `model_missing` ("Model X isn't downloaded. Run: ollama pull X"),
      `llm_timeout`, `llm_error`; Claude codes: `no_credential`,
      `auth_failed`, `permission_denied`, `rate_limited`, `overloaded`,
      `bad_request`, `timeout`, `connection`, `api_error`, `internal`, `busy`,
      `daily_cap` (Claude only); Bridge codes: `internal`, `busy`, `too_long`,
      `bad_message`, `not_found`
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

### Phase 3a additions (tools, ADR-0008)
- HTTP: `GET /capabilities` (token required) → `{tools: [{name, description, level,
  enabled, network, data_sent}], max_rounds}`.
- client → server: `approval_response {id, approve}`. It only counts for a pending
  request on the same socket; anything else is ignored and audited
  (`tool.approval_ignored`).
- server → client:
  - `tool_started {session_id, call_id, tool, label}`, then `state executing`;
  - `tool_finished {session_id, call_id, tool, decision, summary, error,
    duration_ms}`, where `decision` is `allowed`, `approved`, `denied`, `timeout`,
    `refused`, `invalid`, `unknown` or `cancelled`;
  - `approval_request {id, session_id, tool, level, args, after_untrusted,
    timeout_s}`. Deny is the default after `timeout_s` or on disconnect;
  - `sources {session_id, sources: [{title, url}]}`, before `chat.done`, at most 5,
    pages actually read first.
- Text deltas of an answer built from web results arrive a sentence at a time, after
  the grounding guard has checked each one (ADR-0009).

### Phase 4 additions (memory, ADR-0010)
- HTTP (token required):
  - `PATCH /api/sessions/{sid}` `{title}` (rename);
  - `GET /api/sessions/{sid}/messages` → `{session, messages: [{role, text}]}`, the stored
    transcript, so the Face can show a chat after a restart;
  - `GET /memories?q=&kind=` → `{memories, paused}`, superseded memories included;
  - `POST /memories` `{text, kind}`, `PATCH /memories/{id}` `{text?, pinned?}`,
    `DELETE /memories/{id}`, `GET /memories/export` (JSON attachment),
    `POST /memories/pause` `{paused}`. A secret or a save while paused → 409 with the
    reason.
- `hello` gains `memory: {enabled, paused}`.
- server → client: `memory.saved {session_id, memory, superseded}` (the Face shows
  "Remembered: … [Undo]"), `memory.not_saved {session_id, reason}` ("Not saved: …"),
  `memory.deleted {ids}` (from any client, Undo included) and `memory.paused {paused}`
  (broadcast). A forget arrives as an ordinary `approval_request` for `memory_forget`.
- `DELETE /api/sessions/{sid}` deletes the messages but keeps the session's episode
  summary.

### Claude request settings (`brain/claude.py`)
Optional, dormant (ADR-0005): implemented, not verified live, not used by default.
- `anthropic.AsyncAnthropic()` with no key argument; SDK 2.x (extra `claude`).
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

Config note: the Phase 1 spec names `chat.max_input_chars` /
`chat.max_history_messages`; as built they are top-level `max_input_chars` /
`max_history_messages` in `config/jarvis.toml` (unchanged from the first build).

## 5. Data and storage

| Data | Where | Phase |
|---|---|---|
| Config (non-secret) | `config/jarvis.toml` (+ `jarvis.local.toml` git-ignored) | 1 |
| Secrets | Environment / `ant auth login` profile / Windows Credential Manager via `keyring` (later) | 1 |
| Sessions and messages | SQLite `%LOCALAPPDATA%\JARVIS\memory.db` (`sessions`, `messages`); kept in memory for the live chat and written through | 4 |
| Audit log | `logs/audit-YYYYMMDD.jsonl`, git-ignored, secrets redacted | 1 (basic), 3 (full) |
| Memory | Same file: `memories` + FTS5 index `memories_fts` (triggers keep it in sync); no vectors (ADR-0010) | 4 |
| Task state | Same SQLite DB | 6 |

## 6. Voice (Phase 2a + 2b as built)

Everything runs on the laptop: audio never leaves it, and only the transcript
text goes to the brain. Decisions and measurements: ADR-0006.

```
hold mic / Space ──voice.ptt_start──► Recorder (sounddevice, 16 kHz mono, ≤ max_record_s)
release ─────────voice.ptt_stop───► faster-whisper small (GPU float16, VAD on)
                                       │ transcript (text only)
                                       ▼
                                    same chat pipeline as typed text (qwen3:8b)
                                       │ chat.delta stream
                                       ▼
                       SentenceChunker (Markdown → speakable; code → "I've put
                       the code on screen"; first chunk may be a clause)
                                       ▼
                       Kokoro (CPU, onnxruntime) ─► 3-deep audio queue ─► Player
Esc / Stop speaking ──voice.stop_speaking──► drop queues + abort the output stream
```

| Stage | 2a as built | Notes |
|---|---|---|
| Capture | `sounddevice` InputStream, opened on `ptt_start`, closed on `ptt_stop`, the max-length timer, disconnect or window blur | Tries 16 kHz, else the device rate + linear resample. No always-on capture. |
| STT | faster-whisper 1.2.1 `small`, `device=auto` (CUDA float16, CPU int8 fallback), `beam_size 5`, `vad_filter`, `language="en"` | ~0.26–0.6 s for 4–5 s of speech on the RTX 4060. CPU int8: ~2.6 s. |
| TTS | kokoro-onnx 0.6.1, full-precision `kokoro-v1.0.onnx`, voice `bm_george` (en-gb), CPU, 8 intra-op threads, no spinning | RTF ~0.38; the int8 model was 10× slower on this CPU. |
| Playback | `sounddevice` OutputStream opened when a spoken reply begins, callback fed from a deque | Stop = clear queues + `abort()`: 9–26 ms measured. |
| Barge-in | Pressing PTT (or the PTT hotkey) or saying "Hey JARVIS" while JARVIS speaks stops speech, then cancels any running reply | 2b: audio stops 27–34 ms after the wake word is detected. |

**Latency (release → first audio):** ~0.95 s warm (median of 5), ~1.2 s on the
first press after startup: STT ~0.19–0.31 s + first LLM token ~0.15 s + first
clause ~0.04 s + Kokoro on that clause ~0.54 s. Measured per reply and logged
(`voice.spoken` → `timing_ms`). What makes it so:
- at startup (voice on): PortAudio (~0.75 s with 69 endpoints), Whisper, Kokoro,
  and qwen3:8b loaded with its system prompt + style examples pre-filled;
- while the mic is open, a small Whisper encoder pass each second keeps the
  laptop GPU clocked up (`voice.stt.keep_gpu_warm`; otherwise +~230 ms);
- Whisper without timestamps (beam 5); the first spoken chunk is a ≥ 3-word clause
  or breaks before but/so/because… after 40 characters; speech speed 1.15.

**VRAM budget (RTX 4060 Laptop, 8188 MiB):** qwen3:8b ~5.2 GB + Whisper small
float16 ~0.76 GB → 5.9–6.2 GB used while speaking. `medium` (~1.5 GB) would still
fit; Kokoro uses no VRAM.

**Models:** `models/` (git-ignored), fetched only by
`scripts/fetch-voice-models.ps1` from pinned official URLs and checked against
published SHA-256 / git blob hashes. The Bridge never downloads; if files are
missing, voice reports `voice_models_missing` with that command.

### Hands-free (Phase 2b, ADR-0007)

```
always-listening on ─┐ (Face toggle, Ctrl+Alt+M, or voice.wake.enabled; off by default)
                     ▼ only while a Face is connected
one InputStream ──► wake thread: 80 ms int16 frames ──► openWakeWord hey_jarvis (CPU)
  (shared with PTT)      │ ring buffer ≤ 2 s                    │ score ≥ 0.5 (0.8 while speaking)
                         │                                      ▼
                         │       stop speaking (barge-in) → cancel reply → chime
                         │                                      ▼
                         └──────► capture: 1 s pre-roll + frames; Silero VAD → end after
                                  700 ms silence (max 15 s; give up after 5 s of nothing)
                                                                ▼
                          faster-whisper → strip "Hey Jarvis" → same chat + TTS path
```

- `voice/wake.py`: `WakeEngine` is a pure frame-by-frame state machine (detect →
  capture → `Wake` / `Utterance` / `NoSpeech` events); `WakeRunner` feeds it from
  the shared stream on its own thread.
- Self-trigger guards while JARVIS speaks: the higher threshold; detections are
  ignored within 300 ms of a spoken chunk starting, and while JARVIS is saying
  "Jarvis" itself (the Speaker keeps each chunk's text and playback schedule).
- `voice/hotkeys.py`: pynput low-level hook, no admin; hold Ctrl+Alt+J = PTT,
  Ctrl+Alt+K = stop, Ctrl+Alt+M = listening on/off (`[voice.hotkeys]`).
- Measured (real models, fixture audio streamed in real time): wake → first
  audio 2.9–3.5 s, including ~2 s of saying the command and the 0.7 s silence
  wait; endpoint → first audio 0.67–0.78 s. Wake model: ~2–4 ms per 80 ms frame,
  ~5% of one core.
- Streaming STT was not needed and is not built.

## 7. Tools (Phase 3a as built, ADR-0008, ADR-0009)

```
 user turn
    │
    ▼
 Agent (brain/agent.py) ── tool schemas ──► model (qwen3:8b, think off)
    ▲                                          │ ToolCall(name, args)
    │                                          ▼
    │                      executor: validate args → permission engine
    │                        L1 run · L2 approval_request → Face card · L3 refuse
    │                                          │ run with timeout, audit tool.call
    │   untrusted results wrapped              ▼
    └──── <untrusted_content> … ◄──── web_search / web_fetch / get_time / open_url
          (at most 4 rounds, then answer without tools)
    │
    ▼ answer after web results
 grounding guard (brain/grounding.py): sentence by sentence, claims vs results
    ok → chat.delta + TTS │ fail → regenerate once │ fail again → drop the sentence
```

- `web_search` = ddgs news and web search in parallel, 5 s. It then reads the top
  pages itself through `web_fetch`'s guarded path: 2 good pages, a 4 s read budget
  and a skip-list.
- `web_fetch` = the SSRF guard (public IPs only, connect to the checked IP, each
  redirect re-checked) and trafilatura text extraction.
- Stop cancels the turn's task, whatever is running: the model stream, a search or
  a pending approval.
- A denied or unanswered approval ends the turn with a fixed line.

## 7a. Memory (Phase 4 as built, ADR-0010)

```
 memory.db (%LOCALAPPDATA%\JARVIS, WAL)      one worker thread owns the connection;
   sessions ─┬─ messages                      the event loop never runs a query
             └─ (deleted: messages go, the episode stays)
   memories (fact | preference | person | episode) ── FTS5 memories_fts (BM25)

 user turn
    │  recall (memory/service.py), ~1 ms
    ▼
     │  (waits first for the previous turn's extractor, if it's still running)
    ▼
 <memory> block: user name, then every live fact / preference / person note,
   pinned first, then newest; an episode only if the message points to the past
   (best FTS match, wrapped untrusted); cut to memory.recall_tokens (600), FTS
   ranking deciding only what to drop
    + fixed notes: first-person question → "answer only from <memory>…";
      paused → "Memory is paused…"
    │  sent as per-turn system text after the cached prefix and the date line
    ▼
 Agent (chat model; tools: web, time, open_url, memory_search)
    reply guards, in order: tool call written as text (anywhere; held, re-prompted
    once, else "Sorry, I tripped…") → grounding guard (web results, or for personal
    questions <memory> + the session) → save-claim filter (paused, web content, or a
    secret "remember" request)
    │  reply streams to the Face / TTS
    ▼  after the last token
 Extractor (memory/judge.py): one Ollama call, format = JSON schema, think off,
   temperature 0; sees ONLY the user's message + the live memory list
    → {save, kind, text, replaces_id, forget_ids}
    save: secrets refused · paused refused · duplicates skipped · replaces_id (live,
          same kind) or word overlap ≥ 0.5 → old row superseded_by new
          → memory.saved → Face chip "Remembered: … [Undo]"
    forget_ids (live only) → L2 approval card listing the exact rows → deleted
    a "remember …" request not kept → memory.not_saved → "Not saved: <reason>"

 background (low priority): episode writer, every minute
    idle ≥ 15 min (or deleted) and ≥ 4 new user turns, nothing streaming, voice idle,
    not paused → local model, think off → 2–4 dated sentences → kind=episode
    (a chat turn starting cancels it; retried later)
```

- Sessions persist: the list, titles, rename and history survive a restart; a refused
  or empty cancelled turn is never written.
- `memory.history_days` (0 = forever) prunes untouched chats hourly.
- The Memory panel (Face) is the user's view of all of it: search, kind filter, add,
  edit, pin, delete, export, pause.

## 7c. MCP servers and integrations (Phase 5a as built, ADR-0011)

```
 user turn ──► plan_turn (tools/turn.py, code only, < 2 ms)
                 │ unconnected integration ("check my Gmail")? → no tools + a fixed note;
                 │     reply held, claims dropped, missing parts added in code
                 │ file_intent? → built-ins + MCP group tools (≤ tools.max_exposed = 12),
                 │     a note that paths are relative to the sandbox
                 │ else → built-ins only (MCP untouched)
                 ▼
 Agent ── ToolCall(mcp_files_read_text_file) ──► executor
     validate (server's JSON schema) → path guard (sandbox, before approval)
       → permission engine (level from config/mcp.toml) → McpManager.call
                                                            │ stdio, one session
                                                            ▼
               node …\server-filesystem\dist\index.js <sandbox>  (Job Object child,
               env allowlist, cwd = sandbox, stderr → logs\mcp-files.log)
     ◄── text, capped at 8000 chars, untrusted (taints the turn)
```

- `jarvis/mcp/config.py`: loads `config/mcp.toml` and refuses secrets. Unlisted
  tools are hidden. `capabilities.json` holds the panel's on/off overrides.
- `jarvis/mcp/manager.py`: lazy start, health ping, restart backoff (3 in 5 min, then
  `failed`), env allowlist, rotating stderr log, clean close.
- `jarvis/mcp/bridge.py`: `McpTool` (name, sanitised description, schema, guard,
  flattening) and `McpToolset` (per-turn groups, the registry view).
- `jarvis/mcp/pathguard.py`: resolves a path and keeps it inside the sandbox.
- `jarvis/integrations.py`: the catalog, whole-phrase matching, the note, the claim
  guard and `complete()`.
- HTTP:
  - `GET /capabilities` gains `mcp.servers[]` and `integrations[]`, and each built-in
    gains `uses_network`;
  - `POST /capabilities/servers/{name}` `{enabled}` is new.
- The Face has a Capabilities panel (header button) with a confirmed switch per
  server.

## 7b. Computer control (Phase 3, preview)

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
  backend/jarvis/        # python package: app.py, config.py, brain/, voice/, tools/, audit
  models/                # voice model files, git-ignored, fetched by script
  backend/tests/
  frontend/              # vite + react + ts
  desktop/               # Tauri 2 app (Phase 5c): src-tauri/ (Rust, tauri.conf.json,
                         #   capabilities/, icons/); the webview loads frontend/dist
  config/jarvis.toml
  scripts/               # start-dev.ps1, check-env.ps1, fetch-voice-models.ps1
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
