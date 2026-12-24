# JARVIS

A personal, voice-first AI operating system for a Windows 11 laptop, powered by
a local LLM (Ollama) with an optional Claude upgrade path. It understands instructions, plans, asks for approval when needed,
acts through permissioned tools, verifies results, and reports honestly.

> Status: Phases 0–4 and 3a.1 are in `main` (local chat on Ollama, voice with
> "Hey JARVIS", web tools behind a permission engine, persistent memory). Phase 5a
> (MCP: files in a sandbox folder) is merged; 5a.1 hardening is merged; Phase 5c
> (the desktop app) is built on `feat/phase5c-desktop-app`.
> See [PROJECT_STATUS.md](PROJECT_STATUS.md).

## Docs
- [Architecture](docs/ARCHITECTURE.md)
- [Roadmap](ROADMAP.md)
- [Security model](SECURITY.md)
- [Integration registry](docs/INTEGRATIONS.md)
- [Suggestions backlog](docs/SUGGESTIONS.md)
- [Decisions (ADRs)](docs/DECISIONS/)

## Quick start

## Brain and credentials
Phase 1 uses a local model through Ollama, so there is no API key and no
cost, and chats never leave the laptop. A Claude provider exists in the code
but is optional and dormant: implemented, not verified live, not used by
default. It needs a Claude Console API account (a claude.ai subscription does
not cover it). Never commit keys; see [SECURITY.md](SECURITY.md).

### 1. Prerequisites
- [uv](https://docs.astral.sh/uv/getting-started/installation/). It provides
  Python 3.13 for the project; don't rely on bare `python`, which is 3.11 on
  this laptop.
- [Node.js LTS](https://nodejs.org/) (v20 or newer) with npm
- Git
- [Ollama](https://ollama.com/download) running (the Ollama app), with the model pulled:
  ```powershell
  ollama pull qwen3:8b
  ```
  (~5.2 GB, one time). Leave `OLLAMA_HOST` unset or on `127.0.0.1` so Ollama
  is not reachable from the network.

Check them with `powershell -ExecutionPolicy Bypass -File scripts\check-env.ps1`.
It prints versions, the configured provider and model, whether Ollama answers,
whether the model is pulled, and warns if `OLLAMA_HOST` is not loopback. A
Claude credential is checked (yes/no only) only when the provider is `claude`.

### 2. Optional: Claude provider (not needed by default)
Install the optional extra with `uv sync --extra claude` and set
`provider = "claude"` and a `claude-*` model (see Configuration). The Claude provider
calls the Claude API and needs a **Claude Console** account (pay per
use). This is separate from claude.ai: a Pro/Max subscription does not power
the JARVIS runtime.

1. **Preferred:** install Anthropic's `ant` CLI (see the
   [CLI quickstart](https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart)),
   then run `ant auth login` in your own terminal and approve the sign-in in the
   browser tab it opens. No key to copy. The SDK picks up the profile automatically.
2. **Or:** create an API key in the Console and set it as a *user* environment
   variable (System Properties → Environment Variables → User variables →
   `ANTHROPIC_API_KEY`), then open a new terminal.

Never put a key in a file in this repo, `.env`, or `config/`. See
[SECURITY.md](SECURITY.md).

### 3. Run
```powershell
powershell -ExecutionPolicy Bypass -File scripts\start-dev.ps1
```
The script installs project-local dependencies (`uv sync`, `npm ci`), checks
that Ollama answers on `127.0.0.1:11434` (it exits with "Start the Ollama app"
if not; it never installs or launches Ollama), starts the
Bridge on `http://127.0.0.1:8765`, waits for `/health`, starts the UI on
`http://127.0.0.1:5173` and opens the browser. **Ctrl+C stops both.** It needs
no admin rights and does not change your execution policy; the `-ExecutionPolicy
Bypass` flag applies to that one invocation only. Options: `-NoBrowser`, `-SkipInstall`.

The UI gets the Bridge's per-launch token through `VITE_JARVIS_TOKEN`, set only
in the Vite child process. This is a **dev-only** mechanism. The Face sends the token
as the WebSocket's first message, never in the URL. The desktop app hands it over
through a command instead (below).

Run the Bridge alone with `uv run python -m jarvis`.

### 3b. The desktop app (Phase 5c, ADR-0012)
JARVIS as a Windows app on top of the desktop (not a shell replacement).
- **It starts at sign-in** and opens the Face full screen. It starts and supervises
  the Bridge itself.
- **Close hides it to the tray.** "Hey JARVIS" and Ctrl+Alt+J/K/M keep working. While
  it listens or answers, a small orb shows in the corner, and clicking it brings
  JARVIS back.
- **`Ctrl+Alt+Shift+J`** shows JARVIS from anywhere (configurable; if another app
  holds it, `Ctrl+Alt+Shift+Space` is used instead).
- **Links and pages it opens** (from the Face or the `open_url` tool) stay open when you
  quit JARVIS.
- **`Esc` or the tray** switches between full screen and a window.
- **Quit** (in the tray) stops the Bridge and everything it started.

**Prerequisites:** those above, plus Rust (stable, MSVC) with the Visual Studio C++ build
tools and the Windows SDK ([Tauri's prerequisites](https://v2.tauri.app/start/prerequisites/)).
WebView2 is already part of Windows 11.

**Build and install** (per user, no admin):
```powershell
cd frontend; npm ci; cd ..\desktop; npm ci
npm run tauri build        # builds frontend\dist, then the app and the installer
# installer: desktop\src-tauri\target\release\bundle\nsis\JARVIS_0.1.0_x64-setup.exe
```
Run the installer. It installs into `%LOCALAPPDATA%\JARVIS` (per user, beside JARVIS's
data), and the first launch turns on "Start at sign-in". The installer isn't signed yet, so SmartScreen may
ask you to confirm ("More info", then "Run anyway").
- **Update:** build again and run the new installer over the old one. Your settings in
  `%LOCALAPPDATA%\JARVIS\desktop.json` are kept.
- **Uninstall:** Settings, then Apps, then JARVIS, then Uninstall. It also removes the
  sign-in entry. `%LOCALAPPDATA%\JARVIS` (logs, memory.db, settings) is left in place,
  so delete it yourself if you want it gone.

**Settings** (`%LOCALAPPDATA%\JARVIS\desktop.json`; every field is optional):
```json
{
  "repo_root": "C:\\Users\\you\\Desktop\\JARVIS",
  "uv_path": null,
  "summon_hotkey": "Ctrl+Alt+Shift+J",
  "start_hidden_at_sign_in": false,
  "fullscreen": true,
  "orb_corner": "bottom-right",
  "webview_gpu": true
}
```
- **`repo_root`:** the app runs the Bridge from this checkout with
  `uv run python -m jarvis`. The default is the folder the app was built from.
- **`uv_path`:** set it only if uv isn't on PATH or in `%USERPROFILE%\.local\bin`.
- **`webview_gpu`:** on by default (~230 MB private while hidden). Off saves ~75 MB but
  costs CPU while the HUD is visible.
- **`summon_hotkey`:** it can't be one of the Bridge's keys. If another app already
  holds it, `Ctrl+Alt+Shift+Space` is tried; if that's taken too, the tray tooltip
  says so, and you pick another key here.
- The app writes back only the fields you (or it) changed from the defaults. Notepad's
  "UTF-8 with BOM" is fine.

**Problems:**
- The app's log is `%LOCALAPPDATA%\JARVIS\logs\desktop.log`, and the Bridge's output
  is `logs\bridge.log` beside it.
- If port 8765 is busy (usually `start-dev.ps1` is running), the app says so and
  starts no second Bridge. Stop the other one, then press Restart Bridge.
- If Ollama isn't up yet, the app shows "Waiting for Ollama…" until it is. It never
  starts Ollama itself.

**Dev:** `cd desktop; npm run tauri dev` runs the app against the Vite dev server.
The browser path (`start-dev.ps1`) keeps working.

### 4. Voice (push-to-talk)
Download the voice models once (~800 MB, from pinned official URLs, verified
against published hashes; the Bridge never downloads by itself):
```powershell
powershell -ExecutionPolicy Bypass -File scripts\fetch-voice-models.ps1
```
For speech recognition on the NVIDIA GPU, install the CUDA libraries into the
project's `.venv` (~2 GB; skip this if you have the CUDA 12 toolkit on PATH;
without either, speech recognition uses the CPU and takes ~2.5 s instead of ~0.3 s):
```powershell
uv sync --extra voice-gpu
```
`scripts\check-env.ps1` shows whether the models, the GPU libraries and your
mic/speaker are found.

Using it:
- **Hold** the mic button under the reactor, or **hold Space** while the cursor
  is not in the text box. Speak, then release. The transcript appears as your
  message and JARVIS answers on screen and out loud.
- **Esc** or **Stop speaking** silences it; the text reply keeps going. **Stop**
  cancels both. Pressing the mic while JARVIS speaks interrupts it.
- **Voice / Text** in the header: in Text mode replies are not spoken.
- The mic is open only while you hold the button or key (max 30 s); audio is
  never saved (see [SECURITY.md](SECURITY.md)).

If the banner says the mic is blocked: Windows Settings → Privacy & security →
Microphone → turn on "Microphone access" and "Let desktop apps access your
microphone". If it says the mic sends pure silence, it is muted (mute key, or
Settings → System → Sound → Input), or pick another device:
```toml
# config/jarvis.local.toml
[voice]
input_device = "Headset"        # part of the device name, see check-env
output_device = ""              # "" = Windows default
[voice.stt]
model = "small"                 # base | small | medium
[voice.tts]
voice = "bm_george"             # British: bm_george, bm_lewis, bm_daniel, bf_emma, ...
speed = 1.15                    # 0.5-2.0
```
Set `[voice] enabled = false` to turn voice off.

### 5. Hands-free: "Hey JARVIS", hotkeys
**Always-listening is off by default.** Turn it on with the **Always listening**
switch under the mic, with **Ctrl+Alt+M** anywhere, or at startup:
```toml
# config/jarvis.local.toml
[voice.wake]
enabled = true                  # threshold, cooldown_s, end_silence_ms, ... in jarvis.toml
```
Then say **"Hey JARVIS"**, wait for the soft chime (or just keep talking), and
ask. JARVIS answers after ~0.7 s of silence. Saying "Hey JARVIS" while it speaks
interrupts it and listens to your new question.

Privacy while it is on:
- A red **Mic on · Listening for "Hey JARVIS"** badge stays in the header (click
  it to switch off), and Windows shows its mic-in-use icon.
- The mic is open only while the Face is open: closing the tab closes it.
- Audio stays in memory: the last ≤ 2 s, plus the command after the wake word.
  It is never saved or logged.
- The wake word only starts listening. It is not a password and approves nothing
  ([SECURITY.md](SECURITY.md)).
- Wake-word models are fetched by the same `fetch-voice-models.ps1`. They are
  CC BY-NC-SA 4.0, so personal use only.

System-wide hotkeys (work while the browser is in the background; no admin
rights):

| Keys | Action |
|---|---|
| hold **Ctrl+Alt+J** | push-to-talk |
| **Ctrl+Alt+K** | stop speaking / cancel the reply |
| **Ctrl+Alt+M** | always-listening on/off |

Change them in `[voice.hotkeys]`; `enabled = false` removes the keyboard hook.
To check detection on your voice and room: `uv run python scripts\wake_spike.py recall`
(say it 10 times when prompted), `... false 300` (talk or play a video), `... self`
(JARVIS's voice through the laptop speakers).

### Persona
JARVIS's manner comes from `config/system_prompt.md` plus the short style examples
in `config/persona_examples.toml` (sent before every chat, never shown or saved).
Your name is `[persona] user_name` in `config/jarvis.toml` (or override it in
`jarvis.local.toml`).

### Configuration
`config/jarvis.toml` holds the `[llm]` table (provider `ollama`, model
`qwen3:8b`, `base_url`, `think`, `num_ctx`, `keep_alive`, `request_timeout_s`;
`effort`/`max_tokens` apply to Claude only), Claude prices and the daily spend
cap (enforced only for the paid Claude provider), allowed UI origins and history
length. Override settings in `config/jarvis.local.toml` (git-ignored) or with
`JARVIS_*` environment variables (nested with `__`, e.g. `JARVIS_LLM__MODEL`).

Switch model (any model you have pulled):
```toml
# config/jarvis.local.toml
[llm]
model = "qwen3:4b-instruct"
```
Switch provider to Claude (after `uv sync --extra claude` and `ant auth login`):
```toml
[llm]
provider = "claude"
model = "claude-opus-5-5"
```
The Bridge refuses to start on a non-loopback host, and refuses an
`llm.base_url` that is not loopback: chats are never sent to a remote Ollama.

The audit log goes to `logs/audit-YYYYMMDD.jsonl` (git-ignored). It records
events and token counts (plus tokens/s for Ollama, cost for Claude), and never
message text unless you set `[audit] log_content = true`.

### Tests
```powershell
uv run pytest                      # backend; fake provider and mocked Ollama, no network
uv run ruff check backend; uv run ruff format --check backend
$env:JARVIS_LIVE_TESTS = "1"; uv run pytest -m live   # real Ollama, Whisper, Kokoro; Claude test skips
$env:JARVIS_VOICE_LIVE = "1"; uv run pytest -m live    # also the real speaker and microphone
uv sync --extra claude; uv run pytest backend/tests/test_claude_provider.py; uv sync  # optional
cd frontend; npm run lint; npm test; npm run build
```
