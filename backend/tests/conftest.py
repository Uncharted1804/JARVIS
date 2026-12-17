from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from jarvis.app import create_app
from jarvis.brain.provider import BrainEvent, Done, Message, ProviderHealth, TextDelta, Usage
from jarvis.config import AuditConfig, Settings, VoiceConfig
from jarvis.voice.audio_io import MicUnavailable
from jarvis.voice.manager import VoiceManager
from jarvis.voice.stt import STTError, Transcript

TOKEN = "test-token-not-a-secret"
ORIGIN = "http://127.0.0.1:5173"


class FakeProvider:
    """No network, no cost. Streams canned deltas; can be made slow for cancel tests.

    Behaves like the local Ollama provider by default; ``paid=True`` makes it behave like
    the Claude provider (cost meter and daily cap apply).
    """

    def __init__(
        self,
        deltas: list[str] | None = None,
        delay: float = 0.0,
        usage: Usage | None = None,
        stop_reason: str = "end_turn",
        events: list[BrainEvent] | None = None,
        paid: bool = False,
    ) -> None:
        self.paid = paid
        self.name = "claude" if paid else "ollama"
        self.model = "claude-opus-5-5" if paid else "qwen3:8b"
        self.reachable = True
        self.model_present = True
        self.deltas = deltas if deltas is not None else ["Good ", "evening, ", "sir."]
        self.delay = delay
        self.usage = usage or Usage(input_tokens=1000, output_tokens=100)
        self.stop_reason = stop_reason
        self.events = events
        self.calls: list[list[Message]] = []
        self.has_credential = True

    async def health(self) -> ProviderHealth:
        if self.paid:
            return ProviderHealth(
                self.name, self.model, None, None, credential_present=self.has_credential
            )
        return ProviderHealth(
            self.name,
            self.model,
            self.reachable,
            self.model_present if self.reachable else None,
        )

    async def stream_chat(
        self, messages: list[Message], *, cancel: asyncio.Event
    ) -> AsyncIterator[BrainEvent]:
        self.calls.append(messages)
        if self.events is not None:
            for ev in self.events:
                yield ev
            return
        for d in self.deltas:
            if cancel.is_set():
                return
            if self.delay:
                await asyncio.sleep(self.delay)
            yield TextDelta(d)
        yield Done(
            usage=self.usage,
            stop_reason=self.stop_reason,
            model=self.model,
            content=[{"type": "text", "text": "".join(self.deltas)}] if self.paid else [],
            tokens_per_s=None if self.paid else 42.5,
            done_reason=None if self.paid else "stop",
        )


# ---- voice fakes: no microphone, no speaker, no models, no GPU --------------------------


class FakeRecorder:
    def __init__(self, audio: np.ndarray | None = None, blocked: bool = False) -> None:
        # Default: 2 s of quiet noise (well above digital silence).
        rng = np.random.default_rng(0)
        self.audio = (
            audio if audio is not None else (rng.standard_normal(32000) * 0.01).astype(np.float32)
        )
        self.blocked = blocked
        self.starts = 0
        self.stops = 0
        self._active = False

    @property
    def level(self) -> float:
        return 0.25 if self._active else 0.0

    @property
    def active(self) -> bool:
        return self._active

    def start(self) -> None:
        if self.blocked:
            raise MicUnavailable("Error opening InputStream: Unanticipated host error")
        self.starts += 1
        self._active = True

    def stop(self) -> np.ndarray:
        self.stops += 1
        self._active = False
        return self.audio


class FakePlayer:
    """Plays instantly unless `hold` is set, in which case audio 'plays' until stop()."""

    def __init__(self, hold: bool = False) -> None:
        self.hold = hold
        self.enqueued: list[int] = []
        self.stops = 0
        self._drained = threading.Event()
        self._drained.set()

    @property
    def level(self) -> float:
        return 0.0 if self._drained.is_set() else 0.4

    def prepare(self, sample_rate: int) -> None:
        self.prepared = sample_rate

    def enqueue(self, samples: np.ndarray, sample_rate: int) -> None:
        self.enqueued.append(samples.size)
        if self.hold:
            self._drained.clear()

    def wait_drained(self, timeout: float | None = None) -> bool:
        return self._drained.wait(timeout)

    def stop(self) -> None:
        self.stops += 1
        self._drained.set()


class FakeSTT:
    model = "small"

    def __init__(
        self, text: str = "Good evening JARVIS, what can you do?", fail: bool = False
    ) -> None:
        self.text = text
        self.fail = fail
        self.calls = 0
        self._loaded = False
        self.warm_pings = 0

    def keep_warm(self) -> None:
        self.warm_pings += 1

    @property
    def device(self) -> str:
        return "cuda"

    @property
    def loaded(self) -> bool:
        return self._loaded

    async def load(self) -> None:
        self._loaded = True

    async def transcribe(self, audio: np.ndarray) -> Transcript:
        self.calls += 1
        if self.fail:
            raise STTError("Library cublas64_12.dll is not found")
        self._loaded = True
        return Transcript(self.text, 123, round(audio.size / 16000, 2))


class FakeTTS:
    voice = "bm_george"
    sample_rate = 24000

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.spoken: list[str] = []
        self._loaded = False

    @property
    def loaded(self) -> bool:
        return self._loaded

    async def load(self) -> None:
        self._loaded = True

    async def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        if self.fail:
            from jarvis.voice.tts import TTSError

            raise TTSError("espeak failed")
        self.spoken.append(text)
        return np.zeros(240 * len(text), dtype=np.float32), 24000


def make_voice(
    *,
    stt: FakeSTT | None = None,
    tts: FakeTTS | None = None,
    recorder: FakeRecorder | None = None,
    player: FakePlayer | None = None,
    models_present: bool = True,
    audit=None,
    **cfg,
) -> VoiceManager:
    vc = VoiceConfig(**{"enabled": True, "warmup": False, **cfg})
    return VoiceManager(
        vc,
        stt=stt or FakeSTT(),
        tts=tts or FakeTTS(),
        recorder=recorder or FakeRecorder(),
        player=player or FakePlayer(),
        audit=audit,
        models_present=lambda: models_present,
    )


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        audit=AuditConfig(dir=tmp_path / "logs"),
        token_file=tmp_path / "session.token",
        # Tests never load real voice models or open audio devices.
        voice=VoiceConfig(enabled=False, warmup=False, models_dir=tmp_path / "models"),
    )


@pytest.fixture
def make_client(settings: Settings):
    clients: list[TestClient] = []

    def _make(
        provider: FakeProvider | None = None, voice: VoiceManager | None = None, **overrides
    ) -> TestClient:
        s = settings.model_copy(update=overrides) if overrides else settings
        app = create_app(
            s,
            provider=provider or FakeProvider(),
            token=TOKEN,
            restrict_token_file=False,
            voice=voice,
        )
        c = TestClient(app)
        c.__enter__()
        clients.append(c)
        return c

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def new_session(client: TestClient) -> str:
    r = client.post("/api/sessions", headers=auth())
    assert r.status_code == 201
    return r.json()["id"]


def ws_connect(client: TestClient, token: str | None = TOKEN, origin: str | None = ORIGIN):
    url = "/ws" if token is None else f"/ws?token={token}"
    headers = {"origin": origin} if origin else {}
    return client.websocket_connect(url, headers=headers)


def recv_until(ws, predicate, limit: int = 200) -> list[dict]:
    out = []
    for _ in range(limit):
        m = ws.receive_json()
        out.append(m)
        if predicate(m):
            return out
    raise AssertionError(f"condition not met; got {out}")
