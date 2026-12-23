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


# ---- form of address (Phase 3a.1) ---------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "why"),
    [
        (_save("Wants to be called Shaurya"), "replaces_id left null"),
        (_save("Wants to be called Shaurya", rid=1), "replaces_id named, no shared word"),
        (_save("Wants to be called Shaurya", kind="fact"), "filed as a fact"),
        (_save("Prefers Shaurya over sir"), "the message says call me"),
    ],
)
async def test_a_new_form_of_address_replaces_the_old_one(db, reply, why) -> None:
    j, llm = _judge(db, _save("Likes to be called sir"))
    sir = (await j.extract("Call me sir.")).saved.memory
    assert sir.id == 1
    llm.reply = reply
    out = await j.extract("Actually, call me Shaurya, not sir.")
    assert out.decision == "saved", why
    assert out.saved.memory.kind == "preference" and out.saved.superseded == [sir.id], why
    live = await j.memory.store.live(("preference",))
    assert [m.text for m in live] == [reply["text"]], why


async def test_address_rule_leaves_other_preferences_and_people_alone(db) -> None:
    j, llm = _judge(db, _save("Likes to be called sir"))
    await j.extract("Call me sir.")
    llm.reply = _save("Prefers Celsius")
    await j.extract("I prefer Celsius.")
    llm.reply = _save("Sister is called Asha", kind="person")
    await j.extract("My sister is called Asha.")
    llm.reply = _save("Prefers Fahrenheit")  # not about the form of address
    out = await j.extract("I prefer Fahrenheit now.")
    assert out.saved.superseded == []
    texts = {m.text for m in await j.memory.store.live(("preference", "person"))}
    assert texts == {
        "Likes to be called sir",
        "Prefers Celsius",
        "Prefers Fahrenheit",
        "Sister is called Asha",
    }


async def test_store_accepts_a_named_address_replacement_without_a_shared_word(db) -> None:
    store = MemoryStore(db)
    old = (await store.save("Likes to be called sir", "preference")).memory
    new = await store.save("Goes by Shaurya", "preference", replaces=(old.id,))
    assert new.superseded == [old.id]
    other = (await store.save("Prefers tea", "preference")).memory
    unrelated = await store.save("Wants to be called boss", "preference", replaces=(other.id,))
    assert unrelated.superseded == []  # a named id with no shared word, not an address form
