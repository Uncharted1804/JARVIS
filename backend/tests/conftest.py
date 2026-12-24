from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import ClassVar

import numpy as np
import pytest
from fastapi.testclient import TestClient

import jarvis.app
from jarvis.app import create_app
from jarvis.brain.provider import BrainEvent, Done, Message, ProviderHealth, TextDelta, Usage
from jarvis.config import AuditConfig, MemoryConfig, Settings, VoiceConfig
from jarvis.mcp.config import McpConfig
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
        rounds: list[list[BrainEvent]] | None = None,
        structured=None,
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
        self.tools_seen: list[list[dict] | None] = []
        self.think_seen: list[bool | None] = []
        self.context_seen: list[str | None] = []
        # Memory judge calls (ADR-0010): structured(system, user, schema) -> dict | None.
        self.structured_fn = structured
        self.structured_calls: list[tuple[str, str]] = []
        # Scripted tool rounds: each stream_chat call plays the next list of events.
        self.rounds = list(rounds) if rounds is not None else None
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

    async def structured(self, system, user, schema, *, num_predict=96):
        self.structured_calls.append((system, user))
        return self.structured_fn(system, user, schema) if self.structured_fn else None

    async def stream_chat(
        self,
        messages: list[Message],
        *,
        cancel: asyncio.Event,
        tools: list[dict] | None = None,
        think: bool | None = None,
        context: str | None = None,
    ) -> AsyncIterator[BrainEvent]:
        self.calls.append(list(messages))
        self.tools_seen.append(tools)
        self.think_seen.append(think)
        self.context_seen.append(context)
        if self.rounds is not None:
            events = self.rounds.pop(0) if self.rounds else [TextDelta("(no more script)")]
            for ev in events:
                if cancel.is_set():
                    return
                if self.delay:
                    await asyncio.sleep(self.delay)
                yield ev
            if not any(isinstance(e, Done) for e in events):
                yield Done(usage=self.usage, stop_reason="end_turn", model=self.model)
            return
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
        self.opens = 0  # times the (single, shared) device stream was opened
        self._recording = False
        self.sink = None  # always-listening consumer
        self.listening = threading.Event()  # set when the wake listener is attached

    @property
    def level(self) -> float:
        return 0.25 if self.active else 0.0

    @property
    def active(self) -> bool:  # the device stream is open
        return self._recording or self.sink is not None

    def _open(self) -> None:
        if self.blocked:
            raise MicUnavailable("Error opening InputStream: Unanticipated host error")
        if not self.active:
            self.opens += 1

    def start(self) -> None:
        self._open()
        self.starts += 1
        self._recording = True

    def stop(self) -> np.ndarray:
        self.stops += 1
        self._recording = False
        return self.audio

    def listen(self, sink) -> None:
        self._open()
        self.sink = sink
        self.listening.set()

    def unlisten(self) -> None:
        self.sink = None

    def feed(self, *kinds: str, frames: int = 1) -> None:
        """Push 80 ms blocks into the wake listener: "wake", "speech" or "quiet"."""
        for kind in kinds:
            for _ in range(frames):
                block = np.full(1280, 0.001, np.float32)
                block[:4] = WAKE_MARKS[kind]
                if self.sink is not None:
                    self.sink(block, 16000)


# First samples of a fed block say what it "contains" (read by the fakes below).
WAKE_MARKS = {"wake": 0.9, "speech": 0.3, "quiet": 0.001}


class FakeWakeDetector:
    def __init__(self, score: float = 0.9) -> None:
        self.wake_score = score
        self.loaded = False
        self.resets = 0

    def load(self) -> None:
        self.loaded = True

    def score(self, frame: np.ndarray) -> float:
        return self.wake_score if frame[0] > 0.6 * 32767 else 0.0

    def reset(self) -> None:
        self.resets += 1


class FakeVAD:
    def load(self) -> None:
        pass

    def prob(self, frame: np.ndarray) -> float:
        return 0.95 if 0.1 * 32767 < frame[0] < 0.6 * 32767 else 0.02

    def reset(self) -> None:
        pass


class FakeHotkeys:
    """Stands in for the pynput listener: tests call `press(action)` from any thread."""

    instances: ClassVar[list[FakeHotkeys]] = []

    def __init__(self, bindings, hold, on_action) -> None:
        self.bindings, self.hold, self.on_action = bindings, hold, on_action
        self.running = False
        self.error = None
        FakeHotkeys.instances.append(self)

    def start(self) -> None:
        self.running = True

    def stop(self) -> None:
        self.running = False

    def press(self, action: str) -> None:
        self.on_action(action)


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
    wake: FakeWakeDetector | None = None,
    wake_present: bool = True,
    hotkeys: bool = False,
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
        wake_detector=wake or FakeWakeDetector(),
        vad=FakeVAD(),
        wake_present=lambda: wake_present,
        hotkeys_factory=FakeHotkeys if hotkeys else None,
    )


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        audit=AuditConfig(dir=tmp_path / "logs"),
        token_file=tmp_path / "session.token",
        # Tests never touch the real %LOCALAPPDATA%\JARVIS\memory.db.
        memory=MemoryConfig(db_path=tmp_path / "memory.db"),
        # Tests never load real voice models or open audio devices.
        voice=VoiceConfig(enabled=False, warmup=False, models_dir=tmp_path / "models"),
    )


@pytest.fixture
def make_client(settings: Settings):
    clients: list[TestClient] = []

    def _make(
        provider: FakeProvider | None = None,
        voice: VoiceManager | None = None,
        tools: list | None = None,
        memory_tools: bool | None = None,
        mcp_config=None,
        catalog=None,
        memory_reader=None,
        **overrides,
    ) -> TestClient:
        s = settings.model_copy(update=overrides) if overrides else settings
        app = create_app(
            s,
            provider=provider or FakeProvider(),
            token=TOKEN,
            restrict_token_file=False,
            voice=voice,
            tools=tools,
            memory_tools=memory_tools,
            # Tests never start the real MCP servers or read the real catalog.
            mcp_config=mcp_config if mcp_config is not None else McpConfig(),
            catalog=catalog if catalog is not None else [],
            # Never the real %LOCALAPPDATA%\JARVIS\capabilities.json.
            overrides_file=settings.audit.dir.parent / "capabilities.json",
            # Never the machine's real committed memory (the guard only runs for a
            # provider that can unload; FakeProvider can't).
            memory_reader=memory_reader if memory_reader is not None else (lambda: None),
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


@contextlib.contextmanager
def ws_connect(client: TestClient, token: str | None = TOKEN, origin: str | None = ORIGIN):
    """The Face's handshake: connect, then the token as the first message (Phase 5c).
    token=None sends nothing (the Bridge then closes with 4401 after AUTH_TIMEOUT_S)."""
    headers = {"origin": origin} if origin else {}
    with client.websocket_connect("/ws", headers=headers) as ws:
        if token is not None:
            ws.send_json({"type": "auth", "token": token})
        yield ws


def recv_until(ws, predicate, limit: int = 200) -> list[dict]:
    out = []
    for _ in range(limit):
        m = ws.receive_json()
        out.append(m)
        if predicate(m):
            return out
    raise AssertionError(f"condition not met; got {out}")


@pytest.fixture(autouse=True)
def _short_ws_auth_timeout(monkeypatch) -> None:
    """A Face that never sends its token is refused after this long (5 s in the app)."""
    monkeypatch.setattr(jarvis.app, "AUTH_TIMEOUT_S", 0.5)
