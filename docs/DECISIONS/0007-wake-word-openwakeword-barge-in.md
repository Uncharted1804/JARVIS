# ADR-0007: "Hey JARVIS" with openWakeWord, voice barge-in, pynput hotkeys

Status: accepted (Phase 2b, 2026-12-17). Recall and false triggers on the owner's
own voice and room are still to be measured; see "Open" below.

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

## Open
- **Recall and false triggers on the owner's voice and room** have not been
  measured yet. The laptop mic recorded digital silence during the final runs.
  - `uv run python scripts/wake_spike.py recall`, then `... false 300`.
  - If recall is below 7/10 or there is more than 1 false trigger per minute,
    switch to Porcupine (needs the owner's OK and a free AccessKey).
- Self-trigger over 5 long spoken replies on the real speakers.
- Streaming STT was not needed for these numbers.

## Consequences
- An always-on mic exists for the first time. It is off by default, shown by a
  red header badge, and switched by the Face, by Ctrl+Alt+M, or by config. It is
  audited (`voice.listening_toggled`, `voice.wake_detected` with the score only).
- The wake word authorises nothing (SECURITY.md).
- Two new dependencies: openWakeWord (Apache-2.0 code, CC BY-NC-SA models) and
  pynput (LGPL-3.0). Both are pure-Python wheels.
