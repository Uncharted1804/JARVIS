"""`python -m jarvis.voice.check`: voice readiness as key=value lines for scripts.

Opens no audio stream (only lists devices), loads no model, uses no network.
"""

from __future__ import annotations

import ctypes.util
import importlib.util
import sys

from jarvis.config import Settings
from jarvis.voice import models


def main() -> int:
    v = Settings().voice
    print(f"voice_enabled={'yes' if v.enabled else 'no'}")
    gone = models.missing(v.models_dir, v.stt.model)
    print(f"voice_models={'present' if not gone else f'missing ({len(gone)} files)'}")
    print(f"stt={v.stt.model} on {v.stt.device}; tts={v.tts.voice}")
    wake_gone = models.wake_missing(v.models_dir)
    print(f"wake_models={'present' if not wake_gone else f'missing ({len(wake_gone)} files)'}")
    print(
        f"always_listening_at_start={'on' if v.wake.enabled else 'off'}; "
        f"hotkeys={'on' if v.hotkeys.enabled else 'off'} "
        f"({v.hotkeys.push_to_talk} talk, {v.hotkeys.stop} stop, "
        f"{v.hotkeys.toggle_listening} listening)"
    )
    wheels = importlib.util.find_spec("nvidia") is not None
    toolkit = ctypes.util.find_library("cublas64_12") is not None
    if wheels:
        gpu = "yes (voice-gpu extra)"
    elif toolkit:
        gpu = "yes (CUDA 12 toolkit on PATH)"
    else:
        gpu = "no - STT will use the CPU; for the GPU run: uv sync --extra voice-gpu"
    print(f"cuda_libs={gpu}")
    try:
        import sounddevice as sd

        print(f"mic={sd.query_devices(v.input_device or None, kind='input')['name']}")
        print(f"speaker={sd.query_devices(v.output_device or None, kind='output')['name']}")
    except Exception as e:
        print(f"audio_error={e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
