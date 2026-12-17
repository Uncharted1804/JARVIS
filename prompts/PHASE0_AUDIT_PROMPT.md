# Phase 0 — Environment audit + repo bootstrap (paste into Claude Code)

**Where to run:** On your Windows laptop, in PowerShell:

```powershell
cd C:\dev            # or wherever you keep projects
git clone https://github.com/Uncharted1804/JARVIS.git
cd JARVIS
claude
```

Then paste everything below the line.

---

You are helping me build JARVIS, a personal AI assistant for this Windows 11
laptop. This session is **Phase 0: a read-only environment audit plus a local
git bootstrap**. Do not build any application code in this session.

## Context
- The current folder already contains drafted docs: `README.md`, `ROADMAP.md`,
  `PROJECT_STATUS.md`, `CHANGELOG.md`, `SECURITY.md`, `.gitignore`,
  `.env.example`, `docs/ARCHITECTURE.md`, `docs/INTEGRATIONS.md`,
  `docs/SUGGESTIONS.md`, `docs/DECISIONS/0001-0004`, `prompts/`.
- Read `docs/ARCHITECTURE.md`, `docs/INTEGRATIONS.md`, and `SECURITY.md` first
  so you know what the audit needs to confirm. The planned stack is a Python
  3.12+ FastAPI backend managed with `uv`, a Vite + React + TypeScript
  frontend, and local voice (faster-whisper, openWakeWord/Porcupine,
  kokoro-onnx) later.

## Hard rules for this session
1. **Read-only on the system.** Do not install, upgrade, uninstall, or
   configure anything. Do not change PATH, registry, services, or settings.
   Do not run `claude mcp add/remove`, `npm i -g`, `winget install`, `pip
   install`, etc. If something is missing, *record it*.
2. **No secrets in output.** Never print the value of any environment variable
   that looks like a key/token/password (names containing KEY, TOKEN, SECRET,
   PASSWORD, AUTH). Report only "set" / "not set". Do not open or print
   `~/.claude/.credentials.json`, `.env` files, or credential stores. When
   reading `~/.claude.json` or settings files, report server names, commands,
   and transport only; redact `env` values and headers.
3. Do not overwrite existing docs except where this prompt says to update them.
4. Git: this folder is a clone of my private repo `Uncharted1804/JARVIS`.
   Commit locally. **Do not push** until I explicitly approve in this session.
5. **No Claude attribution in git.** Commit messages must not contain
   `Co-Authored-By: Claude`, "Generated with Claude Code", or any other
   AI/Claude trailer or footer. Commits are authored by me only.

## Part A — Inspect (use PowerShell; prefer built-in cmdlets)
Collect the following. If a command fails, record the error and move on.

1. **OS:** Windows edition, version, build (`Get-ComputerInfo -Property
   OsName,OsVersion,OsBuildNumber,OsArchitecture` or `winver`-equivalent),
   PowerShell version (`$PSVersionTable.PSVersion`), whether running as admin
   (just report it), execution policy (`Get-ExecutionPolicy -List`).
2. **Hardware:** CPU model, cores/threads (`Get-CimInstance
   Win32_Processor`), total RAM (`Win32_ComputerSystem`), GPU(s) with driver
   version and VRAM (`Win32_VideoController`; and `nvidia-smi` if present —
   report CUDA version it shows), disks with free space (`Get-PSDrive
   -PSProvider FileSystem`), audio input/output devices
   (`Get-CimInstance Win32_SoundDevice`; also note whether a microphone is
   listed under `Get-PnpDevice -Class AudioEndpoint` with status OK).
3. **Dev tools — version or "not found" for each:** `python --version`,
   `py -0p` (list all Pythons), `uv --version`, `pip --version`, `node
   --version`, `npm --version`, `pnpm --version`, `git --version`, `gh
   --version`, `code --version`, `winget --version`, `docker --version`,
   `nvcc --version`, `ffmpeg -version` (first line only), `ollama --version`.
   Also: is the Microsoft Store `python.exe` alias shadowing a real Python?
   (`Get-Command python -All`).
4. **GitHub CLI auth:** `gh auth status` — report only logged-in account name
   and scopes, not tokens.
5. **Claude Code:** `claude --version`; `claude mcp list` (report each server
   name and its connected/failed status); list user skills in
   `~/.claude/skills/` and project skills in `.claude/skills/` (names only);
   list plugins if your version supports `claude plugin list`; summarize
   `~/.claude/settings.json` permissions/hooks at a high level (no secrets).
   For each MCP server marked connected, do **not** call any of its tools —
   connection status is enough for now.
6. **Anthropic API credential presence (no values!):** report whether
   `ANTHROPIC_API_KEY` is set (yes/no); whether the `ant` CLI exists (`ant
   --version`) and, if it does, the output of `ant auth status` with any
   token-like strings redacted.
7. **Network sanity:** `Test-NetConnection api.anthropic.com -Port 443`
   (report TcpTestSucceeded only). Check port 8765 is free
   (`Get-NetTCPConnection -LocalPort 8765 -ErrorAction SilentlyContinue`).
8. **Security posture (read-only):** Windows Defender real-time protection
   on/off (`Get-MpComputerStatus | Select RealTimeProtectionEnabled`),
   BitLocker status of the system drive if readable without admin
   (`manage-bde -status C:` may need admin — record if denied), whether
   Controlled Folder Access is on (`Get-MpPreference |
   Select EnableControlledFolderAccess`) because it can block file tools later.

## Part B — Write `docs/ENVIRONMENT_AUDIT.md`
Structure:
1. Summary table: item · found value · meets JARVIS requirement? (yes/no/n.a.)
   · notes. Requirements: Windows 11; Python ≥ 3.12 (a real install, not the
   Store alias); uv present; Node ≥ 20 LTS; Git; ≥ 16 GB RAM recommended;
   ≥ 20 GB free disk; microphone present.
2. **Voice feasibility**: from GPU/VRAM/CUDA and CPU, state which
   faster-whisper size is realistic (GPU with CUDA 12 + ≥4 GB VRAM → `small`
   or `medium` on GPU; otherwise CPU int8 `base`/`small`). Mark as an estimate.
3. **Claude Code environment**: version, MCP servers with status, skills,
   plugins. Use the registry vocabulary: not installed / installed, not
   configured / configured, unauthenticated / connected / verified working
   (nothing is "verified working" in this audit).
4. **Missing for Phase 1** (minimum only): Python 3.12+, uv, Node LTS, Git,
   Anthropic credential. For each missing item give the official install
   source URL, but **do not install it**.
5. Anything surprising (e.g. Store Python alias, Controlled Folder Access,
   corporate-managed device, low disk).

## Part C — Update docs (small edits only)
- `docs/INTEGRATIONS.md`: replace `unknown (audit)` cells with real statuses
  and set "Last full audit" to today's date.
- `PROJECT_STATUS.md`: move "laptop audit" to done, list missing items under
  Blockers.
- `CHANGELOG.md`: add "Environment audit report" under Unreleased/Added.

## Part D — Git
1. Confirm `git remote -v` shows `Uncharted1804/JARVIS` and you're on `main`.
2. Run `git status` and show me the changed files. Confirm `.env`, `logs/`,
   `data/` are ignored and that no file contains a secret (grep the tree for
   `sk-ant-`, `ghp_`, `github_pat_`, `AKIA`, `-----BEGIN`; report matches by
   file path only; the docs mention these patterns as examples, which is fine).
3. Commit: `docs: Phase 0 environment audit` (no Claude co-author trailer or
   footer). Then run `git log -1 --format=%B` and confirm the message contains
   no `Co-Authored-By` line.
4. Show me `git show --stat HEAD` and **ask me before pushing**. Push only
   after I say yes.

## Acceptance criteria
- `docs/ENVIRONMENT_AUDIT.md` exists and covers Parts A1–A8.
- No secret values appear in the report, terminal output summary, or commit.
- Nothing was installed or reconfigured.
- One new commit on `main`, pushed only after my approval.

## What to send back to me
1. The full contents of `docs/ENVIRONMENT_AUDIT.md`.
2. The output of `git log --stat -1`.
3. Any command that failed, with its error.
