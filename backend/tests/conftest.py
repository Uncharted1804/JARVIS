from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jarvis.app import create_app
from jarvis.brain.provider import BrainEvent, Done, Message, ProviderHealth, TextDelta, Usage
from jarvis.config import AuditConfig, Settings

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


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        audit=AuditConfig(dir=tmp_path / "logs"),
        token_file=tmp_path / "session.token",
    )


@pytest.fixture
def make_client(settings: Settings):
    clients: list[TestClient] = []

    def _make(provider: FakeProvider | None = None, **overrides) -> TestClient:
        s = settings.model_copy(update=overrides) if overrides else settings
        app = create_app(
            s, provider=provider or FakeProvider(), token=TOKEN, restrict_token_file=False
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
