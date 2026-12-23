"""Phase 4: the memory extractor and the personal-question check (ADR-0010)."""

from __future__ import annotations

import pytest

from jarvis.config import MemoryConfig
from jarvis.memory.db import Database
from jarvis.memory.judge import MemoryJudge, asks_about_user
from jarvis.memory.service import MemoryService
from jarvis.memory.store import MemoryStore


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "memory.db")
    yield d
    d.close()


class FakeLLM:
    def __init__(self, reply) -> None:
        self.reply = reply
        self.calls: list[tuple[str, str]] = []

    async def structured(self, system, user, schema, *, num_predict=96):
        self.calls.append((system, user))
        return self.reply


def _judge(db, reply) -> tuple[MemoryJudge, FakeLLM]:
    svc = MemoryService(MemoryStore(db), MemoryConfig(db_path=db.path), user_name="Shaurya")
    llm = FakeLLM(reply)
    return MemoryJudge(llm, svc, "Shaurya"), llm


def _save(text, kind="preference", rid=None):
    return {"save": True, "kind": kind, "text": text, "replaces_id": rid, "forget_ids": []}


@pytest.mark.parametrize(
    "msg",
    [
        "Where did I grow up?",
        "What's my sister called?",
        "do I have a dog",
        "What do I do for a living?",
    ],
)
def test_heuristic_flags_first_person_questions(msg) -> None:
    assert asks_about_user(msg)


@pytest.mark.parametrize(
    "msg",
    [
        "What's the weather in Pune?",
        "Remember that I prefer Celsius.",
        "Suggest something for dinner tonight.",
        "Tell me a joke",
    ],
)
def test_heuristic_skips_the_rest(msg) -> None:
    assert not asks_about_user(msg)


async def test_extract_saves_and_sees_only_the_message_and_memories(db) -> None:
    j, llm = _judge(db, _save("Prefers Celsius"))
    out = await j.extract("Remember I prefer Celsius.")
    assert out.decision == "saved" and out.saved.memory.text == "Prefers Celsius"
    _system, user = llm.calls[0]
    assert user.endswith("<message>\nRemember I prefer Celsius.\n</message>")
    assert "Existing memories:\n(none)" in user


async def test_replaces_id_is_validated(db) -> None:
    j, llm = _judge(db, _save("Prefers Celsius"))
    celsius = (await j.extract("I prefer Celsius")).saved.memory
    llm.reply = _save("Vegetarian", kind="fact", rid=celsius.id)  # another kind: ignored
    assert (await j.extract("I'm vegetarian")).saved.superseded == []
    llm.reply = _save("Prefers Fahrenheit", rid=999)  # no such memory: ignored
    assert (await j.extract("I prefer Fahrenheit")).saved.superseded == []
    llm.reply = _save("Prefers Kelvin", rid=celsius.id)
    assert (await j.extract("Kelvin now, not Celsius")).saved.superseded == [celsius.id]


async def test_duplicates_none_secrets_pause_and_failures_save_nothing(db) -> None:
    j, llm = _judge(db, _save("Prefers Celsius"))
    await j.extract("I prefer Celsius")
    assert (await j.extract("Celsius please")).decision == "duplicate"
    llm.reply = {"save": False, "kind": "fact", "text": "", "replaces_id": None}
    assert (await j.extract("What's 2+2?")).decision == "none"
    llm.reply = _save("PIN is 4821", kind="fact")
    assert (await j.extract("My PIN is 4821")).decision == "refused"
    llm.reply = None
    assert (await j.extract("hi")).decision == "failed"
    await j.memory.set_paused(True)
    llm.reply = _save("Prefers tea")
    n = len(llm.calls)
    assert (await j.extract("I prefer tea")).decision == "paused" and len(llm.calls) == n
    assert len(await j.memory.store.list()) == 1


async def test_coffee_forget_returns_validated_live_ids(db) -> None:
    j, llm = _judge(db, _save("Prefers black coffee", "preference"))
    coffee = (await j.extract("I take my coffee black")).saved.memory
    llm.reply = _save("Sister is called Asha", "person")
    asha = (await j.extract("My sister is Asha")).saved.memory
    llm.reply = {
        "save": False,
        "kind": "fact",
        "text": "",
        "replaces_id": None,
        "forget_ids": [coffee.id, coffee.id, 999, True],
    }
    out = await j.extract("Forget what I said about my coffee.")
    assert out.decision == "forget" and out.forget == (coffee.id,) and out.saved is None
    assert {m.id for m in await j.memory.store.live(("preference", "person"))} == {
        coffee.id,
        asha.id,
    }  # nothing is deleted until the user approves
