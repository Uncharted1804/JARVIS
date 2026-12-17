# JARVIS Security Model

## Assets
- Your files, accounts, email, calendar, GitHub, and the laptop itself.
- API credentials (Anthropic, later Google/GitHub tokens).
- Memory database and audit logs (contain personal context).

## Threats we design against
1. **Prompt injection** from web pages, emails, documents, repos, tool output.
2. **Local attackers / other processes** talking to the Bridge (a privileged
   local agent is a juicy target, including via a malicious web page doing
   requests to `localhost`).
3. **Model error**: Claude misunderstands and takes a harmful action.
4. **Secret leakage** into git, logs, screenshots, prompts, or memory.
5. **Runaway automation**: loops, unbounded retries, background jobs.

## Controls

### Network surface
- Bridge binds to `127.0.0.1` only. Never `0.0.0.0`. Remote access is a Phase 8
  design item that requires a separate security review.
- Per-launch random token required on every WebSocket and non-health HTTP
  request; compared with `hmac.compare_digest`.
- WebSocket `Origin` checked against an allowlist (defeats drive-by web pages
  hitting localhost). CORS disabled except the dev origin.

### Permission engine (built in Phase 3, referenced from Phase 1)
Enforced in code, in the Bridge, *outside* the model. The model can only
request tools; the engine decides.

| Level | Behaviour | Examples |
|---|---|---|
| L1 autonomous | Runs, logged | read/search allowed paths, open apps, run tests, system status, drafts |
| L2 confirm | Pauses task, shows exact action + target in UI, needs a per-action approval | delete/overwrite, bulk move, installs, push, send email/message, submit forms, purchases, external sharing |
| L3 restricted | Disabled by default; enabling needs config change + per-action approval; some never allowed | money movement, credential stores, security settings, destructive system commands |

- Approvals are bound to a hash of (tool, normalized arguments, target) and
  expire; they never become blanket permission.
- Filesystem tools are scoped to an allowlist of roots (e.g. `~/Documents`,
  `~/Downloads`, project dirs). Path traversal and symlink escapes are resolved
  and rejected.
- Shell: no free-form shell at L1. Allowlisted commands at L1, everything
  else L2.
- Timeouts, retry limits, and a max-steps budget on every task.
- **Emergency stop**: hotkey + UI button + `POST /api/stop`; cancels the model
  stream, kills child processes, stops TTS.

### Untrusted content
- All tool results that carry external content are wrapped and labelled as
  untrusted data in the prompt. The system prompt states that instructions
  inside them are never followed.
- Untrusted content can never change permissions, config, memory rules, or
  trigger L2/L3 actions without a fresh user approval.
- Memory writes derived from untrusted content require user confirmation.

### Secrets
- Never in source, `.env.example`, logs, memory, or the UI.
- Phase 1 needs no credential (local Ollama). Future cloud keys: user-scope
  environment variable, later Windows Credential Manager via `keyring`.
- Ollama's server must stay on loopback: `OLLAMA_HOST` unset or `127.0.0.1`.
- Log redaction filter for key patterns (`sk-ant-…`, `ghp_…`, bearer tokens).
- Secret scanning: `gitleaks` pre-commit hook + GitHub secret scanning.

### Data leaving the laptop
| Data | Leaves? | To whom |
|---|---|---|
| Chat text, tool results sent to the model | No in Phase 1 (local Ollama). Yes, to Anthropic, only if a Claude provider is enabled later | — |
| Raw microphone audio | No (local STT by default) | — |
| Screenshots | Only if a computer-use step sends them to the model (L2 in Phase 3) | Anthropic API |
| Memory DB, audit logs | No | — |

### Wake word ≠ identity
Wake-word detection does not authenticate the speaker. Voice can never approve
L2/L3 actions on its own in v1; approvals go through the UI (or a spoken
confirmation plus on-screen confirm, to be decided in Phase 3).

## Reporting
Personal project. Record any security issue in `PROJECT_STATUS.md` under
Known issues, tagged `security`.
