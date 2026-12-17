# Phase 2b fix: raise "Hey JARVIS" recall (paste into Claude Code)

You are working in `C:\Users\shaur\Desktop\JARVIS` on branch `feat/phase2b-wake-word`.
Read `docs/DECISIONS/0007-*.md`, `backend/jarvis/voice/wake.py`, `backend/jarvis/voice/audio_io.py`,
`scripts/wake_spike.py`, `config/jarvis.toml` ([voice.wake]) and `SECURITY.md` before changing anything.

## Objective
Phase 2b failed its acceptance bar on the real mic. Measured by the user with `wake_spike.py`:
- recall **3/10** at threshold 0.5 (bar: at least 8/10)
- self-trigger: none (pass)
- false triggers in 5 min: **0** (pass, bar is at most 1)
- UI checks (minimised browser, barge-in, 3 hotkeys, mic icon off): all pass

There is a lot of false-trigger headroom, so the detector is probably too strict for this
voice and mic, or the audio reaching it is too quiet or distorted. Find out which with data, then
fix it with the smallest change that meets the bar. Do not switch engines in this task.

## Step 1: diagnose (scripts only, no product changes yet)
Extend `scripts/wake_spike.py`:
1. At start, print the input device name, host API, default sample rate, and whether the 16 kHz
   stream was opened natively.
2. In `recall`, for every prompt print: best score, peak and median frame RMS in dBFS, and
   detected yes/no. At the end print the sorted list of best scores.
3. Add `--save-clips` to `recall`. It writes each prompt's 6 s window as a 16 kHz mono int16 WAV to
   `%LOCALAPPDATA%\JARVIS\wake_clips\pos\` (outside the repo). Print the folder path. Also add a
   `negatives SECONDS` subcommand that records the user talking normally and saves it as 3 s WAVs
   under `wake_clips\neg\`, and a `purge` subcommand that deletes `wake_clips` entirely.
4. Add an offline `sweep` subcommand. It replays the saved pos/neg WAVs through a fresh model in
   1280-sample frames and prints recall and false detections for thresholds 0.05, 0.1, 0.15, 0.2,
   0.3, 0.4 and 0.5. Reset the model between clips.

Then ask me to run, and wait for my output:
```
uv run python scripts/wake_spike.py recall --save-clips
uv run python scripts/wake_spike.py recall --save-clips     # second run, about 1.5 m from the laptop
uv run python scripts/wake_spike.py negatives 180
uv run python scripts/wake_spike.py sweep
```
Also tell me to check Windows Sound settings > Input > the mic > "Audio enhancements" and input
volume, and to note what they are set to.

## Step 2: pick the fix from the data
Report a short table (threshold, recall, false detections) and a diagnosis, then apply exactly one
of these:

- **A. Level problem** (peak speech below about -30 dBFS, or best scores rise a lot when I speak
  louder): fix the input path. Options: a fixed pre-gain in the wake path only (config
  `voice.wake.input_gain_db`, clipped, default 0), choosing the right device or host API, or
  telling me which Windows setting to change. Re-run sweep after.
- **B. Threshold problem** (most missed best scores are between about 0.15 and 0.5): lower
  `voice.wake.threshold` to the highest value that gives at least 9/10 on both saved runs in the
  sweep. Keep `threshold_while_speaking` at least 0.3 above it, and keep the existing self-voice
  guard.
- **C. Voice mismatch** (scores spread out, and a threshold that reaches the recall bar also
  gives false hits on the negatives): add openWakeWord's **custom verifier**. It is a small
  per-speaker logistic regression on top of `hey_jarvis` (`openwakeword.train_custom_verifier`
  and `Model(custom_verifier_models=..., custom_verifier_threshold=...)` in openwakeword 0.6.0;
  check the installed version's signature first). Note that `train_custom_verifier` iterates
  over its clip arguments, so pass lists of file paths even though the docstring says
  directories.
  - Train it from at least 20 positive clips, the 3 min of negatives, **and** about 60 s of JARVIS's
    own Kokoro output saying sentences with "JARVIS" in them, as extra negatives. Add a
    `train-verifier` subcommand for this.
  - Save it to `%LOCALAPPDATA%\JARVIS\models\hey_jarvis_verifier.pkl`.
  - Config: `voice.wake.verifier = ""` (path, empty = off) and `voice.wake.verifier_threshold`.
  - Add `scikit-learn` to the `voice` extra only.
  - The verifier file is a pickle, and loading a pickle runs code. Load it only from that
    LOCALAPPDATA path, refuse any path outside it, and log a warning if the file is not owned by
    the current user. Document this in SECURITY.md.
- If the missed prompts score below about 0.05 even when spoken loudly and clearly, stop. Don't
  build anything. Report it, because then the pretrained model doesn't hear this voice at all and
  we need a trained model or another engine. That is my call.

## Privacy and security
- Voice clips are only written when `--save-clips`, `negatives` or `train-verifier` is run by hand.
  The product path still keeps audio in memory only.
- `wake_clips` and the models folder live in LOCALAPPDATA. Make sure `.gitignore` would also
  exclude `*.wav` and `*.pkl` if someone copies them into the repo.
- No clip content or scores go into the audit log, only "wake detected" events as today.

## Tests
- Unit tests for: the dBFS helper, the threshold sweep logic on synthetic score streams, the
  gain clipping (if A), the config validation (threshold_while_speaking > threshold), and the
  verifier path guard (if C), with no mic and no model downloads.
- The full test suite and ruff must pass before each commit.

## Acceptance (I run these and report)
- `recall` at least 8/10 in **two** live runs (normal distance and about 1.5 m), at the new
  settings.
- `false 600` (10 min with me talking and a YouTube video playing): at most 2 detections.
- `self`: 0 self-triggers.
- In the app: wake word works with the browser minimised, and barge-in still works.

## Docs
Update ADR-0007 (add a "Tuning results" section with the sweep table and the chosen fix),
PROJECT_STATUS.md, CHANGELOG.md, SECURITY.md (clips and verifier), and the comments in
`config/jarvis.toml`.

## Git
Small commits on `feat/phase2b-wake-word` with conventional messages. Do **not** add
Co-Authored-By lines, "Generated with" footers, or any Claude attribution. Ask me before
pushing.
