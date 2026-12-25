# Final UI: build the designer's "Spatial" HUD into the Face (paste into Claude Code)

Work in `C:\Users\shaur\Desktop\JARVIS`. **Start only after 5d.1a is finished and committed.**

1. Run `git status`. If anything is uncommitted, stop and report it.
2. Create `feat/ui-final` from the current head of `feat/phase5d1-companion`. That branch already holds the interim Living Core UI and 5d.1, which aren't merged yet.
3. `git fetch origin`, then copy `docs/design/final/` from `origin/main` into this branch:
   ```
   git checkout origin/main -- docs/design/final
   ```

## Objective
A designer friend made the final JARVIS interface. The owner wants **this exact UI**: `docs/design/final/JARVIS_main.html`, the version with the **Demo Lab** button. The screenshot is `reference-main.png`. Only small HUD changes are allowed, and they're listed below. Everything else stays as designed: the core, colours, fonts, layout, spacing, panels, themes, states, the orb and the animations. This replaces the interim Living Core UI.

`JARVIS_orbit.html` is an alternative layout the owner did **not** pick. Use it only if a shared piece (a shader, a panel) is easier to read there.

## What the reference file is
It's a **compiled Vite build** in one file: React, three.js and Tailwind v4.3.5. The app code is minified, so the variable names are mangled. There's no separate source project, so you'll rebuild it from this file. That works, because the parts that matter are recoverable:
- **App logic:** the large chunk near the end of the module script. It starts around the state tables (`standby`, `listening`, `thinking`, `speaking`, `needs`, `error`, `waiting`) and includes per-state core parameters, physics, timing and theme colour tables (amber, neon blue, crimson, carbon).
- **Shaders:** GLSL strings inside that chunk. Copy them exactly.
- **CSS:** the compiled Tailwind v4 stylesheet near the end of the file.
- **Fonts:** Roboto (variable) and JetBrains Mono, embedded as woff2. Self-host them from `@fontsource-variable/roboto` and `@fontsource-variable/jetbrains-mono` (or the official releases). Check the licences (Apache-2.0 / OFL) and add them to the third-party notices.
- **Images:** there are none. The core is procedural.

### Method
1. Copy the file to a scratch folder outside git and pretty-print it with prettier. Find the app chunk and the CSS.
2. Write down the component tree from the rendered DOM. Open the reference in Playwright and dump the DOM with its classes.
3. Rebuild it as readable TypeScript React components in `frontend/src/hud/`:
   - `Core` (the three.js scene)
   - `TopBar`
   - `Conversation`
   - `Gauges`
   - `LiveActivity`
   - `BottomBar`
   - `ApprovalCard`
   - `Drawers` (Memory / Capabilities / Settings)
   - `BootScreen`
   - `ModelLoading`
   - `MiniOrb`
   - `DemoLab`
4. Give the state tables meaningful names, and keep their values exact.
5. Add `three` as a dependency, pinned to the version in the bundle (find its REVISION constant). Use Tailwind v4 if that's the most faithful way to reproduce the CSS, or port the CSS by hand. Choose, and justify it in the ADR. Add no other UI framework.
6. Delete the Living Core components once the new UI passes. Keep `docs/design/LivingCore.reference.html` for history.

### Fidelity check (required)
Render the reference and the new build side by side at 1536×864, with the same theme and state. Use each one's own Demo Lab state switch, and the same frozen time and random seed where possible.
- Compare them with pixelmatch.
- **Mask only the core canvas and the clock.** Everything else must match within 1% differing pixels per state.
- Do this for all six states, the approval card, each drawer, the boot screen, the model-loading screen and the mini orb.
- Save the pairs and diffs to `docs/design/final/compare/` and report the per-screen numbers.
- For the core, compare 5 frames per state visually and describe any difference.

## The HUD changes the owner allows (keep the designer's style for each)
1. **Real data, not samples.** Remove every demo string (the Manhattan blueprints, ARCHIVE_BOX_14, "JARVIS-LOCAL-8B", "4.0 GB"). Map each element to the Bridge:
   - **Top bar:** connection status, the real model name, GPU % and VRAM used/total. Use `nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits` with a 2 s timeout, through a `system.stats` WS event every 5 s, together with committed memory % and the guard threshold. If Living Core already added an event like this, extend it. Hide a field when it's unknown. Never invent a number.
   - **CTX bar:** the real context use from Ollama's last `prompt_eval_count` against the configured `num_ctx`. Hide it if those aren't available.
   - **Gauges:** memory % with "limit 90" from the guard config, and real VRAM.
   - **Conversation:** the current session's turns, numbered as designed (01 // USER, VOICE or TEXT). JARVIS's source chips come from the `sources` event, and they're **clickable**: open them through the 5c outside-the-job browser path.
   - **Live activity:** the current turn's steps from the `state`, `tool_started`, `tool_finished` and `approval_request` events.
   - **Caption:** the live transcript while listening, the streaming reply while speaking, and the approval question when asking.
2. **Things JARVIS has that the design doesn't show** (add them in the same visual language, no new style):
   - a Chats list with New chat, as a drawer next to Memory / Capabilities / Settings
   - a clear "mic is on" indicator whenever the mic is open, for privacy
   - the 5d.1 companion and safety replies, which render like any JARVIS turn
3. **Approval card:** the same design, plus the action's level (L2), the full URL or command (wrapped, never cut off), and any warning. Approve and Deny are wired to `approval_response`. It must work at 800×560, with the question and both buttons always visible.
4. **Model loading:** an indeterminate bar ("Loading the model…"), with no made-up GB numbers. Boot and "Waiting for Ollama" map to the 5c desktop states.
5. **Mini orb:** the designer's orb becomes the 5c orb window (drag, click to talk, double-click to open). It must still never take focus.
6. **Demo Lab:** hidden in normal use. Keep it behind a dev flag (a `?demo=1` query in the dev build, or a Settings toggle shown only in debug builds) for testing every state. Remove "Reset saved settings and memories" from it. JARVIS's real memory is managed in the Memory panel only.
7. **Settings:** keep the designer's themes, the motion setting and the left/right swap. Store UI preferences locally (localStorage or desktop.json), never in memory.db.

## Performance (hard requirement)
The reference never rests: it uses about 25% of one CPU core while standing by.
- **Render on demand.** After 20 s with no state change or voice input, settle to a still frame and stop the render loop. Any state change, voice level, drag or hover wakes it.
- **Stop completely when hidden** or in orb mode. Use `visibilitychange` and the desktop app's hidden signal.
- **Reduced motion and the designer's "nearly still" setting:** a still frame, re-drawn only on state change.
- Cap the pixel ratio at 1.5.
- **Measure in the release desktop app, with the WebView2 GPU on.** Gates:
  - idle full screen after 20 s: ≤ 3% of one core
  - speaking: ≤ 35%
  - hidden: ≤ 2%
  - private memory while hidden: ≤ 350 MB
  - extra VRAM used by the WebGL core: report it
  - Whisper transcription time on the existing fixtures with the HUD open: within 10% of the time with the HUD closed. The GPU is shared, so this must not regress.

## Security
- Don't change the CSP or the Tauri capabilities. If three.js or Tailwind seems to need `unsafe-eval` or inline scripts, stop and report it.
- Sources and links open through the existing outside-the-job path. Never navigate the webview.
- Don't log transcripts, replies or source URLs. The greeting or name, if shown, comes from `persona.user_name`.

## Tests and acceptance (all automated)
1. Unit tests:
   - the state mapping, including `needs` and `error`
   - the stats event (hidden fields, a nvidia-smi timeout, a missing binary)
   - the CTX computation
   - the activity steps
   - source clicks going through the browser path
   - the render-on-demand scheduler (still after 20 s, wakes on change, stops when hidden, reduced motion)
   - the approval card at 800×560
2. The fidelity check above, with the per-screen diff numbers.
3. Typed live acceptance in the release app against the real Bridge:
   - a web question shows the steps and clickable sources
   - `open_url` shows the approval card and Deny works
   - Stop cancels a reply
   - Hey JARVIS toggles the real listening mode
   - the gauges match Windows and nvidia-smi within 2 points
4. The full backend and frontend suites, ruff, tsc, ESLint, build, `cargo test`, clippy `-D warnings`, and the desktop `--self-test` three times.
5. Unload qwen3:8b after heavy steps. If committed memory is above 80% before loading the model, ask the owner to close things first.

## Docs
- ADR-0014: the final UI. Cover:
  - the designer's source and how it was rebuilt
  - Tailwind's yes or no
  - the three.js version
  - how state maps to the core
  - real data versus demo data
  - the performance method and figures
  - the font licences
- Update ARCHITECTURE (the HUD components and WS events), README (a screenshot), PROJECT_STATUS and CHANGELOG.
- In SUGGESTIONS, add an item: offer the Orbit layout as an optional mode later.

## Git
- Small conventional commits on `feat/ui-final`.
- **No Co-Authored-By lines, no "Generated with" footers, and no Claude attribution of any kind.**
- Don't commit build output or the scratch de-minified copy.
- Don't push, open a PR or merge. Report every figure and diff number, plus everything that failed.
