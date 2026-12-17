"""Voice model files: a pinned manifest, verification, and an explicit fetch command.

Policy (ADR-0006):
- Files come only from the official sources: the kokoro-onnx GitHub release
  `model-files-v1.1`, the `Systran/faster-whisper-*` repositories on Hugging Face,
  pinned to a commit, and openWakeWord's GitHub release `v0.5.1` (the URLs its own
  `download_models()` uses).
- Every file is checked against a hash the source publishes: GitHub's asset SHA-256
  digest, Hugging Face's LFS SHA-256 for `model.bin`, and Hugging Face's git blob id
  (SHA-1 of "blob <size>\\0<bytes>") for the small text files. openWakeWord's 2023
  release assets have no published digest: they are pinned to the SHA-256 of the files
  first downloaded from that release (2026-12-17; sizes match the release API).
- The openWakeWord pretrained models are CC BY-NC-SA 4.0 (non-commercial use only).
- The Bridge never downloads at runtime. If a file is missing it reports
  `voice_models_missing` with the command to run:

      uv run python -m jarvis.voice.models fetch     (scripts\\fetch-voice-models.ps1)
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

FETCH_COMMAND = r"powershell -ExecutionPolicy Bypass -File scripts\fetch-voice-models.ps1"

_KOKORO = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1"
_HF = "https://huggingface.co/Systran/faster-whisper-{size}/resolve/{rev}/{name}"

# Shared by every faster-whisper size at the pinned revisions below.
_TOKENIZER = ("tokenizer.json", 2203239, "git", "7818adb6de9fa3064d3ff81226fdd675be1f6344")
_VOCAB = ("vocabulary.txt", 459861, "git", "c9074644d9d1205686f16d411564729461324b75")

_WHISPER: dict[str, tuple[str, list[tuple[str, int, str, str]]]] = {
    "base": (
        "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66",
        [
            ("config.json", 2309, "git", "867cf1a0fece1394e01d55e287ba2f09a577c046"),
            (
                "model.bin",
                145217532,
                "sha256",
                "d01c3014881c9c6f3133c182f3d2887eb6ca1c789a7538c5c007196857a0a6a9",
            ),
            _TOKENIZER,
            _VOCAB,
        ],
    ),
    "small": (
        "536b0662742c02347bc0e980a01041f333bce120",
        [
            ("config.json", 2370, "git", "e5047537059bd8f182d9ca64c470201585015187"),
            (
                "model.bin",
                483546902,
                "sha256",
                "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671",
            ),
            _TOKENIZER,
            _VOCAB,
        ],
    ),
    "medium": (
        "08e178d48790749d25932bbc082711ddcfdfbc4f",
        [
            ("config.json", 2257, "git", "242aa06a480a7b5509375c645097e87af5136774"),
            (
                "model.bin",
                1527906378,
                "sha256",
                "9b45e1009dcc4ab601eff815b61d80e60ce3fd8c74c1a14f4a282258286b51ae",
            ),
            _TOKENIZER,
            _VOCAB,
        ],
    ),
}

# Full-precision model: on this CPU it synthesises ~10x faster than the int8 file
# (RTF 0.37 vs ~4, measured in the Phase 2a spike).
KOKORO_MODEL = "kokoro-v1.0.onnx"
KOKORO_VOICES = "voices-v1.0.bin"
_KOKORO_FILES = [
    (
        KOKORO_MODEL,
        325505369,
        "sha256",
        "beb0d1848dee9a49da392cc3df26958d46cfa35d321edf434f52949153f0df3a",
    ),
    (
        KOKORO_VOICES,
        28214398,
        "sha256",
        "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
    ),
]


_OWW = "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1"
# Wake word (Phase 2b): the hey_jarvis classifier, its two shared feature models, and the
# Silero VAD build openWakeWord ships (used for end of speech after the wake word).
_WAKE_FILES = [
    (
        "hey_jarvis_v0.1.onnx",
        1271370,
        "sha256",
        "94a13cfe60075b132f6a472e7e462e8123ee70861bc3fb58434a73712ee0d2cb",
    ),
    (
        "melspectrogram.onnx",
        1087958,
        "sha256",
        "ba2b0e0f8b7b875369a2c89cb13360ff53bac436f2895cced9f479fa65eb176f",
    ),
    (
        "embedding_model.onnx",
        1326578,
        "sha256",
        "70d164290c1d095d1d4ee149bc5e00543250a7316b59f31d056cff7bd3075c1f",
    ),
    (
        "silero_vad.onnx",
        1807522,
        "sha256",
        "a35ebf52fd3ce5f1469b2a36158dba761bc47b973ea3382b3186ca15b1f5af28",
    ),
]


@dataclass(frozen=True)
class ModelFile:
    path: Path  # absolute destination
    url: str
    size: int
    algo: str  # "sha256" | "git" (Hugging Face git blob id)
    digest: str


def whisper_dir(models_dir: Path, size: str) -> Path:
    return models_dir / "whisper" / f"faster-whisper-{size}"


def kokoro_dir(models_dir: Path) -> Path:
    return models_dir / "kokoro"


def wake_dir(models_dir: Path) -> Path:
    return models_dir / "openwakeword"


def wake_manifest(models_dir: Path) -> list[ModelFile]:
    return [
        ModelFile(wake_dir(models_dir) / name, f"{_OWW}/{name}", size, algo, digest)
        for name, size, algo, digest in _WAKE_FILES
    ]


def wake_missing(models_dir: Path) -> list[ModelFile]:
    """Wake-word files absent or of the wrong size (voice works without them)."""
    return [
        f
        for f in wake_manifest(models_dir)
        if not f.path.is_file() or f.path.stat().st_size != f.size
    ]


def manifest(models_dir: Path, stt_model: str) -> list[ModelFile]:
    rev, files = _WHISPER[stt_model]
    out = [
        ModelFile(
            whisper_dir(models_dir, stt_model) / name,
            _HF.format(size=stt_model, rev=rev, name=name),
            size,
            algo,
            digest,
        )
        for name, size, algo, digest in files
    ]
    out += [
        ModelFile(kokoro_dir(models_dir) / name, f"{_KOKORO}/{name}", size, algo, digest)
        for name, size, algo, digest in _KOKORO_FILES
    ]
    return out


def missing(models_dir: Path, stt_model: str) -> list[ModelFile]:
    """Files that are absent or have the wrong size. Cheap: no hashing, no network."""
    return [
        f
        for f in manifest(models_dir, stt_model)
        if not f.path.is_file() or f.path.stat().st_size != f.size
    ]


def _digest(path: Path, algo: str, size: int) -> str:
    if algo == "sha256":
        h = hashlib.sha256()
    else:
        # Hugging Face publishes git blob ids (SHA-1) for its small, non-LFS text files;
        # that is the only hash the source offers for them. Large files use SHA-256.
        h = hashlib.sha1(b"blob %d\0" % size, usedforsecurity=False)
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def verify(f: ModelFile) -> bool:
    return (
        f.path.is_file()
        and f.path.stat().st_size == f.size
        and _digest(f.path, f.algo, f.size) == f.digest
    )


def _download(f: ModelFile, log=print, retries: int = 3) -> None:
    f.path.parent.mkdir(parents=True, exist_ok=True)
    part = f.path.with_name(f.path.name + ".part")
    for attempt in range(1, retries + 1):
        try:
            if not f.url.startswith("https://"):
                raise ValueError(f"refusing non-https URL {f.url}")
            req = urllib.request.Request(f.url, headers={"User-Agent": "jarvis-model-fetch"})  # noqa: S310
            with urllib.request.urlopen(req, timeout=60) as r, part.open("wb") as out:  # noqa: S310
                done, last = 0, time.monotonic()
                while chunk := r.read(1 << 20):
                    out.write(chunk)
                    done += len(chunk)
                    if time.monotonic() - last > 2:
                        log(f"  {f.path.name}: {done / 1e6:.0f} / {f.size / 1e6:.0f} MB")
                        last = time.monotonic()
            got = _digest(part, f.algo, part.stat().st_size)
            if part.stat().st_size != f.size or got != f.digest:
                part.unlink(missing_ok=True)
                raise ValueError(f"hash mismatch for {f.path.name} (got {got[:12]}…)")
            part.replace(f.path)
            return
        except Exception as e:
            part.unlink(missing_ok=True)
            if attempt == retries or isinstance(e, ValueError):
                raise
            log(f"  retry {attempt}/{retries - 1} for {f.path.name}: {e}")
            time.sleep(3 * attempt)


def fetch(models_dir: Path, stt_model: str, log=print) -> int:
    """Download and verify anything missing or corrupt. Returns a process exit code."""
    failed = 0
    for f in manifest(models_dir, stt_model) + wake_manifest(models_dir):
        rel = f.path.relative_to(models_dir)
        if verify(f):
            log(f"ok        {rel}")
            continue
        log(f"download  {rel}  ({f.size / 1e6:.0f} MB) from {f.url}")
        try:
            _download(f, log)
            log(f"verified  {rel}  ({f.algo} {f.digest[:12]}…)")
        except Exception as e:
            failed += 1
            log(f"FAILED    {rel}: {e}")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    from jarvis.config import Settings

    ap = argparse.ArgumentParser(prog="python -m jarvis.voice.models")
    ap.add_argument("command", choices=["fetch", "verify", "status"])
    args = ap.parse_args(argv)
    v = Settings().voice
    if args.command == "fetch":
        print(f"models dir: {v.models_dir}  (STT model: {v.stt.model})")
        return fetch(v.models_dir, v.stt.model)
    if args.command == "verify":
        every = manifest(v.models_dir, v.stt.model) + wake_manifest(v.models_dir)
        bad = [f for f in every if not verify(f)]
        for f in every:
            print(("BAD  " if f in bad else "ok   ") + str(f.path.relative_to(v.models_dir)))
        return 1 if bad else 0
    gone = missing(v.models_dir, v.stt.model)
    print("models_present=" + ("no" if gone else "yes"))
    wake_gone = wake_missing(v.models_dir)
    print("wake_models_present=" + ("no" if wake_gone else "yes"))
    for f in gone + wake_gone:
        print("missing=" + str(f.path.relative_to(v.models_dir)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
