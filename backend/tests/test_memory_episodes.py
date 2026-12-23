"""Phase 4: episode summaries of finished conversations (ADR-0010)."""

from __future__ import annotations

import asyncio
import time

import pytest

from jarvis.audit import AuditLog
from jarvis.brain.provider import Done, TextDelta, Usage
from jarvis.config import MemoryConfig
from jarvis.memory.db import Database
from jarvis.memory.episodes import EpisodeWriter, clean_summary, transcript
from jarvis.memory.service import MemoryService
from jarvis.memory.sessions import SessionRepo
from jarvis.memory.store import MemoryStore
from jarvis.sessions import SessionStore
from tests.conftest import FakeProvider


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "memory.db")
    yield d
    d.close()


@pytest.fixture
def audit(tmp_path):
    return AuditLog(tmp_path / "logs", log_content=False)


def _service(db, audit=None, **cfg) -> MemoryService:
    c = MemoryConfig(db_path=db.path, **cfg)
    return MemoryService(MemoryStore(db), c, audit=audit, user_name="Shaurya")


# ---- episodes ----------------------------------------------------------------------------


def _summary_provider(text: str) -> FakeProvider:
    done = Done(usage=Usage(10, 5), stop_reason="end_turn", model="qwen3:8b")
    return FakeProvider(events=[TextDelta(text), done])


def _chat(store: SessionStore, turns: int):
    s = store.create()
    for i in range(turns):
        store.add_user(s, f"Question {i} about the Goa trip")
        store.add_assistant(s, f"Answer {i}.")
    return s


async def test_episode_written_for_an_idle_session_with_enough_turns(db) -> None:
    repo = SessionRepo(db)
    store = SessionStore(50, repo)
    svc = _service(db)
    long, short = _chat(store, 4), _chat(store, 2)
    p = _summary_provider("**On Monday,** Shaurya planned a Goa trip and picked dates.")
    clock = [time.time()]
    w = EpisodeWriter(
        svc.cfg,
        svc,
        store,
        repo,
        p,
        busy=lambda: False,
        user_name="Shaurya",
        now=lambda: clock[0],
    )
    assert await w.tick() == 0  # not idle yet
    clock[0] += 16 * 60
    assert w.due() == [long.id]
    assert await w.tick() == 1
    eps = await svc.store.live(("episode",))
    assert [(e.session_id, e.text) for e in eps] == [
        (long.id, "On Monday, Shaurya planned a Goa trip and picked dates.")
    ]
    assert p.think_seen == [False] and p.tools_seen == [None]
    prompt = p.calls[0][0]["content"]
    assert "Shaurya: Question 0 about the Goa trip" in prompt and "JARVIS: Answer 3." in prompt
    assert await w.tick() == 0  # already covered
    assert short.id not in w.due()


async def test_episode_waits_while_busy_or_paused(db) -> None:
    repo = SessionRepo(db)
    store = SessionStore(50, repo)
    svc = _service(db)
    _chat(store, 5)
    later = time.time() + 3600
    busy = [True]
    p = _summary_provider("On Monday, they planned a Goa trip.")
    w = EpisodeWriter(svc.cfg, svc, store, repo, p, busy=lambda: busy[0], now=lambda: later)
    assert await w.tick() == 0 and p.calls == []
    busy[0] = False
    await svc.set_paused(True)
    assert await w.tick() == 0 and p.calls == []


async def test_episode_off_switch(db) -> None:
    repo = SessionRepo(db)
    store = SessionStore(50, repo)
    svc = _service(db, episodes=False)
    _chat(store, 5)
    p = _summary_provider("On Monday, x.")
    w = EpisodeWriter(svc.cfg, svc, store, repo, p, busy=lambda: False, now=lambda: 1e12)
    assert await w.tick() == 0 and p.calls == []


async def test_a_chat_turn_preempts_the_summary(db) -> None:
    repo = SessionRepo(db)
    store = SessionStore(50, repo)
    svc = _service(db)
    s = _chat(store, 4)
    p = FakeProvider(deltas=["On Monday, ", "they ", "planned ", "a trip."], delay=0.2)
    w = EpisodeWriter(svc.cfg, svc, store, repo, p, busy=lambda: False)
    task = asyncio.create_task(w.summarise(s.id, list(s.messages), 4))
    await asyncio.sleep(0.05)
    w.preempt()
    assert await task is False
    assert await svc.store.live(("episode",)) == []


async def test_a_new_summary_supersedes_the_sessions_previous_one(db) -> None:
    svc = _service(db)
    a = await svc.store.save_episode("s1", "On Monday, they planned a trip.")
    b = await svc.store.save_episode("s1", "On Monday, they planned a trip and booked it.")
    c = await svc.store.save_episode("s2", "On Tuesday, they talked about cricket.")
    assert b.superseded == [a.memory.id] and c.superseded == []


def test_transcript_and_cleanup() -> None:
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "text", "text": "Hello."}]},
    ]
    assert transcript(msgs, "Shaurya") == "Shaurya: hi\nJARVIS: Hello."
    assert clean_summary("- **On Monday,** they\n- talked.") == "On Monday, they talked."
