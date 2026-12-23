# Phase 5c: JARVIS as a Windows desktop app (paste into Claude Code)

Work in `C:\Users\shaur\Desktop\JARVIS`. Run `git checkout main` and `git pull` (PR #10 is merged),
then create `feat/phase5c-desktop-app`.

## Objective
JARVIS currently needs PowerShell (`scripts\start-dev.ps1`) and a browser tab. The owner wants it to
behave like part of the machine: sign in to Windows, and JARVIS is there.

Phase 5c packages the existing Face and Bridge as a **native Windows app built with Tauri 2**. It
sits **on top of Windows; it does not replace the shell.** Windows 11 Home has no supported way to
replace Explorer, and a crash must never leave the owner without a desktop.

When the phase is done:
- **At sign-in**, JARVIS starts on its own and opens a full-screen HUD (the current Face). It starts
  and supervises the Bridge itself. No terminal and no browser are involved.
- **Closing the window** hides JARVIS to the tray. The Bridge keeps running, and "Hey JARVIS" and
  the existing hotkeys keep working from any app.
- **A small always-on-top orb** shows JARVIS's state (listening, thinking, speaking) while the main
  window is hidden.
- **A summon hotkey** shows and focuses JARVIS from anywhere.
- **One instance only.** Launching it again focuses the running one.
- **Quit** (tray menu) stops the Bridge and every child process, including the MCP filesystem
  server.
- **Low-memory protection.** If committed memory climbs past a threshold, the Bridge unloads the
  Ollama model early. This replaces the manual `ollama stop` step from 5a.1. The owner chose not to
  change Ollama's own settings.

The UI redesign is **not** part of this phase. Reuse the current Face as it is. The HUD design
canvas comes later.

## Research first (current docs only; don't guess)
- Tauri 2.x (2.13 was current when this was written):
  - https://v2.tauri.app/start/prerequisites/ for Windows: Rust via rustup, Microsoft C++ Build
    Tools (the "Desktop development with C++" workload), and WebView2, which Windows 11 already
    has.
  - Plugins, checked against crates.io and npm: `tauri-plugin-autostart`,
    `tauri-plugin-single-instance`, `tauri-plugin-global-shortcut`. Check the tray API in Tauri
    2's docs.
  - Find out the WebView origin Tauri 2 uses on Windows (`http://tauri.localhost` by default,
    depending on `useHttpsScheme`). The Bridge's Origin allowlist must accept exactly that origin
    and nothing broader.
  - The Tauri 2 security model: capabilities, permissions and CSP.
- Ollama's documented way to unload a model (a request with `keep_alive: 0`, or the equivalent in
  the installed `ollama` Python client). Use the documented API only.

### Prerequisites the owner installs
Check what's already installed (rustc, cargo, MSVC `cl.exe`/link, WebView2) and report it. If
something is missing, **stop and give the owner the exact official install steps.** The C++ Build
Tools installer needs a UAC prompt, which only the owner can approve. Don't run an installer that
needs admin rights yourself.

## Design

### 1. Layout
- `desktop/`: the Tauri app.
  - `src-tauri/`: Rust, `tauri.conf.json`, capabilities, icons.
  - The webview loads the **existing `frontend/` build**. Point Tauri's `frontendDist` and
    `devUrl` at it rather than copying the code.
- In dev, `npm run tauri dev` uses the Vite dev server. In release, the built `frontend/dist` is
  bundled. Keep `scripts\start-dev.ps1` and the browser path working.

### 2. Bridge supervision (Rust side)
- Start the Bridge from Rust with `std::process::Command`, not from JavaScript. Use the same command
  start-dev uses (`uv run …` from the repo root). The repo root comes from app config, with a
  sensible default and a clear error if it's wrong.
- **The Bridge must die with the app**, even if the app crashes or is killed. On Windows, put it in
  a Job Object with KILL_ON_JOB_CLOSE (use a maintained crate or the windows crate, and say which).
  The MCP children inherit the Bridge's job handling. Test it with `taskkill /F` on the app process,
  then check that no python, uv or node processes from the repo remain.
- Wait for `/health`, then read the per-launch token file and hand the token to the webview through
  a Tauri **command** (e.g. `bridge_config()` returning url and token).
  - Never bake the token into the bundle.
  - Never put it in the URL.
  - Never log it.
  - Update `useBridge.ts` to prefer the Tauri command when running inside Tauri, and fall back to
    `VITE_JARVIS_TOKEN` in the browser.
- If the Bridge exits unexpectedly, restart it with backoff (at most 3 tries in 2 minutes). Then
  show a clear error screen in the window with a "Restart Bridge" button, and record the reason in
  the app log.
- If port 8765 is already in use (e.g. start-dev is running), show a clear message. Don't start a
  second Bridge.

### 3. Windows behaviour
- **Startup window:** borderless full screen on the primary monitor. `Esc` or a tray item switches
  between full screen and a normal window. The choice is remembered.
- **Close button:** hides to the tray instead of quitting. Show a one-time toast that JARVIS is
  still running in the tray.
- **Tray menu:** Show JARVIS, Hide, Mute mic (the existing mute), Start at sign-in (checkbox),
  Quit.
- **Summon hotkey:** configurable, default `Ctrl+Alt+Space`.
  - Registered through Tauri's global-shortcut plugin.
  - It must not clash with the existing pynput hotkeys (Ctrl+Alt+J, K, M). Report what's
    registered where.
  - If registration fails because another app owns the shortcut, show that in the tray tooltip and
    the log. Don't crash.
- **Single instance:** a second launch focuses the existing window and exits.
- **Autostart:** use the autostart plugin, which writes a per-user Run entry (no admin).
  - Enabled after the owner's first launch, because the owner asked for start-at-sign-in.
  - The tray checkbox turns it off.
  - Starting at sign-in opens the full-screen HUD. Add a `--hidden` flag for "start in tray"
    (configurable).
- **Orb overlay:** a second, small, frameless, transparent, always-on-top window in a screen corner
  (configurable).
  - It's visible only while the main window is hidden **and** JARVIS is listening, thinking or
    speaking.
  - It shows state with a simple animated circle. Reuse the Reactor component's styling if
    practical.
  - Clicking it shows the main window. It never takes keyboard focus.

### 4. Always-on voice while hidden
- Today the mic and wake word run only while a Face is connected. In the app, the hidden main
  window **stays connected** (don't destroy the webview when hiding), so behaviour doesn't change.
- Check that WebView2 doesn't throttle the hidden window's WebSocket or audio-state updates enough
  to break barge-in or the orb. If it does, fix that (e.g. keep the window alive off-screen, or
  move the state the orb needs to a Rust-side event).
- Measure: after 10 minutes hidden, the wake-word pipeline still reacts (use the existing Kokoro
  fixture or wake-spike tooling, with no mic needed), and the orb's state updates arrive within
  200 ms.

### 5. Low-memory protection (Bridge side, testable)
- A small monitor in the Bridge reads committed memory and the commit limit (Windows
  `GetPerformanceInfo` or `GlobalMemoryStatusEx` via ctypes, with no new dependency) every 15 s.
- Above `system.memory_unload_pct` (default 85), and only when no reply is streaming:
  - unload the Ollama model through the documented API
  - send a `system_notice` WS event ("Freed memory by unloading the model. The next reply will be
    a bit slower.")
  - audit `system.memory_unload` (counts only)
- Wait at least 5 minutes before unloading again.
- Never touch Ollama's settings or environment.
- Tests use a fake reader and a fake Ollama client.

### 6. Security
- **Tauri capabilities:** minimal. The webview gets only the plugins it needs (no fs, shell or
  http plugin for the webview) and only the app's own commands (`bridge_config`, window and tray
  helpers).
- **CSP:**
  - `default-src 'self'`
  - `connect-src` only `http://127.0.0.1:8765` and `ws://127.0.0.1:8765`
  - no remote scripts
  - no `unsafe-eval`
- The webview never navigates to remote URLs. Links open in the default browser.
- Devtools are off in release builds.
- No auto-updater in this phase.
- The Bridge Origin allowlist gains exactly the Tauri origin, with a test.
- The app log (`%LOCALAPPDATA%\JARVIS\logs\desktop.log`, rotating) contains no tokens, no message
  content and no transcripts.

## Build and packaging
- `npm run tauri build` produces a per-user NSIS installer (no admin), plus the exe.
- Document how to install, update (re-run the installer) and uninstall. Uninstall must remove the
  autostart entry.
- Measure:
  - installer size
  - app RAM when idle, excluding the Bridge. Gate: at most 250 MB private memory with the window
    hidden.
  - app cold-start time to "Bridge healthy + Face connected"

## Tests and acceptance
These are automated, so you can verify them yourself:
1. Rust unit tests: config parsing, the restart backoff, and token handling (never in logs).
2. Bridge tests: the Tauri origin is accepted and other origins are rejected; the memory monitor
   (threshold, cooldown, never mid-stream, notice event, audit).
3. A `--self-test` mode for the built app. It launches, starts the Bridge, waits for the Face to
   report "connected" through a Tauri command, hides the window, confirms the WS stays connected
   for 60 s, then quits, and exits 0 only if no child processes remain. Run it 3 times.
4. Kill the app with `taskkill /F` during the self-test, and show that no repo python, uv or node
   processes remain.
5. A second launch while it's running: the self-test log shows focus handed to the first instance,
   and the second exits.
6. The full backend suite, frontend suite, ruff, tsc, lint and build, plus `cargo clippy -D warnings`
   and `cargo test`.
7. Check committed memory before heavy steps. Stop if it's still above 90% after unloading the
   model.

### Owner checks (list them at the end; don't block on them)
- Sign out and back in: JARVIS opens full screen by itself.
- Close it: the tray icon is there, and "Hey JARVIS" and Ctrl+Alt+J still work, with the orb
  showing.
- The summon hotkey brings it back.
- Quit from the tray: the Bridge is gone.

## Docs
- ADR-0012: the desktop app. Cover:
  - Tauri over Electron (memory footprint; this machine hit memory limits in 5a.1)
  - on top of Windows, not a shell replacement
  - Rust-side Bridge supervision with a Job Object
  - the token handoff via a command
  - the CSP and capabilities
- Update:
  - ARCHITECTURE (process diagram: app → Bridge → MCP children; webview → Bridge over loopback)
  - SECURITY (the app's attack surface)
  - README (install and run, both the app and the dev path)
  - ROADMAP (5c), PROJECT_STATUS, CHANGELOG
  - SUGGESTIONS: an item for the HUD redesign inside the app, and one for code signing if the app
    is ever shared

## Git
- Small conventional commits on `feat/phase5c-desktop-app`.
- **No Co-Authored-By lines, no "Generated with" footers, and no Claude attribution of any kind.**
- Don't commit build outputs (`desktop/src-tauri/target`, installers). Update `.gitignore`.
- When everything automated passes, push the branch. Don't open a PR and don't merge. Report the
  results, including anything that failed, and the owner-check list.
