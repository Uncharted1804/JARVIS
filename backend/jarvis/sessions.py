"""Chat sessions: kept in memory for the live conversation, written through to SQLite
(Phase 4, ADR-0010) so they survive a restart. Writes are queued on the database
thread; nothing here blocks the event loop."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from jarvis.brain.provider import Message

if TYPE_CHECKING:
    from jarvis.memory.sessions import SessionRepo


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
    updated_at: float = 0.0  # last finished turn (epoch seconds)
    user_turns: int = 0  # finished user turns, over the whole session
    summarized_turns: int = 0  # user turns covered by its newest episode summary
    # File contents (an MCP tool's results) have been in this session: its web calls need
    # approval until a new session (ADR-0011). Stored, so it survives a restart.
    private_data: bool = False
    # Phase 5a.1, in memory only: the kinds of action that worked in this session (for
    # truthful "earlier I created …"), and whether the last turn used or was offered
    # file tools (a "go ahead" then gets them again).
    actions_done: set[str] = field(default_factory=set)
    last_turn_files: bool = False
    busy: bool = False
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[Any] | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "title": self.title,
            "updated_at": self.updated_at,
            "message_count": len(self.messages),
            "busy": self.busy,
        }


class SessionStore:
    def __init__(self, max_messages: int, repo: SessionRepo | None = None) -> None:
        self.max_messages = max_messages
        self.repo = repo
        self._sessions: dict[str, Session] = {}

    def load(self) -> int:
        """Read stored sessions (call off the event loop, once at startup)."""
        if self.repo is None:
            return 0
        for st in self.repo.load(self.max_messages):
            self._sessions[st.id] = Session(
                id=st.id,
                created_at=st.created_at,
                title=st.title,
                messages=trim_history(st.messages, self.max_messages),
                updated_at=st.updated_at,
                user_turns=st.user_turns,
                summarized_turns=st.summarized_turns,
                private_data=st.private_data,
            )
        return len(self._sessions)

    def create(self, title: str | None = None) -> Session:
        sid = uuid.uuid4().hex
        now = time.time()
        s = Session(id=sid, created_at=now, title=title or "New chat", updated_at=now)
        self._sessions[sid] = s
        if self.repo is not None:
            self.repo.create(sid, s.title, now)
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
        if self.repo is not None:
            self.repo.delete(sid)
        return True

    def rename(self, sid: str, title: str) -> Session | None:
        s = self._sessions.get(sid)
        if s is None:
            return None
        s.title = title
        if self.repo is not None:
            self.repo.rename(sid, title)
        return s

    def mark_private(self, s: Session) -> None:
        if not s.private_data:
            s.private_data = True
            if self.repo is not None:
                self.repo.set_private(s.id)

    def forget_loaded(self, sid: str) -> None:
        """Drop a session the database already deleted (retention prune)."""
        s = self._sessions.get(sid)
        if s is not None and not s.busy:
            self._sessions.pop(sid, None)

    def add_user(self, s: Session, text: str) -> None:
        if not s.messages and s.title == "New chat":
            s.title = text.strip().splitlines()[0][:48] or "New chat"
        s.messages.append({"role": "user", "content": text})

    def add_assistant(self, s: Session, content: list[dict[str, Any]] | str) -> None:
        # A turn is stored once it has its reply: the user message and the answer together
        # (a refused or cancelled-empty turn is dropped and never written).
        turn: list[Message] = []
        if s.messages and s.messages[-1]["role"] == "user":
            turn.append(s.messages[-1])
            s.user_turns += 1
        reply: Message = {"role": "assistant", "content": content}
        turn.append(reply)
        s.messages.append(reply)
        s.messages = trim_history(s.messages, self.max_messages)
        s.updated_at = time.time()
        if self.repo is not None:
            self.repo.append(s.id, s.title, turn)

    def drop_last_user(self, s: Session) -> None:
        if s.messages and s.messages[-1]["role"] == "user":
            s.messages.pop()
