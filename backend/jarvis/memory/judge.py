"""Memory decisions as focused structured calls, not chat tool calls (ADR-0010).

- The extractor decides, after each user message, whether it holds something to remember
  or asks to forget something. It sees only the user's own message and the list of live
  memories: never tool results or web content, so a page can't plant or remove a memory
  (the poisoning guard by construction). It runs beside the reply, off the critical path.
  It is one Ollama call with `format` = a JSON schema, think off, temperature 0 and a
  short num_predict. Any failure means "do nothing". A forget still goes through the L2
  approval card (app.py).
- Personal questions ("where did I grow up?", found by a cheap heuristic) get a fixed
  note for the turn, and the answer is checked by the grounding guard against <memory>
  and the conversation (brain/agent.py).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Protocol

from jarvis.memory.secrets import secret_reason
from jarvis.memory.service import MemoryService, Refused
from jarvis.memory.store import SAVE_KINDS, Memory, Saved, is_address_note, overlap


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
        "forget_ids": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["save", "kind", "text", "replaces_id", "forget_ids"],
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
If not saving: save false, kind fact, text "", replaces_id null.
forget_ids: only if {user} asks you to forget something, the ids of the existing memories
they mean (then save false); otherwise []."""

# Added to the turn when the message asks about the user (ADR-0010).
PERSONAL_NOTE = (
    "Answer questions about {user} only from <memory> or this conversation; if it's not "
    "there, say you don't know."
)
PAUSED_NOTE = "Memory is paused. Don't say you'll remember anything."
# "Remember...", "keep in mind...", "note that...", "don't forget...": an explicit request.
REMEMBER_RE = re.compile(
    r"\b(?:remember|keep (?:it |that |this )?in mind|make a note|note (?:that|down)"
    r"|don['\u2019]t forget)\b",
    re.IGNORECASE,
)
FORGET_MAX = 10
# The user changing how they want to be addressed ("call me Shaurya, not sir").
ADDRESS_ASK = re.compile(
    r"\b(?:call me|address me as|don['\u2019]t call me|stop calling me|i go by|refer to me as)\b",
    re.IGNORECASE,
)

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
    decision: str  # saved | forget | none | duplicate | refused | paused | failed
    ms: float
    saved: Saved | None = None
    forget: tuple[int, ...] = ()  # live ids to forget, after the user approves them


def is_secret_request(message: str) -> bool:
    """A "remember ..." request holding a password, PIN or account number."""
    return bool(REMEMBER_RE.search(message) and secret_reason(message))


def not_saved_reason(message: str, ex: Extracted) -> str | None:
    """For a "remember ..." request the extractor didn't save: why, for the Face's
    "Not saved: ..." chip. None when nothing needs saying (saved, forget, paused, or no
    request)."""
    if ex.saved is not None or ex.decision in ("forget", "paused"):
        return None
    forget = re.match(r"\s*(?:please\s+)?forget\b", message, re.IGNORECASE)
    if not REMEMBER_RE.search(message) or forget:
        return None
    if ex.decision == "refused" or secret_reason(message):
        return "it looks like a password, PIN or account number"
    if ex.decision == "duplicate":
        return "you've already told me that"
    if ex.decision == "failed":
        return "the memory check didn't work"
    return "I didn't find anything about you to keep"


class MemoryJudge:
    def __init__(self, llm: StructuredLLM, memory: MemoryService, user_name: str = "") -> None:
        self.llm = llm
        self.memory = memory
        self.user = user_name or "the user"

    async def _notes(self) -> list[Memory]:
        return await self.memory.store.live(SAVE_KINDS)

    async def extract(self, message: str, *, session_id: str | None = None) -> Extracted:
        t0 = time.perf_counter()

        def done(
            decision: str, saved: Saved | None = None, forget: tuple[int, ...] = ()
        ) -> Extracted:
            out = Extracted(decision, (time.perf_counter() - t0) * 1000, saved, forget)
            self.memory._audit(
                "memory.extract",
                session_id=session_id,
                decision=decision,
                memory_id=saved.memory.id if saved else None,
                forget_count=len(forget) or None,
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
        live = {m.id: m for m in notes}
        # forget_ids count only for existing, live memories.
        forget = tuple(
            i
            for i in dict.fromkeys(r.get("forget_ids") or [])
            if isinstance(i, int) and not isinstance(i, bool) and i in live
        )[:FORGET_MAX]
        if forget:
            return done("forget", forget=forget)
        text = " ".join(str(r.get("text") or "").split())
        kind = r.get("kind")
        if not r.get("save") or len(text) < 2 or kind not in SAVE_KINDS:
            return done("none")
        # A form of address is a preference, and a new one replaces the old ones: the
        # extractor sometimes leaves replaces_id null or files it as a fact.
        address = is_address_note(text) or (
            bool(ADDRESS_ASK.search(message)) and kind == "preference"
        )
        if address and is_address_note(text):
            kind = "preference"
        rid = r.get("replaces_id")
        # replaces_id counts only for an existing, live memory of the same kind.
        replaces: tuple[int, ...] = (
            (rid,) if isinstance(rid, int) and rid in live and live[rid].kind == kind else ()
        )
        if address:
            replaces += tuple(
                m.id
                for m in notes
                if m.kind == "preference" and is_address_note(m.text) and m.id not in replaces
            )
        if not replaces and any(m.kind == kind and overlap(m.text, text) >= 0.8 for m in notes):
            return done("duplicate")
        try:
            saved = await self.memory.save(text, kind, session_id=session_id, replaces=replaces)
        except Refused:
            return done("refused")
        return done("saved", saved)
