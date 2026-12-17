"""Pure helpers of scripts/wake_spike.py (no mic, no model)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "wake_spike.py"
_spec = importlib.util.spec_from_file_location("wake_spike", _PATH)
spike = importlib.util.module_from_spec(_spec)
sys.modules["wake_spike"] = spike
_spec.loader.exec_module(spike)


def test_importing_the_script_opens_no_audio_or_model() -> None:
    assert "sounddevice" not in vars(spike)
    assert "Model" not in vars(spike)


@pytest.mark.parametrize(
    ("rms", "db"),
    [(1.0, 0.0), (0.1, -20.0), (0.01, -40.0), (0.001, -60.0), (0.0, -120.0)],
)
def test_dbfs(rms: float, db: float) -> None:
    assert spike.dbfs(rms) == pytest.approx(db)


def test_frame_rms_full_scale_square_wave_is_0_dbfs() -> None:
    x = np.tile(np.array([32767, -32768], np.int16), 640)
    assert spike.dbfs(spike.frame_rms(x)) == pytest.approx(0.0, abs=0.01)
    assert spike.frame_rms(np.zeros(1280, np.int16)) == 0.0


def test_count_detections_applies_threshold_and_cooldown() -> None:
    scores = [0.0, 0.6, 0.7, 0.0, 0.0, 0.6, 0.0]
    assert spike.count_detections(scores, 0.5, cooldown_frames=1) == 3
    assert spike.count_detections(scores, 0.5, cooldown_frames=4) == 2
    assert spike.count_detections(scores, 0.5, cooldown_frames=10) == 1
    assert spike.count_detections(scores, 0.65, cooldown_frames=1) == 1
    assert spike.count_detections(scores, 0.8, cooldown_frames=1) == 0
    assert spike.count_detections([], 0.5, cooldown_frames=1) == 0


def test_sweep_table_on_synthetic_score_streams() -> None:
    near = [0.0, 0.12, 0.0]  # a positive that only a low threshold catches
    strong = [0.0, 0.9, 0.95]
    pos = {"r1": [near, strong, [0.0, 0.35]], "r2": [strong, [0.0]]}
    neg = [[0.0, 0.08, 0.0], [0.11, 0.0, 0.0, 0.0, 0.11], [0.0]]
    rows = spike.sweep_table(pos, neg, (0.05, 0.1, 0.3, 0.5), cooldown_frames=2)
    by = {r["threshold"]: r for r in rows}
    assert by[0.05]["runs"] == {"r1": (3, 3), "r2": (1, 2)}
    assert by[0.05]["false"] == 3  # 0.08, and 0.11 twice (4 frames apart > cooldown)
    assert by[0.1]["runs"]["r1"] == (3, 3)
    assert by[0.1]["false"] == 2
    assert by[0.3]["runs"] == {"r1": (2, 3), "r2": (1, 2)}
    assert by[0.3]["false"] == 0
    assert by[0.5]["runs"] == {"r1": (1, 3), "r2": (1, 2)}


def test_wav_round_trip_and_clip_dir_outside_repo(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    d = spike.clip_dir()
    assert d == tmp_path / "JARVIS" / "wake_clips"
    x = (np.sin(np.arange(16000) / 5) * 10000).astype(np.int16)
    spike.write_wav(d / "pos" / "r_p01.wav", x)
    assert np.array_equal(spike.read_wav(d / "pos" / "r_p01.wav"), x)
    spike.purge(None)
    assert not d.exists()


def test_gated_scores_follow_openwakeword_verifier_rule() -> None:
    base = [0.0, 0.03, 0.2, 0.9]
    ver = [None, 0.8, 0.1, 0.05]
    # Frames at or above the gate take the verifier's probability; others keep the base.
    assert spike.gated_scores(base, ver, 0.02) == [0.0, 0.8, 0.1, 0.05]
    assert spike.gated_scores(base, ver, 0.05) == [0.0, 0.03, 0.1, 0.05]
    # A strong base score the verifier rejects is not a detection.
    assert spike.count_detections(spike.gated_scores(base, ver, 0.05), 0.5, 1) == 0
    assert spike.count_detections(spike.gated_scores(base, ver, 0.02), 0.5, 1) == 1


def test_halves_are_contiguous() -> None:
    assert spike.halves([1, 2, 3, 4, 5]) == ([1, 2], [3, 4, 5])
    assert spike.halves([]) == ([], [])
