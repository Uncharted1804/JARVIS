"""Session and message rows: what SessionStore writes through to disk (Phase 4).

Writes are queued on the database thread (they never block the event loop); reads
happen at startup and for transcripts and summaries.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from jarvis.memory.db import Database, tx


@dataclass(frozen=True)
class StoredSession:
    id: str
    title: str
    created_at: float
    updated_at: float
    summarized_turns: int
    user_turns: int
    messages: list[dict[str, Any]]
    private_data: bool = False


def _content(raw: str) -> Any:
    return json.loads(raw)


class SessionRepo:
    def __init__(self, db: Database) -> None:
        self.db = db

    def create(self, sid: str, title: str, created_at: float) -> None:
        self.db.submit(
            lambda c: c.execute(
                "INSERT OR IGNORE INTO sessions (id, title, created_at, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (sid, title, created_at, created_at),
            )
        )

    def append(self, sid: str, title: str, messages: list[dict[str, Any]]) -> None:
        """Store finished messages (a user turn and its reply) and touch the session."""
        now = time.time()
        rows = [(sid, m["role"], json.dumps(m["content"]), now) for m in messages]

        def go(con: sqlite3.Connection) -> None:
            with tx(con):
                con.executemany(
                    "INSERT INTO messages (session_id, role, content_json, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    rows,
                )
                con.execute(
                    "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?", (title, now, sid)
                )

        self.db.submit(go)

    def rename(self, sid: str, title: str) -> None:
        self.db.submit(
            lambda c: c.execute("UPDATE sessions SET title = ? WHERE id = ?", (title, sid))
        )

    def delete(self, sid: str) -> None:
        # Messages go with it (ON DELETE CASCADE); its episode memory stays.
        self.db.submit(lambda c: c.execute("DELETE FROM sessions WHERE id = ?", (sid,)))

    def set_summarized(self, sid: str, turns: int) -> None:
        self.db.submit(
            lambda c: c.execute(
                "UPDATE sessions SET summarized_turns = ? WHERE id = ?", (turns, sid)
            )
        )

    def set_private(self, sid: str) -> None:
        self.db.submit(
            lambda c: c.execute("UPDATE sessions SET private_data = 1 WHERE id = ?", (sid,))
        )

    def _messages(self, con: sqlite3.Connection, sid: str, limit: int | None) -> list[dict]:
        sql = "SELECT role, content_json FROM messages WHERE session_id = ? ORDER BY id DESC"
        args: tuple[Any, ...] = (sid,)
        if limit is not None:
            sql += " LIMIT ?"
            args = (sid, limit)
        rows = con.execute(sql, args).fetchall()
        return [{"role": r["role"], "content": _content(r["content_json"])} for r in reversed(rows)]

    def load(self, max_messages: int) -> list[StoredSession]:
        """All sessions, oldest first, each with its newest ``max_messages`` messages.
        Called once at startup, off the event loop."""

        def go(con: sqlite3.Connection) -> list[StoredSession]:
            rows = con.execute(
                "SELECT s.id, s.title, s.created_at, s.updated_at, s.summarized_turns,"
                " s.private_data,"
                " (SELECT count(*) FROM messages m WHERE m.session_id = s.id"
                "  AND m.role = 'user') AS user_turns"
                " FROM sessions s WHERE s.archived = 0 ORDER BY s.created_at"
            ).fetchall()
            return [
                StoredSession(
                    r["id"],
                    r["title"],
                    r["created_at"],
                    r["updated_at"],
                    r["summarized_turns"],
                    r["user_turns"],
                    self._messages(con, r["id"], max_messages),
                    bool(r["private_data"]),
                )
                for r in rows
            ]

        return self.db.run(go)

    async def messages(self, sid: str) -> list[dict[str, Any]]:
        """Every stored message of a session (transcripts, summaries)."""
        return await self.db.call(lambda c: self._messages(c, sid, None))

    async def prune(self, older_than: float) -> list[str]:
        """Delete sessions not touched since ``older_than`` (epoch seconds)."""

        def go(con: sqlite3.Connection) -> list[str]:
            ids = [
                r["id"]
                for r in con.execute(
                    "SELECT id FROM sessions WHERE updated_at < ?", (older_than,)
                ).fetchall()
            ]
            with tx(con):
                con.executemany("DELETE FROM sessions WHERE id = ?", [(i,) for i in ids])
            return ids

        return await self.db.call(go)
