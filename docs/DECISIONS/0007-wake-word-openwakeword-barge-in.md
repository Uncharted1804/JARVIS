# ADR-0007: "Hey JARVIS" with openWakeWord, voice barge-in, pynput hotkeys

Status: accepted (Phase 2b, 2026-12-17). Shipped at threshold 0.5 with no custom
verifier (2026-12-18). On the owner's voice, recall is 7–8/10; see "Tuning results".

## Context
Phase 2b adds hands-free use: a wake word, interrupting JARVIS by voice while it
speaks, and system-wide hotkeys. The microphone must stay obviously visible and
easy to switch off. Constraints: Windows 11, Python 3.13, no PyTorch, no admin
rights, no audio on disk, no silent downloads.

## Decision

### Wake engine: openWakeWord 0.6.0, pretrained `hey_jarvis`, ONNX on the CPU
- Chosen over Picovoice Porcupine: it is open source, needs no account or
  AccessKey, and has a pretrained "hey jarvis" model.
- Install: openWakeWord's published metadata requires `tflite-runtime` on Linux,
  which has no wheels for Python ≥ 3.12. uv resolves for every platform, so the
  project overrides that dependency away. JARVIS only uses ONNX
  (`inference_framework="onnx"`); on Windows only onnxruntime is installed anyway.
  Speex noise suppression is Linux-only and is not used.
- Model files: `hey_jarvis_v0.1.onnx`, `melspectrogram.onnx`,
  `embedding_model.onnx` and `silero_vad.onnx`, from openWakeWord's GitHub
  release `v0.5.1`. These are the same URLs its `download_models()` uses; the
  spike downloaded them with that function.
  - GitHub publishes no digest for these 2023 assets. They are pinned to the
    SHA-256 of that first download, and the sizes match the release API.
  - `scripts/fetch-voice-models.ps1` fetches and verifies them. The Bridge never
    downloads.
- **License: the pretrained models are CC BY-NC-SA 4.0** (non-commercial). That
  is fine for personal use. A commercial JARVIS would need a self-trained model
  or Porcupine.
- Runs on 80 ms frames (1280 samples at 16 kHz), one ONNX thread, on its own
  thread. Measured: 1.9–4 ms per frame, about 5% of one core, 0.1 s to load.
  - Default threshold 0.5, the value the models were trained for.
  - 0.8 while JARVIS speaks.
  - A 2 s cooldown after each detection.

### Listening flow
1. Wake word.
2. Barge-in, if JARVIS was speaking.
3. A ~150 ms two-note chime. A tone was chosen over a spoken "Yes?" because it is
   zero-latency, quieter, and is not transcribed as words.
4. Record until 700 ms of silence, judged by Silero VAD (the build openWakeWord
   ships). Recording stops at 15 s at most. If nothing is said within 5 s, it
   gives up.
5. The rest is the existing STT → chat → TTS path.

Details:
- The command keeps the last 1 s before the detection (the pre-roll), because
  people say "Hey JARVIS, what's…" without a pause.
- The wake word is then stripped from the transcript.
- Capture time is counted in frames, not wall time, so a backlog cannot cut a
  command short.

### One microphone stream
Push-to-talk and the wake listener share one `sounddevice` InputStream. The
device is never opened twice.
- It opens while always-listening is on **and a Face is connected**, or while
  push-to-talk records.
- It closes as soon as neither needs it. Closing the browser tab closes the mic.

Audio exists only in a ring buffer of at most 2 s, plus the command being
captured.

### Barge-in
On the wake word while JARVIS speaks or generates:
1. Stop audio first, through the same path as Stop. Measured 27–34 ms after the
   detection.
2. Then cancel any running reply. The cancel waits for the reply to wind down,
   so its cleanup can't cut off the chime.

Self-trigger guards, in increasing precision:
- the higher threshold while speaking;
- ignore detections within 300 ms of a spoken chunk starting;
- ignore detections while JARVIS is saying "Jarvis" itself, plus 0.6 s. The
  Speaker knows the text and the playback schedule of each chunk.

The prompt also suggested gating on playback-to-mic energy correlation. That was
not built: the spike showed the laptop mic array already suppresses its own
speaker output (see below), and the text-based gate covers the one failure seen.
Headphones remain the fallback.

### Global hotkeys: pynput 1.8.2
pynput installs a low-level keyboard hook. That needs no admin rights and works
while the browser is unfocused. Verified: the process was not elevated, and keys
arrived while Chrome was in the foreground.
- `keyboard` (boppreh) was not chosen: its last release was in 2020.
- The callbacks only update a small state machine and post to the event loop.
  Windows freezes input for every app if a hook callback blocks.
- Keys are matched by virtual-key code, because with Ctrl held, "J" arrives as a
  control character.
- Defaults:
  - hold Ctrl+Alt+J: push-to-talk
  - Ctrl+Alt+K: stop speaking / cancel the reply
  - Ctrl+Alt+M: toggle always-listening
- Config refuses Win+ combinations, Ctrl+Alt+Del, Alt+Tab/F4/Esc/Space and
  Ctrl(+Shift)+Esc. It also refuses combinations without Ctrl or Alt.
- Not verified, Windows behaviour: a non-elevated hook probably sees no keys
  while an elevated (admin) window is focused.

## Spike results (`scripts/wake_spike.py`)
- **Install:** no build or wheel problems on Python 3.13. The only issue was the
  Linux tflite dependency above.
- **Synthetic speech** (Kokoro, three voices) and the committed fixtures:
  - "Hey Jarvis" scores 0.99–1.00.
  - Ordinary sentences score 0.000.
  - "Jarvis is a fictional assistant" scores 0.33.
  - Detection comes 30–140 ms after the end of the phrase.
  - In the real-time Bridge run, one detection of the same fixture scored only
    0.53, close to the threshold.
- **Self-trigger through the laptop speakers** (5 Kokoro lines, built-in mic,
  4 complete runs):
  - 1 of 18 lines triggered once: "Evening. Jarvis here…" at 0.97.
  - Every other line scored at most 0.46, including the literal "…saying hey
    Jarvis".
  - The playback reached the mic very quietly (rms 0.003–0.018). The mic array's
    echo cancellation is probably removing the laptop's own output.
  - Scores varied a lot from run to run, so the own-name gate was added.
  - One harness finding: `sounddevice.play()` stalls the input stream for up to
    1.3 s while it finishes a clip. The Bridge's player uses a persistent stream
    with `abort()`, which does not stall it (input gap ≤ 1 block).
- **End-to-end in the Bridge** (real models; fixture audio streamed into the
  shared stream in real time; the laptop mic was muted):
  - Wake → first audio: 2.9–3.5 s. That includes ~2 s spent saying the command
    and the 0.7 s silence wait.
  - End of speech → first audio: 1.2–1.3 s.
  - Endpoint → first audio: 0.67–0.78 s, the same path as push-to-talk.

## Tuning results (2026-12-17/18, owner's voice, laptop mic array)

**Measured live by the owner with `scripts/wake_spike.py`, at threshold 0.5:**
- recall 7/10 and 8/10 in two runs (bar: 8/10);
- 0 false triggers in 5 minutes;
- 0 self-triggers;
- the UI checks all passed: minimised browser, barge-in, the three hotkeys, and
  the Windows mic icon turning off.

**Diagnostics** (`recall --save-clips`, `negatives`, offline `sweep`): the clips
are 16 kHz WAVs in `%LOCALAPPDATA%\JARVIS\wake_clips`, outside the repo. The data
is 2 runs × 10 attempts and 12.9 min of the owner talking normally, plus 71 s of
Kokoro `bm_george` saying "Jarvis" (verifier only).
- Replayed through a freshly reset model, the best scores per attempt are
  **bimodal**:
  - 15 of 20 attempts score 0.42–1.00 (13 of them above 0.86);
  - 5 score 0.000, 0.026, 0.027, 0.070 and 0.083.
- The offline replay is a little stricter than live: 13/20 at 0.5, against 15/20
  live.

**Threshold sweep** (offline; false triggers are on the 12.9 min of talk, 2 s
cooldown):

| threshold | run 1 | run 2 | all | false | false/min |
|---|---|---|---|---|---|
| 0.05 | 8/10 | 9/10 | 17/20 | 43 | 3.32 |
| 0.10 | 7/10 | 8/10 | 15/20 | 10 | 0.77 |
| 0.15 | 7/10 | 8/10 | 15/20 | 4 | 0.31 |
| 0.20 | 7/10 | 8/10 | 15/20 | 3 | 0.23 |
| 0.30 | 6/10 | 8/10 | 14/20 | 1 | 0.08 |
| 0.40 | 6/10 | 8/10 | 14/20 | 0 | 0.00 |
| 0.50 | 6/10 | 7/10 | 13/20 | 0 | 0.00 |

Lowering the threshold gains almost nothing between 0.5 and 0.1. Below that, the
false triggers rise faster than the hits.

**Custom verifier** (`sweep --verifier`):
- **Training.** openWakeWord's per-speaker logistic regression, trained by calling
  `get_reference_clip_features` and `train_verifier_model` directly. The library
  wrapper fixes the positive threshold at 0.5, so it was not used.
  - Positive features come from frames with a base score ≥ 0.01 (N=5).
  - Negative features come from every frame.
- **Evaluation, held out.** Each recall run is left out in turn, and so is each
  half of the negatives (4 trainings).
  - The gate is `custom_verifier_threshold`, and `v_th` is the detection
    threshold on the verifier's output.
  - "Kokoro" counts detections on JARVIS's own voice.

| gate | v_th | recall run 1 | recall run 2 | mean /10 | false/min | Kokoro |
|---|---|---|---|---|---|---|
| 0.01 | 0.3 | 9.0 | 9.0 | 9.0 | 9.46 | 16 |
| 0.01 | 0.5 | 8.5 | 9.0 | 8.8 | 4.56 | 13 |
| 0.01 | 0.7 | 8.0 | 8.0 | 8.0 | 0.73 | 8 |
| 0.02 | 0.3 | 9.0 | 9.0 | 9.0 | 6.83 | 16 |
| 0.02 | 0.5 | 8.5 | 9.0 | 8.8 | 3.20 | 13 |
| 0.02 | 0.7 | 8.0 | 8.0 | 8.0 | 0.46 | 8 |
| 0.05 | 0.3 | 8.0 | 8.0 | 8.0 | 3.13 | 13 |
| 0.05 | 0.5 | 8.0 | 8.0 | 8.0 | 1.62 | 10 |
| 0.05 | 0.7 | 8.0 | 8.0 | 8.0 | 0.27 | 6 |
| 0.10 | 0.3 | 7.0 | 8.0 | 7.5 | 0.69 | 9 |
| 0.10 | 0.5 | 7.0 | 8.0 | 7.5 | 0.39 | 7 |
| 0.10 | 0.7 | 7.0 | 8.0 | 7.5 | 0.08 | 4 |

No setting reached the bar: held-out recall ≥ 9/10 with ≤ 0.2 false
triggers/min. Every setting with 9/10 recall gave 6.8–9.5 false triggers per
minute, and every setting also fired on JARVIS's own voice.

**Conclusion.** About 20% of the owner's attempts (4–5 of 20) score close to 0
on the stock `hey_jarvis` model. A gate or a verifier can only re-score frames
the base model has already flagged, so neither can recover those attempts: the
model does not hear them as the wake phrase at all. The rest are detected
reliably at 0.5 with no false triggers. **Decision (owner, 2026-12-18):** ship
at threshold 0.5 with no verifier. Push-to-talk (button or Ctrl+Alt+J) covers
the misses.
- The diagnostics, `sweep` and `sweep --verifier` stay as dev tooling in
  `scripts/wake_spike.py`.
- Later (SUGGESTIONS S18): train a custom openWakeWord model on the RTX 4060
  from synthetic TTS plus the owner's clips, or switch to Porcupine.

## Open
- Streaming STT was not needed for these numbers.

## Consequences
- An always-on mic exists for the first time. It is off by default, shown by a
  red header badge, and switched by the Face, by Ctrl+Alt+M, or by config. It is
  audited (`voice.listening_toggled`, `voice.wake_detected` with the score only).
- The wake word authorises nothing (SECURITY.md).
- Two new dependencies: openWakeWord (Apache-2.0 code, CC BY-NC-SA models) and
  pynput (LGPL-3.0). Both are pure-Python wheels.
