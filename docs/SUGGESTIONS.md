# JARVIS Suggestions Backlog

Format: idea · benefit · approach · cost/deps · privacy · priority · when · status.

| # | Idea | Benefit | Approach | Cost / deps | Privacy | Priority | When | Status |
|---|---|---|---|---|---|---|---|---|
| S1 | Python Bridge instead of Node | One runtime for voice, UIA, and Claude | FastAPI + asyncio | none | neutral | essential | P1 | adopted (ADR-0002) |
| S2 | Token/speed meter in the UI | See model load and speed; becomes a cost meter if a paid provider is added | Ollama `eval_count`/durations | none | local | high | P1 | planned |
| S3 | Prompt caching for the system prompt and tool list | Cuts repeated input cost a lot in long chats/agent loops | `cache_control` on stable prefix | none | neutral | high | P1/P3 | planned |
| S4 | Origin check + per-launch token on localhost WS | Blocks drive-by web pages from driving JARVIS | Starlette middleware | none | improves | essential | P1 | adopted (Phase 1) |
| S5 | Desktop shell with Tauri (instead of a browser tab) | Tray icon, global hotkey, autostart, always-on-top HUD | Tauri 2 wrapping the Vite app, Bridge as sidecar. Also replaces the Phase 1 dev-only token handoff (`VITE_JARVIS_TOKEN` inlined into the Vite dev bundle) with a sidecar handoff that never puts the token in a served file | Rust toolchain | improves | medium | P8 (maybe P2 for hotkey) | idea |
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
