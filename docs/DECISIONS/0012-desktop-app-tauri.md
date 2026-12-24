# ADR-0012: The desktop app: Tauri 2, on top of Windows, the Bridge supervised in Rust

Status: accepted (Phase 5c, 2026-12-24).

## Context
JARVIS ran as two dev servers started by `scripts\start-dev.ps1`: the Bridge (Python)
and Vite, with the Face in a browser tab. That's fine for development. As a daily
assistant it needs more:

- it starts at sign-in;
- closing the window doesn't stop "Hey JARVIS";
- a hotkey brings it back;
- there's only ever one copy;
- quitting stops everything it started, the MCP server included.

The laptop has 16 GB of RAM and the local model already pushes committed memory high
(ADR-0010, ADR-0011), so the shell around the Face must be small.

## Decision

### Tauri 2 over Electron
- **Memory.**
  - Tauri uses the system WebView2 (already on Windows 11) and a small Rust process.
  - Electron ships its own Chromium and Node, adding a few hundred MB per app.
  - The gate for this phase is 250 MB private memory with the window hidden, not
    counting the Bridge.
- **Smaller attack surface.** The webview gets no Node. It can only call the app's
  own commands (see Capabilities below).
- **Versions** (pinned exactly; current stable as of 2026-12-24): tauri 2.13.1,
  tauri-build 2.8.1, and the official plugins single-instance 2.5.5, autostart
  2.7.0, global-shortcut 2.4.1, opener 2.7.3 and notification 2.8.1. CLI 2.13.1,
  `@tauri-apps/api` 2.13.0.

### On top of Windows, not a shell replacement
- The app is a normal per-user program.
  - It starts at sign-in from the per-user Run key (`HKCU\...\Run`, value `JARVIS`;
    autostart plugin).
  - It opens a borderless full-screen HUD on the primary monitor. `Esc` or the tray
    item toggles between full screen and a window, and the choice is remembered.
- Explorer, the taskbar and other apps are untouched. Nothing runs elevated.

### The Bridge is supervised by the app (Rust)
- **The same command as start-dev.**
  - `uv run --quiet python -m jarvis`, run in the repo. The repo is `repo_root` in
    `%LOCALAPPDATA%\JARVIS\desktop.json`, by default the checkout the app was built
    from. If it's wrong, a clear error names the setting.
  - **uv is found by full path.** PATH at sign-in may not include
    `%USERPROFILE%\.local\bin` (where the uv installer puts it). The app tries
    `uv_path` from the config, then PATH, then the standard install folders. If uv
    isn't found, the error says so and how to fix it.
- **Job Object** (crate `win32job` 2.1.0, with KILL_ON_JOB_CLOSE).
  - The app puts itself in the job before it starts anything. Every process it starts
    is then in the job from creation, with no gap between spawn and assignment: uv,
    the Bridge's python, the MCP filesystem server (node) and WebView2.
  - When the app exits, crashes or is killed (`taskkill /F`), Windows closes the job
    and kills them all. Tested: after `taskkill /F` during a self-test, with the MCP
    server running, no uv, python or node process is left and port 8765 is free.
  - A Bridge restart must not kill the app. So it ends only the Bridge's own process
    tree (a Toolhelp32 snapshot, kept while the Bridge runs, because uv's children
    outlive uv).
- **Startup.**
  - The app waits for `/health`, then reads the per-launch token file.
  - If `/health` answers `llm.reachable: false`, the Face shows "Waiting for
    Ollama…". The app keeps polling every 2 s and never starts or configures Ollama:
    at sign-in, Ollama may simply not be up yet.
  - If port 8765 is already in use (usually start-dev), the app says so and starts
    no second Bridge.
- **Restarts.**
  - An unexpected exit restarts the Bridge after 1, 2 then 4 s, at most 3 times in
    2 minutes.
  - After that the Face shows the reason, with a "Restart Bridge" button. The reason
    is also in `desktop.log`, and the Bridge's own output is in `logs\bridge.log`.

### The token: a command, never baked in or in a URL
- The webview gets the Bridge's address and token from the `bridge_config` command,
  and only once the Bridge is healthy. The Face then sends the token as the
  WebSocket's first message (`{"type":"auth","token":…}`, within 5 s), never as
  `?token=` in the URL. The browser path does the same, with the token from
  `VITE_JARVIS_TOKEN`.
- Every Bridge start writes a new token, so the Face is mounted afresh for each
  Bridge (the generation counter in `bridge_status`).
- In Rust the token is a `Secret` whose Debug and Display print "[redacted]". The app
  log also scrubs it from every line. A test checks that it never reaches the log.

### Windows and the orb
- **Close hides to the tray**, with a one-time notification. The webview isn't
  destroyed: the Face stays connected, so "Hey JARVIS" and the Bridge's Ctrl+Alt+J,
  K and M (pynput, in the Bridge) keep working.
- **Tray menu:** Show JARVIS, Hide, Mute mic, Full screen / window, Start at sign-in
  (a checkbox), Quit.
- **Summon hotkey.**
  - `Ctrl+Alt+Space` by default, configurable, via the global-shortcut plugin.
  - The Bridge's three hotkeys are refused as values.
  - If registering it fails (another app holds it), the failure is shown in the tray
    tooltip and the log, and the app keeps running.
- **Single instance.** The plugin is registered first, as its docs require. A second
  launch focuses the first, logs "second launch", and exits.
- **The orb.**
  - A second window, about 88 px: frameless, transparent, always on top, not in the
    taskbar, never focused.
  - It sits in a configurable corner of the primary monitor.
  - It shows only while the main window is hidden and the Face is listening,
    transcribing, thinking, executing or speaking. Clicking it shows JARVIS.
  - It's the same frontend build (`window.__JARVIS_VIEW__ = "orb"`), and it reuses
    the reactor's state colours.

### Content Security Policy and capabilities
- **CSP**, under `app.security.csp`:
  - `default-src 'self'`;
  - `connect-src ipc: http://ipc.localhost http://127.0.0.1:8765 ws://127.0.0.1:8765`.
    That's Tauri's own IPC plus the Bridge, and nothing broader;
  - `script-src 'self'` with no `unsafe-eval` (Tauri adds hashes for its own
    scripts);
  - `object-src 'none'`, `frame-src 'none'`.
  - The dev CSP adds only the Vite server.
- **Capabilities.**
  - The main window may call the app's seven commands and listen to events.
  - The orb may call only `show_main`.
  - There are no fs, shell or http plugins in the webview, and no updater.
  - `build.rs` lists the app's commands in an `AppManifest`, so each one needs an
    explicit permission.
- **Navigation.** Only the app's own origin loads. Every other URL, including
  `window.open`, goes to the default browser (opener plugin, called from Rust), and
  the webview stays where it was.
- **The origin.** On Windows, Tauri serves the app from `http://tauri.localhost`
  (`useHttpsScheme` false, the default). The Bridge's `allowed_origins` gains exactly
  that origin, with a test. **Don't turn `useHttpsScheme` on**: it changes the origin
  to `https://tauri.localhost`, which the Bridge refuses.
- **Devtools** are off in release builds (Tauri's default without the `devtools`
  feature).

### Hidden doesn't mean asleep, and costs little
- WebView2 throttles hidden pages, and Tauri's `background_throttling` option is
  unsupported on Windows (wry 0.58), so it isn't used. JARVIS doesn't depend on
  timers while hidden: the WebSocket and the IPC calls are event-driven.
- **Measured.**
  - Setup: a Kokoro "Hey JARVIS" fixture fed to the real Bridge in place of the
    microphone (a scratch launcher; debug builds only accept another entry script).
    The main window was hidden for 10 minutes.
  - Result: all 5 wakes reached the orb 11–17 ms after the Bridge handled them
    (gate 200 ms). The WebSocket never dropped.
  - One early 20 s trial lost the Face's state changes after its second wake, even
    though the Bridge detected them. It didn't happen again in the next 29 wakes over
    three runs. It's recorded in PROJECT_STATUS as unexplained.
- **Memory.**
  - A hidden window asks WebView2 for its low memory target (`ICoreWebView2_19`
    `SetMemoryUsageTargetLevel`), and a shown window goes back to normal. With the
    window hidden this cut the working set from ~520 MB to ~105 MB, but private
    memory barely moved.
  - The GPU process alone was ~137 MB private. So WebView2 runs with `--disable-gpu`
    by default (`webview_gpu: false` in `desktop.json`).
  - Result with the window hidden: 150–153 MB private (gate 250 MB), against
    263–277 MB with the GPU on.
  - The cost: with the HUD visible, idle and full screen, the app uses 61% of one
    core instead of 38% (about 1.4% more of the 16 logical CPUs).
  - Setting `webview_gpu: true` brings the GPU back.

### The low-memory monitor (in the Bridge)
- Every 15 s the Bridge reads committed memory against the commit limit
  (`GetPerformanceInfo`).
- Above `system.memory_unload_pct` (85), and only when no reply is streaming, it
  unloads the model with Ollama's documented `keep_alive: 0`.
- It then tells the Face ("Freed memory by unloading the model…") and audits
  `system.memory_unload` (numbers only).
- The cooldown is 5 minutes. It never changes Ollama's settings.

## Consequences
- **The dev path is unchanged.** `scripts\start-dev.ps1` and the browser Face still
  work (with the token in the first message). `npm run tauri dev` in `desktop\` uses
  the Vite dev server.
- **The app runs the Bridge from the repo checkout.** It isn't a self-contained
  install. Bundling Python, the models and the venv is a separate decision, if it's
  ever needed.
- **The installer is per user** (NSIS, `currentUser`) and unsigned for now (see
  SUGGESTIONS).
  - It installs into `%LOCALAPPDATA%\JARVIS`, Tauri's per-user default for the
    product name. That's the same folder as the Bridge's data.
  - Uninstalling is still safe for that data. Tauri's uninstaller deletes only the
    files it installed, then runs a non-recursive `RMDir`, so `memory.db`, the logs
    and `desktop.json` stay. Its "delete app data" box removes only
    `%LOCALAPPDATA%\dev.jarvis.desktop` (the WebView2 profile).
  - The uninstaller removes the `HKCU\...\Run` value "JARVIS" itself, except during
    an update, so autostart survives updates. No custom NSIS hook is needed. An
    earlier hook that did the same also ran during updates, so it was removed.
- **Ctrl+Alt+Space may already be taken.** On the development laptop another app
  holds it. The app reports this in the tooltip and keeps working, and the owner can
  pick another key in `desktop.json`.
