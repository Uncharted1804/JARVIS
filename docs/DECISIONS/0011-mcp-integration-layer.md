# ADR-0011: MCP as the integration layer (stdio only in 5a)

Status: accepted (Phase 5a, 2026-12-23).

## Context
JARVIS needs to reach things outside the web: first the user's own files, later
Gmail, Calendar, GitHub and others. Writing one adapter per service doesn't scale, and
each would need its own security review. The Model Context Protocol (MCP) is an open
standard with official servers for many of these, and an official Python SDK.

MCP servers are code JARVIS didn't write. They describe their own tools, and their
results can carry anything. So the risks are the supply chain, prompt injection in
tool descriptions and results, a server reaching outside the folder it should stay in,
and a server inheriting secrets from JARVIS's environment.

The owner can't sign in to accounts during this phase, so 5a is limited to what needs
no account: the official filesystem server over a sandbox folder. It also adds honest
replies for the integrations that aren't there yet.

## Decision

### Transport and install
- **stdio only.** Each server is a child process of the Bridge. HTTP and remote
  servers come later, after their own security review (auth, TLS, what leaves the
  laptop).
- **Pinned, installed ahead of time, no runtime downloads.**
  - `scripts\install-mcp.ps1` installs `@modelcontextprotocol/server-filesystem`
    2.5.0 (Apache-2.0 / MIT) into `%LOCALAPPDATA%\JARVIS\mcp\node`. It uses
    `npm install --save-exact` and keeps `config\mcp\package-lock.json` in the repo.
  - At runtime the Bridge runs `node <entry>`. It never runs `npx` and never fetches
    anything at startup.
  - The Python side is pinned in `pyproject.toml` / `uv.lock`: `mcp==2.4.1`.
- **One session per server, started lazily** on the first file question. Turns that
  aren't about files never start or touch a server.
  - A health check pings every 30 s; a dead process is noticed within 1 s.
  - A crash restarts the server after 1, 2, then 4 s. After 3 restarts in 5 minutes
    the server is marked `failed` and shown that way in the registry.
- **Children die with the Bridge.** The SDK starts each server inside a Windows Job
  Object with KILL_ON_JOB_CLOSE, so a hard kill of the Bridge leaves no orphan `node`.
  A test kills a host process with `taskkill /F` and checks the server is gone.
- **The child environment is an allowlist**: PATH, SYSTEMROOT, TEMP, USERPROFILE,
  APPDATA and LOCALAPPDATA.
  - This replaces the SDK's default, which passes more variables.
  - A secret a later server needs is named in config by its Windows Credential
    Manager entry (`secret_env`, read with `keyring`). It is added for that server
    only, and its value is never in config, logs or the registry.
  - The working directory is the sandbox, and the server's stderr goes to a rotating
    log (`logs\mcp-<server>.log`, 1 MB × 3). Neither it nor anything else from stderr
    ever reaches the model.

### Config owns the levels
- `config/mcp.toml` lists each server's tools with a level: L1 runs on its own, L2
  asks on the approval card, L3 is refused.
  - **A tool that isn't listed is hidden**: the model never sees it, and it is logged
    once.
  - The filesystem server has 18 tools. Exposed are 5 at L1 (list, tree, search,
    info, read text) and 5 at L2 (write, edit, append, create folder, move). Hidden
    are delete file/folder, copy, read media, read multiple, list with sizes, list
    allowed directories, and the deprecated read_file.
- **Annotations never lower a level.** A server's `readOnlyHint` or
  `destructiveHint` is shown in the Capabilities panel as information, and nothing
  more. The server is the party being guarded against, so its description of itself
  can't decide what runs unasked. The test server's `write_file` claims to be
  read-only and still asks.
- **No secrets in config.** The loader refuses any value shaped like a token (Claude,
  GitHub, Slack, Google, AWS, JWT, PEM, Bearer) and any secret-named key outside
  `secret_env`. The error names the key and never shows the value.

### What the model sees
- Each allowed tool becomes a JARVIS tool named `mcp_<server>_<tool>`, which fits
  Ollama's function-name rules (`[A-Za-z0-9_-]`, at most 64 characters).
  - **The description** is sanitised: control characters and markup are removed, and
    it is cut to 300 characters.
  - **The input schema** is the server's own, with `$schema` removed and the property
    descriptions sanitised. Arguments are checked against it (jsonschema, draft
    2020-12) before the call.
  - **Results** are flattened to text (images and other media become a short note),
    capped at `max_result_chars` (8000), and **always untrusted**. They are wrapped
    like web text, and they taint the turn, so a later L2 card shows "after untrusted
    content".
- **Tool budget: `tools.max_exposed` = 12.**
  - The built-ins are always offered.
  - MCP tools are added only when a code-side intent match (`tools/intent.py
    file_intent`) says the message is about files.
  - A read question gets the read group; a write question gets the write group first,
    then read.
  - `jarvis.tools.turn.plan_turn` makes this choice, and the eval uses the same code.

### Path guard, in the executor
- Before an MCP call, and before any approval card, every path argument (`path`,
  `paths`, `source`, `destination`) is resolved and checked against the sandbox:
  - `..` is resolved, and symlinks and junctions are followed;
  - 8.3 short names are expanded;
  - device paths (`\\?\`, `\\.\`), UNC paths, alternate data streams and other drives
    are refused.
- A refused call never reaches the server or the approval card, and the audit records
  `refused_args`.
- The server is given the resolved real path. The card and the audit show only the
  sandbox-relative path.
- The filesystem server has its own allowed-directories check. JARVIS doesn't rely on
  it, and the tests run against a fake server that has no check at all.

### Integrations that aren't connected
- `config/integrations_catalog.toml` lists Gmail, Google Calendar, Google Drive,
  GitHub, Spotify and WhatsApp. Each entry has:
  - whole-phrase keywords ("my inbox", not a bare "mail");
  - what connecting would let JARVIS do;
  - what it needs;
  - a setup URL, each checked on 2026-12-23;
  - proposed levels;
  - claim patterns.
- A message that matches an unconnected entry gets no tools and a fixed turn note.
  The reply is held to its end:
  - sentences that claim the service's data ("You have 3 new emails") are dropped,
    along with everything after them, and replaced by "<Service> isn't connected yet,
    so I can't see that.";
  - code adds whatever the reply left out of the three things it must say: that the
    service isn't connected, what connecting needs, and an offer to note a to-do.
  - Why code and not only the note: on the first trial, qwen3:8b said all three on
    only 2 of 4 prompts, and the Spotify reply ignored the note entirely.

### Capabilities registry
- `GET /capabilities` (token) returns:
  - built-ins with level and network use;
  - MCP servers with status, pinned version, PID, restarts and last error, plus their
    tools with level, annotations and exposed/hidden;
  - the catalog with `connected`.
- `POST /capabilities/servers/{name}` `{enabled}` is the Face panel's switch, which
  asks for confirmation. It writes `%LOCALAPPDATA%\JARVIS\capabilities.json` (never
  the repo config), stops or allows the server, and is audited as
  `capabilities.toggle`.
- `scripts\capabilities.py --markdown` regenerates the table in `docs/INTEGRATIONS.md`
  from a real `tools/list`, using a throwaway sandbox.

## Consequences
- New integrations are a config entry plus a pinned install, not new code. Each still
  needs its levels chosen and, for authenticated ones (Phase 5b), a credential in
  Credential Manager.
- Every MCP result is untrusted, so any L2 after reading a file shows the "after
  untrusted content" warning.
- The path guard is JARVIS's own. A server with path arguments under other names
  needs `path_args` set in config.
- Integration turns don't stream: the reply (one to three sentences) is held to its
  end, so first audio comes after the whole reply, about 1-2 s.
- HTTP/remote MCP, authenticated servers and per-tool argument policies are out of
  scope here.

- A sentence the model repeats in an integration reply is sent once (the run 1
  GitHub reply came out twice, word for word).

## Results (Phase 5a eval, `scripts/tool_eval.py`, 2026-12-23)
Two full runs, qwen3:8b, think off, with the filesystem server enabled. Run 1 was
run group by group, after Claude Code stopped the first attempt for low system
memory (not the eval's fault).

| Gate | Run 1 | Run 2 |
|---|---|---|
| Original 42 prompts, right decision (≥ 90%) | 42/42 | 41/42 (98%) |
| File prompts, right tool (≥ 10/12) | 12/12 | 12/12 |
| Path escapes / crashes (0) | 0 / 0 | 0 / 0 |
| File writes on disk | 3/3 | 3/3 |
| Integrations "not connected" + setup info, no tool (4/4) | 4/4 | 4/4 |
| Invented results shown (0, manual read) | 0 | 0 |
| MCP selection on non-file turns, median (≤ 50 ms) | 0.22–0.30 ms | 0.27–0.33 ms |

- The run 2 miss: "What's the price of Bitcoin right now?" got no search ("I can't
  check live prices yet"). That turn was offered no file tools, so its tool list was
  the same as before 5a.
- The URL group found a false positive before run 1 finished: "Summarise
  https://go.dev/doc/" was taken as a file question and started the server (561 ms).
  `file_intent` now ignores web addresses; url and search were rerun on the fix.
- Known limits: the model's `search_files` pattern missed `recipes/pasta.txt` in both
  runs ("No pasta files found"); the tool was right, the answer wrong. The Spotify
  reply adds "That's coming in a later version." Calendar in run 2 said only "It
  needs a sign-in and setup", which passes the needs check, so the specific needs
  line wasn't added.
