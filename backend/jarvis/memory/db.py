"""SQLite for sessions and memories (Phase 4, ADR-0010).

One connection, owned by one worker thread: every query runs there, so the event loop
never blocks on the database and writes are serialised. ``call`` awaits a result;
``submit`` queues a write and returns at once (FIFO, so a later read sees it).

Schema versions live in ``PRAGMA user_version``; ``MIGRATIONS[i]`` takes the database
from version i to i+1.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

log = logging.getLogger(__name__)
T = TypeVar("T")

_V1 = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    -- user turns covered by the newest episode summary of this session
    summarized_turns INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX messages_session ON messages(session_id, id);
CREATE TABLE memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('fact', 'preference', 'person', 'episode')),
    text TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('user_said', 'user_edited', 'summary')),
    -- an episode keeps its session id after the session is deleted (no foreign key)
    session_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0,
    superseded_by INTEGER REFERENCES memories(id) ON DELETE SET NULL
);
CREATE INDEX memories_kind ON memories(kind, superseded_by);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

_V1_FTS = """
CREATE VIRTUAL TABLE memories_fts USING fts5(
    text, content='memories', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER memories_au AFTER UPDATE OF text ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO memories_fts(rowid, text) VALUES (new.id, new.text);
END;
"""


def _v1(fts: bool) -> str:
    return _V1 + (_V1_FTS if fts else "")


def _v2(fts: bool) -> str:
    # A session that has had file contents in it (ADR-0011, private data): its web calls
    # need approval for the rest of the session, across restarts.
    return "ALTER TABLE sessions ADD COLUMN private_data INTEGER NOT NULL DEFAULT 0;"


# MIGRATIONS[i](fts) is the SQL that takes the schema from version i to i+1.
MIGRATIONS: list[Callable[[bool], str]] = [_v1, _v2]
SCHEMA_VERSION = len(MIGRATIONS)


def has_fts5(con: sqlite3.Connection) -> bool:
    try:
        con.execute("CREATE VIRTUAL TABLE temp._fts5_probe USING fts5(x)")
        con.execute("DROP TABLE temp._fts5_probe")
        return True
    except sqlite3.OperationalError:
        return False


def migrate(con: sqlite3.Connection, fts: bool) -> int:
    """Bring the schema up to SCHEMA_VERSION; returns the version it started from."""
    start = con.execute("PRAGMA user_version").fetchone()[0]
    if start > SCHEMA_VERSION:
        raise RuntimeError(
            f"memory.db has schema {start}, newer than this JARVIS ({SCHEMA_VERSION})"
        )
    for v in range(start, SCHEMA_VERSION):
        # Each step in one transaction, with its version bump (all or nothing).
        try:
            con.executescript(f"BEGIN; {MIGRATIONS[v](fts)} PRAGMA user_version = {v + 1}; COMMIT;")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
    return start


@contextmanager
def tx(con: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN ... COMMIT (ROLLBACK on error); the connection is in autocommit otherwise."""
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-db")
        self._closed = False
        self.con: sqlite3.Connection = self._ex.submit(self._open).result()
        self.fts = self._ex.submit(lambda: self._fts).result()

    def _open(self) -> sqlite3.Connection:
        self._thread = threading.get_ident()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA busy_timeout=5000")
        self._fts = has_fts5(con)
        if not self._fts:
            log.warning("sqlite3 has no FTS5: memory search falls back to LIKE (slower)")
        migrate(con, self._fts)
        return con

    def run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run on the database thread and wait (for sync callers off the event loop)."""
        if threading.get_ident() == getattr(self, "_thread", None):
            return fn(self.con)
        return self._ex.submit(fn, self.con).result()

    async def call(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return await asyncio.wrap_future(self._ex.submit(fn, self.con))

    def submit(self, fn: Callable[[sqlite3.Connection], Any]) -> Future[Any]:
        """Queue a write; errors are logged, never raised into the caller."""
        fut = self._ex.submit(fn, self.con)
        fut.add_done_callback(_log_failure)
        return fut

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._ex.submit(self.con.close)
        self._ex.shutdown(wait=True)


def _log_failure(fut: Future[Any]) -> None:
    exc = fut.exception()
    if exc is not None:
        log.error("memory db write failed: %s", type(exc).__name__, exc_info=exc)
