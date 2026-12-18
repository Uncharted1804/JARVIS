"""In-memory chat sessions (Phase 1: nothing is persisted)."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from jarvis.brain.provider import Message


def trim_history(messages: list[Message], max_messages: int) -> list[Message]:
    """Drop the oldest turns so at most ``max_messages`` remain.

    The result always starts with a ``user`` message and alternates user/assistant,
    so it stays a valid Messages-API conversation.
    """
    msgs = list(messages)
    while len(msgs) > max_messages or (msgs and msgs[0]["role"] != "user"):
        msgs.pop(0)
    # Defensive: collapse any accidental same-role neighbours by keeping the later one.
    cleaned: list[Message] = []
    for m in msgs:
        if cleaned and cleaned[-1]["role"] == m["role"]:
            cleaned[-1] = m
        else:
            cleaned.append(m)
    while cleaned and cleaned[0]["role"] != "user":
        cleaned.pop(0)
    return cleaned


def estimate_tokens(messages: list[Message]) -> int:
    """Rough token count (about 3 characters per token, plus per-message overhead).

    Deliberately pessimistic for English so the real prompt fits the context window.
    """
    total = 0
    for m in messages:
        c = m["content"]
        text = c if isinstance(c, str) else " ".join(str(b.get("text", "")) for b in c)
        total += len(text) // 3 + 4
    return total


TOOL_RESULT_OMITTED = "[earlier tool result omitted to fit the context window]"


def fit_context(messages: list[Message], budget_tokens: int) -> list[Message]:
    """Drop the oldest turns of the conversation until it fits ``budget_tokens``.

    Only the conversation is trimmed: the system prompt and style examples are sent
    separately and are never dropped. The current turn (the last user message and any
    tool exchange after it) is always kept; if it alone is too big, its oldest tool
    results are replaced by a short note. The result still starts with a ``user`` message.
    """
    msgs = list(messages)
    last_user = max((i for i, m in enumerate(msgs) if m["role"] == "user"), default=0)
    turn = msgs[last_user:]
    history = msgs[:last_user]
    while history and estimate_tokens(history + turn) > budget_tokens:
        history.pop(0)
        while history and history[0]["role"] != "user":
            history.pop(0)
    tool_idx = [i for i, m in enumerate(turn) if m["role"] == "tool"]
    for i in tool_idx[:-1]:  # never the newest result
        if estimate_tokens(history + turn) <= budget_tokens:
            break
        turn[i] = {**turn[i], "content": TOOL_RESULT_OMITTED}
    return history + turn


@dataclass
class Session:
    id: str
    created_at: float
    title: str
    messages: list[Message] = field(default_factory=list)
    busy: bool = False
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[Any] | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "title": self.title,
            "message_count": len(self.messages),
            "busy": self.busy,
        }


class SessionStore:
    def __init__(self, max_messages: int) -> None:
        self.max_messages = max_messages
        self._sessions: dict[str, Session] = {}

    def create(self, title: str | None = None) -> Session:
        sid = uuid.uuid4().hex
        s = Session(id=sid, created_at=time.time(), title=title or "New chat")
        self._sessions[sid] = s
        return s

    def get(self, sid: str) -> Session | None:
        return self._sessions.get(sid)

    def list(self) -> list[Session]:
        return sorted(self._sessions.values(), key=lambda s: s.created_at)

    def delete(self, sid: str) -> bool:
        s = self._sessions.pop(sid, None)
        if s is None:
            return False
        if s.task and not s.task.done():
            s.cancel.set()
            s.task.cancel()
        return True

    def add_user(self, s: Session, text: str) -> None:
        if not s.messages and s.title == "New chat":
            s.title = text.strip().splitlines()[0][:48] or "New chat"
        s.messages.append({"role": "user", "content": text})

    def add_assistant(self, s: Session, content: list[dict[str, Any]] | str) -> None:
        s.messages.append({"role": "assistant", "content": content})
        s.messages = trim_history(s.messages, self.max_messages)

    def drop_last_user(self, s: Session) -> None:
        if s.messages and s.messages[-1]["role"] == "user":
            s.messages.pop()
