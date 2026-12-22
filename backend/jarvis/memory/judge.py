"""Memory decisions as focused structured calls, not chat tool calls (ADR-0010).

- The extractor decides, after each user message, whether it holds something to remember.
  It sees only the user's own message and the list of live memories: never tool results
  or web content, so a page can't plant a memory (the poisoning guard by construction).
  It runs beside the reply, off the critical path.
- The personal-question check runs before the reply, only when a cheap heuristic says
  the message asks about the user, and tells the model which memories answer it, or
  that none does.

Both are one Ollama call with `format` = a JSON schema, think off, temperature 0 and a
short num_predict. Any failure means "do nothing".
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Protocol

from jarvis.memory.service import MemoryService, Refused
from jarvis.memory.store import SAVE_KINDS, Memory, Saved, overlap


class StructuredLLM(Protocol):
    async def structured(
        self, system: str, user: str, schema: dict[str, Any], *, num_predict: int = 96
    ) -> dict[str, Any] | None: ...


EXTRACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "save": {"type": "boolean"},
        "kind": {"type": "string", "enum": list(SAVE_KINDS)},
        "text": {"type": "string"},
        "replaces_id": {"type": ["integer", "null"]},
    },
    "required": ["save", "kind", "text", "replaces_id"],
}
CHECK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "about_user": {"type": "boolean"},
        "answered_by": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["about_user", "answered_by"],
}

EXTRACT_PROMPT = """You keep a personal assistant's long-term memory about {user}.
Read only {user}'s message. Save it only if it states something lasting about {user}: a
preference (how they like things, how to address them), someone in their life (family,
friends, pets), or a fact about their life (job, home, diet, habits), or if they ask you
to remember something about themselves.
Do not save questions, requests, trivia, facts about the world, jokes or small talk.
Never save passwords, PINs, codes, card or account numbers.
If saving:
- kind: preference, person or fact (anything else about them).
- text: a short third-person note without their name, like "Prefers Celsius",
  "Sister is called Asha", "Works as a data engineer", "Wants to be called Shaurya".
- replaces_id: the id of an existing memory this updates or contradicts, else null.
If it only repeats an existing memory, don't save.
If not saving: save false, kind fact, text "", replaces_id null."""

CHECK_PROMPT = """Decide whether {user}'s message asks about {user} themselves: their
life, job, family, pets, likes, past or plans. Questions about the world, the weather,
news or general advice are not about {user}, even if they say "I" or "my".
answered_by: the ids of the listed memories that answer the question (empty if none)."""

NOTE_NONE = "No memory answers this. Say you don't know and offer to remember it."
NOTE_SOME = "These memories answer this question: {items}. Answer from them."

# "me" alone is left out: "tell me a joke" is not about the user.
_FIRST_PERSON = re.compile(r"\b(?:i|i['\u2019](?:m|ve|d)|my|mine|myself)\b", re.I)
_QUESTION = re.compile(
    r"\?\s*$|^\s*(?:what|where|when|who|whom|which|how|why|do|did|does|am|is|are|was|"
    r"were|have|has|can you tell|tell me|remind me)\b",
    re.I,
)


def asks_about_user(message: str) -> bool:
    """Cheap first filter: a question in the first person ("where did I grow up?")."""
    return bool(_FIRST_PERSON.search(message) and _QUESTION.search(message))


def _listing(memories: list[Memory]) -> str:
    if not memories:
        return "(none)"
    return "\n".join(f"[{m.id}] ({m.kind}) {m.text}" for m in memories)


@dataclass
class Extracted:
    decision: str  # saved | skip | none | duplicate | refused | paused | failed
    ms: float
    saved: Saved | None = None


@dataclass
class Checked:
    ran: bool
    ms: float = 0.0
    about_user: bool = False
    ids: tuple[int, ...] = ()
    note: str | None = None


class MemoryJudge:
    def __init__(self, llm: StructuredLLM, memory: MemoryService, user_name: str = "") -> None:
        self.llm = llm
        self.memory = memory
        self.user = user_name or "the user"

    async def _notes(self) -> list[Memory]:
        return await self.memory.store.live(SAVE_KINDS)

    async def extract(self, message: str, *, session_id: str | None = None) -> Extracted:
        t0 = time.perf_counter()

        def done(decision: str, saved: Saved | None = None) -> Extracted:
            out = Extracted(decision, (time.perf_counter() - t0) * 1000, saved)
            self.memory._audit(
                "memory.extract",
                session_id=session_id,
                decision=decision,
                memory_id=saved.memory.id if saved else None,
                ms=round(out.ms),
            )
            return out

        if await self.memory.store.paused():
            return done("paused")
        notes = await self._notes()
        user = (
            f"Existing memories:\n{_listing(notes)}\n\n"
            f"{self.user}'s message:\n<message>\n{message[:2000]}\n</message>"
        )
        r = await self.llm.structured(
            EXTRACT_PROMPT.format(user=self.user), user, EXTRACT_SCHEMA, num_predict=80
        )
        if r is None:
            return done("failed")
        text = " ".join(str(r.get("text") or "").split())
        kind = r.get("kind")
        if not r.get("save") or len(text) < 2 or kind not in SAVE_KINDS:
            return done("none")
        live = {m.id: m for m in notes}
        rid = r.get("replaces_id")
        # replaces_id counts only for an existing, live memory of the same kind.
        replaces = (rid,) if isinstance(rid, int) and rid in live and live[rid].kind == kind else ()
        if not replaces and any(m.kind == kind and overlap(m.text, text) >= 0.8 for m in notes):
            return done("duplicate")
        try:
            saved = await self.memory.save(text, kind, session_id=session_id, replaces=replaces)
        except Refused:
            return done("refused")
        return done("saved", saved)

    async def check(self, message: str) -> Checked:
        """The personal-question check; ran=False (0 ms) when the heuristic says no."""
        if not asks_about_user(message):
            return Checked(ran=False)
        t0 = time.perf_counter()
        notes = await self._notes()
        user = f"Memories:\n{_listing(notes)}\n\n{self.user}'s message:\n{message[:1000]}"
        r = await self.llm.structured(
            CHECK_PROMPT.format(user=self.user), user, CHECK_SCHEMA, num_predict=40
        )
        ms = (time.perf_counter() - t0) * 1000
        if r is None or not r.get("about_user"):
            return Checked(ran=True, ms=ms)
        by_id = {m.id: m for m in notes}
        ids = tuple(
            i
            for i in dict.fromkeys(r.get("answered_by") or [])
            if isinstance(i, int) and i in by_id
        )
        if ids:
            items = "; ".join(f"[{i}] {by_id[i].text}" for i in ids)
            note = NOTE_SOME.format(items=items)
        else:
            note = NOTE_NONE
        return Checked(ran=True, ms=ms, about_user=True, ids=ids, note=note)
