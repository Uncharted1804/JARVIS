# Phase 2b — "Hey JARVIS" wake word, barge-in, global hotkey (paste into Claude Code)

**Before running** (normal PowerShell, Ollama running):
```powershell
cd "$([Environment]::GetFolderPath('Desktop'))\JARVIS"
git checkout main
git pull
claude
```

---

You are the lead developer on JARVIS (Windows 11 laptop; see
`docs/ENVIRONMENT_AUDIT.md`). `main` has Phase 2a: push-to-talk voice loop
with faster-whisper (GPU), Kokoro TTS (CPU), conversational persona,
~965 ms release-to-first-audio. Implement **Phase 2b**: hands-free
activation with "Hey JARVIS", interrupting JARVIS by voice while it speaks
(barge-in), and a system-wide hotkey — with privacy controls that make
always-on listening obvious and easy to switch off.

## 0. Before writing code
1. Read `README.md`, `ROADMAP.md`, `PROJECT_STATUS.md`, `SECURITY.md`
   (wake word ≠ identity), `docs/ARCHITECTURE.md` §4/§6, ADR-0006, and the
   `backend/jarvis/voice/` package and Face voice code.
2. `git status` clean; branch `feat/phase2b-wake-word` from `main`.
3. Check current official docs before writing calls; do not guess:
   openWakeWord (github.com/dscripka/openWakeWord: `Model`, pretrained
   `hey_jarvis`, ONNX inference on Windows, frame size, thresholds,
   `enable_speex_noise_suppression` is Linux-only, `vad_threshold`), and for
   the global hotkey the candidate library you pick (e.g. `pynput` or
   `keyboard`) — confirm it works on Windows **without admin rights**.

## 1. Spike first (report, then continue)
`scripts/wake_spike.py`, run with `uv run`:
1. Install openWakeWord on Python 3.13 (ONNX only). Report any build or
   wheel problem. Download its pretrained `hey_jarvis` model through the
   library's own download function (official source only) into `models/`.
   Note in docs: the pretrained models are CC BY-NC-SA 4.0 (personal use OK).
2. Run 60 s of live mic detection while printing scores. Ask me (in the
   terminal) to say "Hey JARVIS" 10 times at normal distance, then talk
   normally / play a YouTube video for 60 s. Report: detections out of 10,
   false triggers per minute, CPU %, and latency from end of phrase to
   detection.
3. **Self-trigger test:** play a Kokoro sentence containing "Jarvis"
   through the laptop speakers while detection runs. Report whether it
   self-triggers.
4. If openWakeWord fails on 3.13 or is unusable (recall < 7/10 or > 1
   false trigger/min), stop and report; the alternative is Picovoice
   Porcupine (built-in "Jarvis" keyword, needs a free AccessKey). Do not
   switch engines without my OK.

## 2. Backend
- `voice/wake.py` — `WakeWordDetector` protocol + `OpenWakeWordDetector`.
  Runs on CPU in its own thread on 80 ms frames from one shared mic stream
  (the same capture used by push-to-talk; never open the mic twice).
  Configurable `voice.wake.enabled` (default **false** until I turn it on),
  `voice.wake.model` (`hey_jarvis`), `voice.wake.threshold`,
  `voice.wake.cooldown_s`.
- **Listening flow after wake:** play a short, quiet acknowledgement
  (a soft tone or a 1-word Kokoro "Yes?" — pick the lower-latency one and
  cache it), then record until end of speech using VAD (Silero VAD via
  faster-whisper or the openWakeWord VAD; max 15 s, end after ~700 ms
  silence, configurable), then the existing STT → chat → TTS path.
- **Barge-in:** while JARVIS is speaking, keep wake detection running. On
  wake: stop playback immediately (same path as Stop), cancel the current
  reply generation, then listen for the new command. Prevent
  self-triggering: raise the threshold while playing (`voice.wake.threshold_while_speaking`)
  and ignore detections in the first ~300 ms after a TTS chunk starts;
  if the spike showed self-triggers anyway, also gate on the playback
  signal (e.g. skip frames whose energy correlates strongly with what we
  are playing). Document the result honestly; headphones are the fallback.
- **Global hotkeys:** configurable. Defaults: hold `Ctrl+Alt+J` =
  push-to-talk, `Ctrl+Alt+K` = stop speaking/cancel. Avoid combos Windows
  reserves. Work when the browser is not focused. No admin rights. If the library needs a background hook, run
  it in a thread and shut it down cleanly.
- **Privacy:** audio lives only in a short in-memory ring buffer (≤ 2 s
  before wake) and the current utterance; never written to disk or logs.
  An "always-listening" master switch in the UI and config, plus the
  hotkey `Ctrl+Alt+M` to mute/unmute wake listening. When wake listening
  is on, the Face shows a clear persistent indicator. Audit events:
  `voice.wake_detected` (score, no audio), `voice.listening_toggled`.
  Wake word never authorizes anything by itself (SECURITY.md).
- Protocol additions (`"v": 1`): server → `voice.wake {score}`,
  `voice.listening_mode {always_on: bool}`; client → `voice.set_listening
  {always_on: bool}`. Document in ARCHITECTURE §4.
- `/health` adds `voice.wake: {enabled, model, loaded}` and hotkey status.

## 3. Frontend (minimal; the big UI redesign comes later)
- Always-listening toggle with a mic-on indicator that's impossible to
  miss (e.g. red-dot badge + "Listening for Hey JARVIS").
- Reactor shows a brief "wake" flash on detection.
- Show configured hotkeys in a small help line.

## 4. Persona follow-up (small)
Messaging requests are the weak spot ("Tell Rahul I'm on my way" →
"I'll tell him…"). Add one style example for messaging ("Tell Rahul I'm
on my way" → can't send messages yet, one line, no promise) and one for
"Call Mom" (can't make calls). Re-run your 32-prompt check and report the
false-promise count.

## 5. Tests
- Unit (no mic/models): wake → listen → VAD end → STT → chat flow with
  fakes; barge-in during speaking stops audio and cancels generation;
  cooldown; threshold while speaking; disabled by default; toggle via
  protocol and hotkey handler; ring buffer never persisted; audit has no
  audio/text; `/health` shape; single shared mic stream.
- Live (`JARVIS_LIVE_TESTS=1`, `JARVIS_VOICE_LIVE=1`): wake model loads and
  scores a Kokoro-generated "Hey Jarvis" WAV fixture above threshold and a
  non-wake phrase below it.
- Frontend: reducer tests for new messages; tsc; build.

## 6. Docs, git
README (turning on wake word, hotkeys, privacy), ARCHITECTURE, SECURITY
(always-on mic, ring buffer, wake ≠ identity), INTEGRATIONS (openWakeWord
+ model license, hotkey lib), PROJECT_STATUS, CHANGELOG, ROADMAP. ADR-0007
for wake engine + barge-in approach. Small commits on
`feat/phase2b-wake-word`, no Claude attribution, diff stat + tests +
secret grep before each commit. **Push the branch when done (approved);
do not open a PR or merge.**

## 7. Acceptance
1. With always-listening ON and the browser minimized: "Hey JARVIS… what's
   the capital of Australia?" → spoken answer. Report wake-to-first-audio.
2. Detection ≥ 8/10 at normal distance; ≤ 1 false trigger in 5 min of
   normal talk/video (report numbers).
3. While JARVIS is giving a long answer, "Hey JARVIS, stop… what time
   zone is India in?" interrupts within ~300 ms of detection and answers
   the new question.
4. JARVIS speaking through speakers does not trigger itself in 5 long
   replies (or document that headphones are required, with numbers).
5. Global PTT and stop hotkeys work with the browser unfocused, no admin.
6. Always-listening OFF → mic is closed (verify the Windows mic-in-use
   indicator disappears); default after install is OFF.
7. No audio or transcript text on disk or in logs.
8. All tests pass; ruff clean; frontend build clean.

## 8. Send back
Spike numbers; `git log --oneline origin/main..HEAD`; test output;
acceptance numbers for 1–6; the 32-prompt persona result; anything not
done and why.
