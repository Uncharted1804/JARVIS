# JARVIS Environment Audit (Phase 0)

- Date: 2026-12-17
- Machine: HP OMEN by HP Gaming Laptop 16-xd0xxx (WORKGROUP, not domain-joined)
- Method: read-only PowerShell 5.1 and Claude Code CLI checks. Nothing was installed, upgraded or reconfigured.
- Secrets: no credential values were read or printed. Environment variables are reported only as "set" / "not set".

## 1. Summary

| Item | Found value | Meets JARVIS requirement? | Notes |
|---|---|---|---|
| OS | Windows 11 Home Single Language, 10.0.26300 (build 26300), 64-bit | yes | |
| PowerShell | 5.1.26100.10248 (Windows PowerShell) | n.a. | PowerShell 7 (`pwsh`) not checked or used |
| Running as admin | no | n.a. | Standard user session; some checks need admin (see §6) |
| Execution policy | CurrentUser RemoteSigned; Process Bypass (set by this session); others Undefined | n.a. | RemoteSigned is enough for local `scripts/*.ps1` |
| CPU | AMD Ryzen 7 7840HS w/ Radeon 780M, 8 cores / 16 threads, 3.8 GHz base | n.a. | |
| RAM | 16 GB installed, 15.3 GB usable | yes (borderline) | Exactly at the 16 GB recommendation; ~0.7 GB reserved for the iGPU |
| GPU (discrete) | NVIDIA GeForce RTX 4060 Laptop GPU, 8188 MiB VRAM, driver 610.91 (WDDM 32.0.16.1091) | n.a. | `Win32_VideoController` reports 4 GB because its field is 32-bit; `nvidia-smi` shows the real 8 GB |
| GPU (integrated) | AMD Radeon 780M, driver 32.0.11020.1002 | n.a. | |
| CUDA (driver) | `nvidia-smi`: CUDA UMD 13.3 | n.a. | The driver can also run CUDA 12 runtimes |
| CUDA toolkit | `nvcc` 12.1 (V12.1.105) | n.a. | Not needed by faster-whisper, which uses pip-installed CUDA libraries |
| Disk C: | 215.6 GB free (737 GB used) | yes | Only one fixed drive |
| Microphone | "Microphone Array (AMD Audio Device)", AudioEndpoint status OK | yes | Speaker: "Speaker (Realtek(R) Audio)", OK |
| Python 3.12+ | Real installs: 3.13 (`...\Programs\Python\Python313`), 3.14 (Python install manager, `...\Local\Python\pythoncore-3.14-64`). 3.12 is a Microsoft Store package. | yes | `python` on PATH runs **3.11.9**, not 3.12+ (see §5). uv will pick its own interpreter. |
| uv | not found | **no** | Missing for Phase 1 |
| pip | 24.0 (from Python 3.11) | n.a. | |
| Node.js | v24.15.0 | yes | 24.x is an LTS line, ≥ 20 |
| npm | 11.12.1 | yes | |
| pnpm | not found | n.a. | Not required |
| Git | 2.51.0.windows.2 | yes | |
| GitHub CLI `gh` | not found | n.a. (Phase 5) | `gh auth status` could not run |
| VS Code `code` | 1.146.0 (x64) | n.a. | |
| winget | v1.30.320 | n.a. | |
| Docker | 29.7.2 | n.a. | Not used by the plan |
| ffmpeg | not found | n.a. | Not needed by faster-whisper (it decodes audio with PyAV); may be useful later |
| Ollama | client 0.40.4, server not running | n.a. | Optional local provider (ADR-0003) |
| Claude Code | 2.1.351 | n.a. | |
| `ANTHROPIC_API_KEY` | not set (process and User scope) | **no** | |
| `ant` CLI | not found | **no** | So there is no `ant auth` profile either |
| api.anthropic.com:443 | TcpTestSucceeded = True | yes | |
| Port 8765 | free | yes | |
| Defender real-time protection | off (`RealTimeProtectionEnabled: False`) | n.a. | McAfee is registered as the antivirus; the WinDefend service is stopped |
| Controlled Folder Access | could not read (`Get-MpPreference` error 0x800106ba, Defender service not running) | n.a. | With Defender passive, Defender CFA is inactive. McAfee may have its own ransomware/folder protection. |
| BitLocker (C:) | could not read: access denied without admin | n.a. | |

## 2. Voice feasibility (estimate)

- Hardware: RTX 4060 Laptop GPU with 8 GB VRAM. The driver reports CUDA 13.3, which also runs CUDA 12 applications. 8 cores / 16 threads Ryzen 7 7840HS.
- faster-whisper on the GPU is realistic. **`small` or `medium` with `float16` / `int8_float16`** should run well within 8 GB. `large-v3` / `large-v3-turbo` would probably fit too, but should be benchmarked before relying on it.
- Requirement still to confirm in Phase 2: faster-whisper (CTranslate2) needs the CUDA 12 cuBLAS and cuDNN 9 libraries. These usually come from pip wheels (`nvidia-cublas-cu12`, `nvidia-cudnn-cu12`) rather than the system toolkit. The installed `nvcc` 12.1 toolkit is not required, and cuDNN was not checked.
- CPU fallback: `base` or `small` with `int8` is realistic on this 8-core CPU.
- VRAM is shared with whatever else uses the GPU (games, Ollama). Plan for the STT model to be unloaded or moved to the CPU when VRAM is tight.
- Microphone and speaker endpoints are present and OK. Indian English accuracy must still be tested on the user's voice.
- This is an estimate. Nothing was run or benchmarked.

## 3. Claude Code environment

- Version: 2.1.351 (Claude Code)
- MCP servers (`claude mcp list`): all are claude.ai connectors. None are defined in `~/.claude.json` (user or project scope) or in a project `.mcp.json`. No tools were called.

| Server | Transport | Status (registry vocabulary) |
|---|---|---|
| claude.ai Claude Docs | HTTP (api.anthropic.com) | connected |
| claude.ai Gmail | HTTP (gmailmcp.googleapis.com) | connected |
| claude.ai Microsoft 365 | HTTP (microsoft365.mcp.claude.com) | configured, unauthenticated ("Needs authentication") |
| claude.ai apify | HTTP (mcp.apify.com) | connected |
| claude.ai Indeed | HTTP (mcp.indeed.com) | connected |
| claude.ai Google Drive | HTTP (drivemcp.googleapis.com) | connected |

- Skills: there are no user skills in `~/.claude/skills/` and no project skills in `.claude/skills/`.
- Plugins (`claude plugin list`): built-in plugins only. Enabled: `cc-plugin-agents-md`, `cc-plugin-flag-gate`, `cc-plugin-flag`, `cc-plugin-plugin-authoring`, `cc-plugin-privacy`, `cc-plugin-telemetry`, `cc-plugin-verbs`. Disabled: `cc-plugin-you-should-know`.
- `~/.claude/settings.json` holds only `autoUpdatesChannel`, `agentPushNotifEnabled` and `theme`. It has no permission rules, hooks, env or MCP config. There is no `settings.local.json` and no project `.claude/settings*.json`.
- Nothing here counts as "verified working". No MCP tool was invoked during the audit.

## 4. Missing for Phase 1 (minimum)

| Item | State | Official source (do not install yet) |
|---|---|---|
| Python 3.12+ | **present** (3.13 and 3.14 real installs) | https://www.python.org/downloads/windows/ |
| uv | **missing** | https://docs.astral.sh/uv/getting-started/installation/ |
| Node.js LTS | **present** (v24.15.0) | https://nodejs.org/ |
| Git | **present** (2.51.0) | https://git-scm.com/download/win |
| Anthropic credential | **missing**: no `ANTHROPIC_API_KEY` and no `ant` CLI | Console account and API key: https://platform.claude.com/ |

Not required for Phase 1, but missing: `gh` (https://cli.github.com/), needed in Phase 5.

## 5. Surprises / things to know

1. **`python` on PATH is 3.11.9.** Python 3.11 and 3.10 come before 3.13 on PATH, and the `py` launcher defaults to 3.14. The project must not rely on bare `python`. Use `uv` with `requires-python = ">=3.12"` (uv can also manage its own Python), or `py -3.13`.
2. **Store Python.** `%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe` is a 0-byte App Execution Alias on PATH. It is not shadowing anything today, because real installs come first. The 3.12 entry in `py -0p` is a Microsoft Store package, not a python.org install.
3. **Defender is passive; McAfee is the active antivirus.** Defender real-time protection is off and the WinDefend service is stopped, so Controlled Folder Access status could not be read. McAfee's own protections (for example ransomware or folder guards) could later block JARVIS file tools or quarantine downloaded model files. Check McAfee's settings before Phase 3.
4. **RAM is exactly at the minimum** (15.3 GB usable). Running Docker, Ollama or a game alongside a local STT model plus the browser UI will be tight.
5. **Not admin, home edition, not domain-joined.** BitLocker status needs an elevated shell (`manage-bde -status C:`). The device does not look corporate-managed.
6. `~/.claude.json` has two project entries for this folder that differ only by drive-letter case (`C:/` and `c:/`). This is harmless, but it breaks PowerShell 5.1's `ConvertFrom-Json`.
7. The secret-like environment variable names present are `CLAUDE_CODE_MESSAGING_TOKEN` (set by Claude Code) and `TOKENIZERS_PARALLELISM`. Their values were not printed.

## 6. Commands that failed or could not run

| Command | Result |
|---|---|
| `uv --version`, `pnpm --version`, `gh --version`, `ffmpeg -version`, `ant --version` | not found |
| `gh auth status` | not run: `gh` not installed |
| `ant auth status` | not run: `ant` not installed |
| `ollama --version` | printed version with warning "could not connect to a running Ollama instance" |
| `Get-MpPreference` | error `0x800106ba` (Defender service not running) |
| `manage-bde -status C:` | "An attempt to access a required resource was denied … administrative rights" |
| `Get-BitLockerVolume -MountPoint C:` | Access denied |
| `Get-Content ~/.claude.json \| ConvertFrom-Json` | duplicate-key error (case-variant project paths); read instead with Python's `json` module, server names only |
