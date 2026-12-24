# Interim UI: build the "Living Core" HUD into the Face (paste into Claude Code)

Work in `C:\Users\shaur\Desktop\JARVIS`.

**Branch.** Start from `feat/phase5c-desktop-app` (PR #11 is not merged yet):
```
git fetch origin
git checkout feat/phase5c-desktop-app
git pull
git checkout -b feat/ui-living-core
```
If PR #11 has been merged by the time you start, branch from `main` instead.

## Objective
The Face still shows the plain Phase 1 screen. Replace it with the **Living Core** design, which the owner approved as the interim look. A designer friend is working on the final UI, so this version will be replaced later. Build it cleanly, but don't gold-plate it.

The reference design is `docs/design/LivingCore.reference.html`. It's a design-canvas file: the layout is markup with `{{holes}}`, and the logic is a class at the bottom.
- Treat it as a **visual spec**, not code to paste in.
- Port the layout, type, colours and the canvas drawing (the particle sphere, sound-bar halo, arcs and gauges) into proper React components.
- The text and numbers in it are examples. Every value on screen must come from real Bridge data.

Keep everything that works today: text mode, the Memory and Capabilities panels, approvals, sources, sessions, voice, the stop button, the hotkeys, the browser dev path (`start-dev.ps1`) and the desktop app.

## What the screen has (from the reference)
Three columns at 1536×864, the laptop's size at its display scaling. Below 1100 px they stack, with the core on top.

- **Left column**
  - A large clock and the date.
  - A greeting. Use `persona.user_name` from config, and say just "Good evening." when it's empty. Never hard-code a name.
  - **Right now**: the live steps of the current turn, built from the existing `state`, `tool_started`, `tool_finished` and `approval_request` events (heard you → tool steps → waiting for your OK → speaking), with durations.
  - **Chats**: the session list, plus New chat.
- **Middle column**
  - The core canvas.
  - A state label and a live caption: the transcript while listening, the streaming reply while speaking, the approval question when asking.
  - The main button: Talk while idle, Stop while busy. It works on click and on hold-to-talk.
  - While an approval is pending: two large buttons (Approve / Deny) wired to `approval_response`, and the screen tints amber.
  - The "Hey JARVIS" switch, wired to `voice.set_listening` and showing the real state. When the mic is open, the indicator must be clearly visible (privacy).
- **Right column**
  - The conversation: user lines right-aligned and muted, JARVIS lines brighter, with source links from `sources`.
  - The text input.
  - A footer line with "Everything runs on this laptop" and the model name from `hello`/health.
- **Header**: links that open the existing Memory, Capabilities and Settings panels. Restyle the panels so they fit the new look: same fonts and colours, no grey boxes.

### States and colours
| State | Colour | When |
|---|---|---|
| idle | cyan `rgb(79,227,255)` | waiting |
| listening | green `rgb(84,255,176)` | mic is recording |
| thinking | violet `rgb(160,140,255)` | waiting for the model |
| working | amber `rgb(255,178,84)` | a tool is running |
| asking | amber, with the screen tinted | an approval is pending |
| speaking | light blue `rgb(120,214,255)` | TTS is playing |
| error / offline | red `#FF5A5A` | Bridge disconnected or a chat error |

- Derive the state from existing events in the reducer.
- Add `working` (a tool is running) and `asking` (an approval is pending) as Face-side states if the Bridge doesn't send them.
- Add an error/offline look. The reference doesn't have one.
- Colour transitions ease, as in the reference.

### The core
- Port the canvas drawing from the reference into its own component (`components/LivingCore.tsx` plus a pure `drawCore(ctx, frame)` module). Keep the drawing maths testable without a DOM where practical.
- **Drive the ripple from the real voice level.** Use the existing `voice.level` RMS event while listening, and the TTS level while speaking. If the Bridge doesn't send a TTS level, add a small one: a level event at most every 50 ms while speaking, computed from the audio it already plays. Don't fake it with a sine wave when real data exists.
- **The gauges show real numbers.** Add a `system.stats` WS event (or extend health) every 5 s:
  - committed memory % and the guard's threshold (reuse `memory_guard.committed_pct()` and the config)
  - GPU memory used/total via `nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader,nounits` with a 2 s timeout. If nvidia-smi is missing or fails, send null and hide that gauge.
  - Use no new Python dependency.
  - Add tests with fakes.

### Performance (hard requirement: 5c just cut idle CPU to about 1%)
The reference animates 3,000 points every frame without pause. That's not acceptable as it is.
- **Idle:** after 20 s idle, drop to a still frame (or at most 5 fps), as the 5c reactor does. Any state change or voice level wakes it.
- **Hidden window or orb mode:** stop the animation loop completely. Use `visibilitychange` and the desktop app's hidden signal that 5c added.
- **Reduced motion:** draw one still frame. Re-draw only on state changes.
- Cap devicePixelRatio at 1.5 as the reference does. Reduce the point count if needed to meet the budget, and report the count.
- **Measure in the release desktop app**, the same way 5c did, and report each figure. Gates:
  - idle, full screen, after 20 s: ≤ 3% of one core
  - speaking: ≤ 35% of one core
  - hidden: ≤ 2%
  - private memory while hidden: still ≤ 300 MB

### Fonts and CSP
- The reference loads Saira and Saira Condensed from Google Fonts. The app's CSP is `default-src 'self'`, so **self-host them**: use the `@fontsource/saira` and `@fontsource/saira-condensed` npm packages, or the woff2 files with their OFL licence.
- Check the licence and add it to the third-party notices.
- Don't loosen the CSP.

### The orb window
Restyle the 5c orb to match: the same state colours and a tiny version of the core. Use a few hundred points or a simple glow. It must stay under the 5c orb's CPU budget. It must still never take focus.

## Security
- The CSP and Tauri capabilities don't change. If you think a change is needed, stop and report it.
- Source links open through the existing outside-the-job browser path (5c). Never navigate the webview.
- The greeting name comes from config. Don't log transcripts or replies.

## Tests and acceptance (all automated; the owner can't test right now)
1. Unit tests:
   - the reducer's state mapping (`working` and `asking` included)
   - the steps list built from tool events
   - the stats event parsing, including the hidden GPU gauge when null
   - the greeting with and without `user_name`
   - the animation scheduler (idle → still after 20 s, wakes on a state change, stops when hidden, reduced motion)
2. Backend tests: `system.stats` with a fake reader and a fake nvidia-smi (including a timeout and a missing binary); the TTS level event's rate limit.
3. **Screenshots for review.** With Playwright, against the Vite build with a fake Bridge (a small test server that replays recorded WS events), take a screenshot at 1536×864 of each state:
   - idle, listening, thinking, working, asking, speaking, offline
   - plus the Memory panel and a 1000 px-wide stacked layout

   Save them to `docs/design/screens/living-core-<state>.png`. Commit them so the owner can see them on GitHub. They're small PNGs.
4. **Typed live acceptance** in the release desktop app against the real Bridge:
   - a text question with a web search shows the steps and the sources
   - an `open_url` shows the amber approval and Deny works
   - the Stop button cancels a reply
   - the "Hey JARVIS" switch toggles the real listening mode
   - the gauges show the same committed % as Windows (within 2 points)
5. The full backend suite, frontend suite, ruff, tsc, ESLint, build, `cargo test`, clippy `-D warnings`, and the desktop `--self-test` three times.
6. Run `ollama stop qwen3:8b` after heavy steps. If committed memory stays above 90% after unloading, stop and report.

## Docs
- ADR-0013, the interim Living Core UI. Cover:
  - why it's interim
  - how state maps to colour
  - the performance budget and how it's enforced
  - self-hosted fonts
  - the system stats event
- Update ARCHITECTURE (the Face components and the new WS events), PROJECT_STATUS, CHANGELOG and README (with one screenshot).
- In SUGGESTIONS, add an item: replace with the designer's final UI, keeping the state model and stats events.

## Git
- Small conventional commits on `feat/ui-living-core`.
- **No Co-Authored-By lines, no "Generated with" footers, and no Claude attribution of any kind.**
- Push the branch. Don't open a PR and don't merge. Don't rebuild the 5c installer on the 5c branch. Building the release app on this branch for the measurements is fine; don't commit build output.
- Report everything that passed and failed, the performance figures, and the screenshot paths.
