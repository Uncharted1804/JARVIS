"""Phase 4: sessions and messages on disk (ADR-0010)."""

from __future__ import annotations

import asyncio
import time

import pytest

from jarvis.memory.db import Database
from jarvis.memory.sessions import SessionRepo
from jarvis.memory.store import MemoryStore
from jarvis.sessions import SessionStore


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "memory.db")
    yield d
    d.close()


# ---- sessions --------------------------------------------------------------------------


def test_sessions_and_messages_survive_a_reopen_including_tool_blocks(tmp_path) -> None:
    d = Database(tmp_path / "m.db")
    store = SessionStore(50, SessionRepo(d))
    s = store.create()
    store.add_user(s, "What's the weather in Pune?")
    blocks = [
        {"type": "text", "text": "Sunny, 31 °C."},
        {"type": "tool_use", "id": "t1", "name": "web_search", "input": {"query": "pune"}},
    ]
    store.add_assistant(s, blocks)
    store.rename(s.id, "Pune weather")
    gone = store.create()
    store.delete(gone.id)
    d.close()  # flushes queued writes

    d2 = Database(tmp_path / "m.db")
    try:
        again = SessionStore(50, SessionRepo(d2))
        assert again.load() == 1
        s2 = again.get(s.id)
        assert s2 is not None and s2.title == "Pune weather" and s2.user_turns == 1
        assert s2.messages == [
            {"role": "user", "content": "What's the weather in Pune?"},
            {"role": "assistant", "content": blocks},
        ]
        assert again.get(gone.id) is None
    finally:
        d2.close()


def test_a_dropped_turn_is_never_stored(tmp_path) -> None:
    d = Database(tmp_path / "m.db")
    store = SessionStore(50, SessionRepo(d))
    s = store.create()
    store.add_user(s, "refused one")
    store.drop_last_user(s)
    d.close()
    d2 = Database(tmp_path / "m.db")
    try:
        assert asyncio.run(SessionRepo(d2).messages(s.id)) == []
    finally:
        d2.close()


async def test_deleting_a_session_keeps_its_episode(db) -> None:
    repo = SessionRepo(db)
    store = SessionStore(50, repo)
    s = store.create()
    store.add_user(s, "hi")
    store.add_assistant(s, "Hello.")
    ms = MemoryStore(db)
    await ms.save_episode(s.id, "On Monday, Shaurya asked about Pune.")
    store.delete(s.id)
    assert await repo.messages(s.id) == []
    assert [m.kind for m in await ms.list()] == ["episode"]


async def test_prune_drops_old_sessions_only(db) -> None:
    repo = SessionRepo(db)
    store = SessionStore(50, repo)
    old, new = store.create(), store.create()
    await db.call(lambda c: c.execute("UPDATE sessions SET updated_at = 0 WHERE id = ?", (old.id,)))
    assert await repo.prune(time.time() - 86400) == [old.id]
    store.forget_loaded(old.id)
    assert [s.id for s in store.list()] == [new.id]
