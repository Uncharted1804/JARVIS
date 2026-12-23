"""Phase 4: memory.db schema and migrations, the memory store, search, supersede and
the secret filter (ADR-0010)."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from jarvis.memory import db as dbmod
from jarvis.memory.db import SCHEMA_VERSION, Database, migrate
from jarvis.memory.secrets import secret_reason
from jarvis.memory.store import MemoryStore, content_words, overlap


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "memory.db")
    yield d
    d.close()


# ---- schema ----------------------------------------------------------------------------


def test_migrates_an_empty_database(tmp_path) -> None:
    d = Database(tmp_path / "m.db")
    try:
        tables = {
            r[0]
            for r in d.run(
                lambda c: c.execute("SELECT name FROM sqlite_master WHERE type IN ('table')")
            ).fetchall()
        }
        assert {"sessions", "messages", "memories", "meta", "memories_fts"} <= tables
        assert d.run(lambda c: c.execute("PRAGMA user_version").fetchone()[0]) == SCHEMA_VERSION
        assert d.run(lambda c: c.execute("PRAGMA journal_mode").fetchone()[0]) == "wal"
        assert d.run(lambda c: c.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
        assert d.fts is True
    finally:
        d.close()


def test_reopen_is_a_no_op_and_keeps_data(tmp_path) -> None:
    async def go() -> None:
        d = Database(tmp_path / "m.db")
        await MemoryStore(d).save("Prefers Celsius", "preference")
        d.close()
        d2 = Database(tmp_path / "m.db")
        try:
            assert [m.text for m in await MemoryStore(d2).list()] == ["Prefers Celsius"]
            assert migrate(d2.con, True) == SCHEMA_VERSION  # already current
        finally:
            d2.close()

    asyncio.run(go())


def test_refuses_a_newer_schema(tmp_path) -> None:
    con = sqlite3.connect(tmp_path / "m.db")
    con.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    con.close()
    with pytest.raises(RuntimeError, match="newer"):
        Database(tmp_path / "m.db")


def test_a_failed_migration_leaves_the_version_unchanged(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(dbmod, "MIGRATIONS", [lambda fts: "CREATE TABLE x (a); BOGUS SQL;"])
    monkeypatch.setattr(dbmod, "SCHEMA_VERSION", 1)
    con = sqlite3.connect(tmp_path / "m.db", isolation_level=None)
    with pytest.raises(sqlite3.OperationalError):
        dbmod.migrate(con, True)
    assert con.execute("PRAGMA user_version").fetchone()[0] == 0
    assert con.execute("SELECT name FROM sqlite_master WHERE name = 'x'").fetchone() is None


# ---- search and supersede ---------------------------------------------------------------


async def test_fts_ranks_the_best_match_first(db) -> None:
    ms = MemoryStore(db)
    await ms.save("Works as a data engineer in Pune", "fact")
    await ms.save("Prefers Celsius and metric units", "preference")
    await ms.save("Likes the Celsius scale for weather in Pune", "preference")
    hits = await ms.search("celsius weather")
    assert hits[0][0].text == "Likes the Celsius scale for weather in Pune"
    assert {m.text for m, _ in hits} >= {"Prefers Celsius and metric units"}
    assert all(score > 0 for _, score in hits)  # -bm25: higher is better


async def test_search_ignores_fts_syntax_in_the_query(db) -> None:
    ms = MemoryStore(db)
    await ms.save("Sister is called Asha", "person")
    assert [m.text for m, _ in await ms.search('sister" OR * NEAR(')] == ["Sister is called Asha"]
    assert await ms.search("the and of") == []  # only stopwords


async def test_like_fallback_without_fts5(tmp_path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(dbmod, "has_fts5", lambda con: False)
    d = Database(tmp_path / "nofts.db")
    try:
        assert d.fts is False
        assert "falls back to LIKE" in caplog.text
        ms = MemoryStore(d)
        await ms.save("Prefers Celsius and metric units", "preference")
        await ms.save("Sister is called Asha", "person")
        hits = await ms.search("what units does he prefer")
        assert [m.text for m, _ in hits] == ["Prefers Celsius and metric units"]
        tables = d.run(lambda c: c.execute("SELECT name FROM sqlite_master").fetchall())
        assert "memories_fts" not in {r[0] for r in tables}
    finally:
        d.close()


def test_overlap_ignores_stopwords_and_plurals() -> None:
    assert content_words("I prefer metric units") == {"prefer", "metric", "unit"}
    assert overlap("Prefers Celsius", "prefers celsius") == 1.0
    assert overlap("Prefers Celsius", "Sister is called Asha") == 0.0


async def test_saving_a_near_duplicate_supersedes_the_old_one(db) -> None:
    ms = MemoryStore(db)
    first = await ms.save("Prefers Celsius and metric units", "preference")
    again = await ms.save("Prefers metric units and Celsius", "preference")
    assert again.superseded == [first.memory.id]
    # Not the same kind: not a duplicate.
    other = await ms.save("Prefers Celsius and metric units", "fact")
    assert other.superseded == []
    live = await ms.search("celsius metric", kinds=("preference",))
    assert [m.id for m, _ in live] == [again.memory.id]
    history = {m.id: m.superseded_by for m in await ms.list()}
    assert history[first.memory.id] == again.memory.id  # visible in the panel


async def test_replaces_supersedes_a_differently_worded_memory(db) -> None:
    ms = MemoryStore(db)
    old = await ms.save("Likes being called sir", "preference")
    new = await ms.save(
        "Wants to be called Shaurya, not sir", "preference", replaces=(old.memory.id, 9999)
    )
    assert new.superseded == [old.memory.id]
    assert [m.id for m in await ms.live(("preference",))] == [new.memory.id]


async def test_replaces_ignores_unrelated_or_other_kind_ids(db) -> None:
    ms = MemoryStore(db)
    celsius = (await ms.save("Prefers Celsius and metric units", "preference")).memory
    sir = (await ms.save("Likes to be called sir", "preference")).memory
    # Another kind: never superseded through replaces.
    veg = await ms.save("Vegetarian", "fact", replaces=(celsius.id,))
    assert veg.superseded == []
    # Same kind, no word in common: not a replacement either.
    f = await ms.save("Prefers Fahrenheit", "preference", replaces=(sir.id, celsius.id))
    assert f.superseded == [celsius.id]  # shares "prefer"; "sir" shares nothing
    assert {m.id for m in await ms.live(("preference",))} == {sir.id, f.memory.id}


async def test_deleting_the_newer_memory_restores_the_one_it_replaced(db) -> None:
    ms = MemoryStore(db)
    old = await ms.save("Prefers Celsius", "preference")
    new = await ms.save("Prefers Celsius always", "preference")
    assert new.superseded == [old.memory.id]
    await ms.delete([new.memory.id])  # Undo
    assert [m.id for m in await ms.live(("preference",))] == [old.memory.id]


async def test_edit_updates_the_index_and_marks_the_source(db) -> None:
    ms = MemoryStore(db)
    m = (await ms.save("Sister is called Asha", "person")).memory
    edited = await ms.update(m.id, text="Sister is called Meera", pinned=True)
    assert edited is not None and edited.source == "user_edited" and edited.pinned
    assert await ms.search("Asha") == []
    assert [x.id for x, _ in await ms.search("Meera")] == [m.id]
    assert await ms.update(9999, pinned=True) is None


async def test_export_has_everything(db) -> None:
    ms = MemoryStore(db)
    await ms.save("Prefers Celsius", "preference")
    await ms.save_episode("s1", "On Monday, they talked about Pune.")
    out = await ms.export()
    assert out["schema_version"] == SCHEMA_VERSION
    assert [(m["kind"], m["source"]) for m in out["memories"]] == [
        ("preference", "user_said"),
        ("episode", "summary"),
    ]


# ---- guards ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "My API key is sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
        "github token ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "my password is hunter2",
        "My PIN is 4821",
        "the wifi passcode is tiger-lily-42",
        "my card is 4111 1111 1111 1111",
        "My bank account number is 12345678901",
        "IBAN DE89370400440532013000",
        "aws key AKIAIOSFODNN7EXAMPLE",
        "recovery code 7f3a9c2e1b4d8f6a0c5e9b2d7a1f",
    ],
)
def test_secrets_are_refused(text: str) -> None:
    assert secret_reason(text) is not None


@pytest.mark.parametrize(
    "text",
    [
        "Prefers Celsius and metric units",
        "Sister is called Asha",
        "Birthday is on 12 March 1998",
        "Phone is a Pixel 8",
        "Lives in Pune, postcode 411001",
        "Has a meeting room booking system called RoomBooker",
    ],
)
def test_ordinary_memories_pass(text: str) -> None:
    assert secret_reason(text) is None
