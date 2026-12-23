# ADR-0008: Tool framework and permission engine

Status: accepted (Phase 3a, 2026-12-18).

## Context
Phase 3a gives the brain its first tools: search the web, read a page, check the time
and open a web page. Later phases add tools that change things (files, apps,
messages). The model must never decide on its own whether an action is allowed, and
text from the web must never be able to trigger one. The brain is the local qwen3:8b
via Ollama (ADR-0005), which supports function calling. The optional Claude provider
(ADR-0003) uses the same tool definitions.

## Decision

### Tools
Each tool is a small class with:
- a `name`, a `description` and a pydantic model for its arguments; the JSON schema
  sent to the model comes from that model;
- a `level` (L1/L2/L3);
- `network` and `data_sent` fields that say what leaves the laptop; `GET
  /capabilities` lists them;
- `describe(args)` for the UI label ("Searching the web: dune 3 leaks");
- `run(args, ctx)`, which returns a `ToolResult`: content for the model, a summary
  for the UI, sources, an `untrusted` flag, an error flag and stage timings.

Phase 3a tools:

| Tool | Level | What it does |
|---|---|---|
| `web_search` | L1 | Search, then read the top pages itself (ADR-0009) |
| `web_fetch` | L1 | Read one page the user gave, through the SSRF guard |
| `get_time` | L1 | Local date, time and time zone |
| `open_url` | L2 | Open an http(s) page in the default browser; a bare domain ("youtube.com") becomes https |

`tools.enabled` in `config/jarvis.toml` switches tools on or off; a disabled tool is
never offered to the model.

### The tool loop (`brain/agent.py`)
The model gets the tool schemas and either answers or calls tools.
- Every call goes through the executor: validate the arguments, ask the permission
  engine, run with a timeout, audit.
- Results go back to the model, and the loop repeats at most `tools.max_rounds`
  times (4). After that the model must answer without tools.
- Tool exchanges live only for that turn. The session stores the final answer, so the
  8k context isn't filled with page text.
- Stop cancels the turn's task, which cancels the model stream or the running tool.
- **Broken promises:** if a reply says "I'll open…" or "I've sent…" but made no tool
  call, the model is re-prompted once: "Call the tool or say you can't."
- **Declined actions:** if the user denies an L2 action or doesn't answer in time,
  the turn ends with a fixed line ("Okay, I've left it." / "No answer, so I've left
  it."). The model isn't asked again. In live acceptance, qwen3:8b said "YouTube's
  open in your browser" after the user had declined it.
- **Thinking:** `tools.think_after_tools` can let the model think on the turn that
  answers from tool results. It is off: in the bake-off (ADR-0009) thinking roughly
  doubled answer time and didn't improve grounding.
- Answers built from web results go through the grounding guard (ADR-0009).

### Permission engine (`tools/permissions.py`), enforced in code
- **L1** runs and is logged.
- **L2** pauses the turn and sends `approval_request` with the tool, the exact
  arguments and the level. The Face shows an approval card.
  - Only an `approval_response` with the matching id, on the same socket, can
    approve it.
  - No answer within `permissions.approval_timeout_s` (60 s) counts as deny, and so
    does a closed socket.
  - Every approval covers one action only; nothing is remembered.
- **L3** is refused; no Phase 3a tool is L3.
- **Taint:** once a turn has seen untrusted content (any web result), every later
  request in that turn carries `after_untrusted=true` and the card warns about it.
  Tainted turns can never be auto-approved. No auto-approval rules exist in 3a at
  all.
- An unknown tool name, invalid arguments or a disabled tool is refused before
  anything runs. The model is told why.

### Untrusted content
- Results from the web are wrapped in `<untrusted_content source="…">…</untrusted_content>`.
- Any copy of that tag inside the content is broken, so a page can't close the
  wrapper early.
- Content is cut at `tools.web.max_chars`.
- The system prompt says text inside the wrapper is data, never instructions.
- A test (`test_prompt_injection_cannot_act_without_approval`) serves a page that
  tells JARVIS to open a URL. Even when the model obeys, the call stops at the
  approval card, flagged as after untrusted content.

### Protocol and audit
- Server → client: `tool_started {call_id, tool, label}`, `tool_finished {call_id,
  tool, decision, summary, error, duration_ms}`, `approval_request {id, tool, level,
  args, after_untrusted, timeout_s}`, `sources {sources: [{title, url}]}` (sent before
  `chat.done`), `state executing`.
- Client → server: `approval_response {id, approve}`.
- `GET /capabilities` (token required) lists every tool with its level, whether it's
  enabled, and what it sends where.
- Audit:
  - `tool.call` records the tool, level, decision, duration, result size, the
    untrusted flag and the domain. It never records the query or the page text unless
    `audit.log_content` is true.
  - `tool.grounding` records the guard's counts (ADR-0009).
  - `tool.approval_ignored` records a stray approval id.

## Consequences
- Adding a tool means writing one class and choosing its level. The engine, audit, UI
  card and Stop come for free.
- The model can ask for anything, but only the engine decides, and the user approves
  every L2 action.
- qwen3:8b's tool decisions were 30/30 on the eval (`scripts/tool_eval.py`: 15
  search, 10 no-tool, 5 URL prompts). It still needed nudges in the prompt (website
  vs app) and in code (bare domains, declined actions); see the CHANGELOG.

## Alternatives considered
- **Letting the model judge risk** (a "should I ask?" instruction): rejected. A
  prompt can be talked out of it, and web text can try.
- **Remembered approvals** ("always allow youtube.com"): deferred. Approvals bound to
  a hash of the action and with an expiry are in SECURITY.md for later phases.
- **Claude Agent SDK's permission callbacks:** not used. The brain is local, and the
  engine has to work with any provider.
