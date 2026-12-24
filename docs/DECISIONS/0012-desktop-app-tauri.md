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
  - The gate for this phase is 300 MB private memory with the window hidden, not
    counting the Bridge. It was 250 MB; it was raised in the review follow-up when the
    WebView2 GPU went back on (see "Memory and CPU" below).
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
- **Programs JARVIS opens are not in the job** (review follow-up).
  - Without this, a browser started by a link in the Face or by the `open_url` tool
    joins the job (children inherit it) and dies on quit, on a crash, or on Restart
    Bridge, unless the browser was already running.
  - The job allows breakaway (`JOB_OBJECT_LIMIT_BREAKAWAY_OK`, never the silent
    kind), and only those two launches ask for it with `CREATE_BREAKAWAY_FROM_JOB`.
    uv, python, node and WebView2 never ask, so they stay in the job.
  - A link: the app starts a copy of itself, `jarvis-desktop.exe --open-url <url>`,
    with the URL as one argument (no shell command line). That helper runs before any
    window, plugin or job, checks for http(s), opens the URL and exits.
  - `open_url` (still L2, http(s) only): the Bridge starts a short Python helper the
    same way, `python -I -c "os.startfile(sys.argv[1])" <url>`, which opens it as
    `webbrowser` does on Windows. Without a job (`start-dev.ps1`) the flag has no
    effect. If a job refuses breakaway, the plain launch is used, with a warning.
  - Killing the Bridge's tree skips any process that is no longer in the app's own
    job (`IsProcessInJob` with the job's handle, not "any job": the app may itself
    run inside an outer job). A browser started from the Bridge is its descendant by
    parent pid, so without this check Restart Bridge would still kill it.
  - Tested with a sleeping stand-in, never the owner's browser: stand-ins from both
    paths survived Restart Bridge, `taskkill /F` and Quit, while every Bridge process
    died each time, and so did a control child started without breakaway.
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
  - `Ctrl+Alt+Shift+J` by default, configurable, via the global-shortcut plugin.
    (`Ctrl+Alt+Space`, the first default, was held by another app on the development
    laptop.) The Bridge's push-to-talk matches exact modifiers, so Shift+J doesn't also
    start talking.
  - The Bridge's three hotkeys are refused as values.
  - If the configured key can't be registered (another app holds it),
    `Ctrl+Alt+Shift+Space` is tried. If that fails too, the failure is shown in the
    tray tooltip and the log, and the app keeps running. Verified on the development
    laptop: `Ctrl+Alt+Shift+J` registers.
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
- Tauri's `background_throttling` option is unsupported on Windows (wry 0.58), so it
  isn't used, and hiding a Tauri window doesn't tell WebView2. Measured: with the GPU
  on, the hidden app still used 36% of one core, as much as the visible one.
- So a hidden window's WebView is told so: `ICoreWebView2Controller::put_IsVisible`
  false, which stops WebView2 drawing the page (no animation frames), plus the low
  memory target (`ICoreWebView2_19` `SetMemoryUsageTargetLevel`). A shown window goes
  back to visible and normal. The page's script keeps running and its WebSocket stays
  connected; JARVIS doesn't depend on timers while hidden.
- **Measured wakes.**
  - Setup: a Kokoro "Hey JARVIS" fixture fed to the real Bridge in place of the
    microphone (a scratch launcher; debug builds only accept another entry script).
  - 10 minutes hidden (before the `IsVisible` change): all 5 wakes reached the orb
    11–17 ms after the Bridge handled them (gate 200 ms), with no WebSocket drop.
  - The early miss (one 20 s trial lost the Face's state changes after its second
    wake) was chased in the follow-up with 30 cycles of show, hide, then a wake
    landing 0.06–1.92 s after the hide, with `IsVisible` in place: 30/30 reached the
    orb, 22–33 ms after the Bridge finished handling the wake, 0 disconnects. It's
    not reproduced; it stays under Known issues with that count.
- **Memory and CPU** (release build, real Bridge, scratch data).
  - First build: WebView2 ran with `--disable-gpu`, because the GPU process alone is
    ~115–137 MB private: 150–153 MB hidden against 263–277 MB with the GPU, under
    the 250 MB gate. But with the HUD visible, idle and full screen, that cost 61%
    of one core instead of 38%.
  - Owner's decision (review): about 25 MB of RAM is worth less than 23 points of
    CPU while idle full screen. So the GPU is on by default (`webview_gpu: true`)
    and the gate is 300 MB. (Measured after the change, the GPU costs ~76 MB with
    the window hidden: 229 MB against 150–153 MB.)
  - What was drawing: any continuous animation keeps WebView2 producing 60 frames a
    second, which cost ~14–20% of a core here even when composited (a whole-element
    spin measured 16%; stepping the idle animations down to 10 fps still 14%). With
    no animation the HUD costs ~2%. The idle reactor's slow spin and pulse were the
    source, plus the hidden orb's pulse (before `IsVisible`).
  - The cap: after 20 s idle the reactor settles (its animations stop) until the
    state changes; nothing changes in how it looks while JARVIS is active.
  - Result with the GPU on: idle full screen 1.2% of one core once settled (was
    35.5%); hidden 1.6% (was 36.3%); 229 MB private hidden (gate 300). In the 20 s
    before it settles, and while JARVIS is busy, it animates as before (~20–35%).

### The low-memory monitor (in the Bridge)
- Every 15 s the Bridge reads committed memory against the commit limit
  (`GetPerformanceInfo`).
- Above `system.memory_unload_pct` (90; was 85), and only when no reply is streaming, it
  unloads the model with Ollama's documented `keep_alive: 0`.
- Not on the start-up peak (review follow-up). Loading the model, Whisper and Kokoro
  takes committed memory past 97% for a moment, so the guard is armed only when the
  warm-up finishes, then waits `memory_startup_grace_s` (120 s), and unloads only
  after `memory_sustain_checks` (3) checks in a row above the threshold.
- Measured on the real Bridge (16 GB laptop, voice on): armed 16 s after start at
  97.1% (peak 99.9% during warm-up); at rest with qwen3:8b loaded it stayed at
  96.9–97.2%, so it unloaded once at +150 s (after the grace period and three
  checks); 79.6% after. With the model, Whisper and Kokoro all resident this laptop
  idles above 85%, so the model is unloaded ~2.5 minutes after every start. Raised to 90
  on 2026-12-24 after the owner asked about 90: it leaves about 3 GB of commit headroom, and the model stays
  loaded only if the laptop rests below 90% with it, which needs about 2 GB freed
  (fewer Chrome tabs, a restart). Not above 90.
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
  - Checked in the review follow-up: Tauri 2's NSIS settings (tauri-utils 2.11.1
    `NsisConfig`) have no install-folder option. The template sets
    `InstallDir "$LOCALAPPDATA\${PRODUCTNAME}"` for per-user installs; only the
    folder page, `/D=` or a previous install's folder override it. A custom template
    or an `$INSTDIR` change in a hook would be editing Tauri's installer, and
    renaming the product changes what the owner sees, so the layout stays.
  - Uninstalling is still safe for that data. Tauri's uninstaller deletes only the
    files it installed, then runs a non-recursive `RMDir`, so `memory.db`, the logs
    and `desktop.json` stay. Its "delete app data" box removes only
    `%LOCALAPPDATA%\dev.jarvis.desktop` (the WebView2 profile).
  - The uninstaller removes the `HKCU\...\Run` value "JARVIS" itself, except during
    an update, so autostart survives updates. No custom NSIS hook is needed. An
    earlier hook that did the same also ran during updates, so it was removed.
  - Tested for real (with a backup of `%LOCALAPPDATA%\JARVIS`): silent install,
    first launch (autostart on), self-test pass, reinstall over it with `/S` and with
    `/S /UPDATE` (the Run entry stayed both times), silent uninstall. After it, a
    stand-in `memory.db` had the same SHA-256, `desktop.json` and both logs were
    unchanged, and the Run entry, the uninstall key and the Start menu shortcut
    were gone. The interactive reinstall page wasn't exercised.
- **A summon hotkey may already be taken.** `Ctrl+Alt+Space` was, on the development
  laptop, so the default is now `Ctrl+Alt+Shift+J` with `Ctrl+Alt+Shift+Space` as
  the fallback. The owner can pick another key in `desktop.json`.
- **`desktop.json` keeps only what differs from the defaults**, so a later default
  (like the GPU or the hotkey here) reaches an existing install. A UTF-8 byte-order
  mark, as Notepad can save, is accepted.
