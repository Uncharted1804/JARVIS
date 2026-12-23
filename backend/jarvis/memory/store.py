"""Long-term memories: save (with supersede), search, edit, pin, delete, export, pause.

Every method is async and runs its query on the database thread (db.py).
"""

# SQL strings here only interpolate fixed column lists and "?" placeholders; every value
# is a bound parameter.
# ruff: noqa: S608

from __future__ import annotations

import datetime as dt
import re
import sqlite3
import time
from dataclasses import asdict, dataclass
from typing import Any, Literal

from jarvis.memory.db import SCHEMA_VERSION, Database, tx

Kind = Literal["fact", "preference", "person", "episode"]
KINDS: tuple[str, ...] = ("fact", "preference", "person", "episode")
SAVE_KINDS: tuple[str, ...] = ("fact", "preference", "person")  # episodes are generated
MAX_TEXT = 500

# Words that carry no meaning for matching ("I prefer metric" ~ "prefers metric units").
STOPWORDS = frozenset(
    """a an the and or but if of to in on at by for with from as is are was were be been
    am i i'm im me my mine you your yours he she it its we our they them their this that
    these those there here what which who whom when where why how do does did done have
    has had not no yes so very just also too please remember note that's it's than then
    about into over under up down out off again all any some each every both few more most
    other such only own same can will would should could may might must shall let lets
    jarvis user users call called""".split()
)


def _stem(w: str) -> str:
    for suffix in ("ies", "es", "s", "ing", "ed"):
        if len(w) > len(suffix) + 2 and w.endswith(suffix):
            return w[: -len(suffix)] + ("y" if suffix == "ies" else "")
    return w


def content_words(text: str) -> set[str]:
    """Lowercased, crudely stemmed words without stopwords, for overlap and queries."""
    words = re.findall(r"[a-z0-9][a-z0-9'\u2019-]*", text.lower())
    return {_stem(w.replace("\u2019", "'").strip("'-")) for w in words} - STOPWORDS - {""}


def overlap(a: str, b: str) -> float:
    x, y = content_words(a), content_words(b)
    return len(x & y) / len(x | y) if x and y else 0.0


# A note about how the user wants to be addressed ("Wants to be called Shaurya", "Likes
# to be called sir", "Goes by Sam"). Two such notes share no content word ("call" is a
# stopword), yet the newer one replaces the older (ADR-0010 addendum).
ADDRESS_NOTE = re.compile(
    r"^\s*(?:(?:likes|wants|prefers|asks|asked|would like|wishes|doesn['\u2019]t want|"
    r"does not want|no longer wants)\s+(?:to\s+)?(?:be\s+)?(?:called|addressed(?:\s+as)?|"
    r"known\s+as|referred\s+to\s+as)|goes\s+by|prefers\s+the\s+name|"
    r"(?:call|address)\s+(?:them|him|her)\b)",
    re.IGNORECASE,
)


def is_address_note(text: str) -> bool:
    return bool(ADDRESS_NOTE.search(text))


def _fts_query(text: str) -> str | None:
    words = sorted(content_words(text))
    if not words:
        return None
    # Each word quoted (no FTS syntax from the user); prefix match covers plural forms.
    return " OR ".join(f'"{w}"*' for w in words if w.isascii() and '"' not in w) or None


@dataclass(frozen=True)
class Memory:
    id: int
    kind: str
    text: str
    source: str
    session_id: str | None
    created_at: float
    updated_at: float
    pinned: bool
    superseded_by: int | None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> Memory:
        return cls(
            id=r["id"],
            kind=r["kind"],
            text=r["text"],
            source=r["source"],
            session_id=r["session_id"],
            created_at=r["created_at"],
            updated_at=r["updated_at"],
            pinned=bool(r["pinned"]),
            superseded_by=r["superseded_by"],
        )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def day(self) -> str:
        return dt.datetime.fromtimestamp(self.created_at).astimezone().strftime("%d %b %Y")


@dataclass(frozen=True)
class Saved:
    memory: Memory
    superseded: list[int]


_COLS = "id, kind, text, source, session_id, created_at, updated_at, pinned, superseded_by"


class MemoryStore:
    def __init__(self, db: Database, *, supersede_overlap: float = 0.5) -> None:
        self.db = db
        self.supersede_overlap = supersede_overlap

    # ---- queries (run on the db thread) -----------------------------------------------

    def _get(self, con: sqlite3.Connection, mid: int) -> Memory | None:
        r = con.execute(f"SELECT {_COLS} FROM memories WHERE id = ?", (mid,)).fetchone()
        return Memory.from_row(r) if r else None

    def _search(
        self,
        con: sqlite3.Connection,
        query: str,
        limit: int,
        kinds: tuple[str, ...] = KINDS,
        include_superseded: bool = False,
    ) -> list[tuple[Memory, float]]:
        """Best matches first: BM25 (higher score = better), then the newer one."""
        live = "" if include_superseded else "AND m.superseded_by IS NULL"
        marks = ",".join("?" * len(kinds))
        if self.db.fts:
            q = _fts_query(query)
            if q is None:
                return []
            rows = con.execute(
                f"""SELECT {", ".join("m." + c.strip() for c in _COLS.split(","))},
                           -bm25(memories_fts) AS score
                    FROM memories_fts JOIN memories m ON m.id = memories_fts.rowid
                    WHERE memories_fts MATCH ? AND m.kind IN ({marks}) {live}
                    ORDER BY bm25(memories_fts), m.updated_at DESC LIMIT ?""",
                (q, *kinds, limit),
            ).fetchall()
            return [(Memory.from_row(r), r["score"]) for r in rows]
        # LIKE fallback: score = how many of the query's words a memory contains.
        words = sorted(content_words(query))
        if not words:
            return []
        hits = " + ".join("(instr(lower(m.text), ?) > 0)" for _ in words)
        rows = con.execute(
            f"""SELECT {", ".join("m." + c.strip() for c in _COLS.split(","))},
                       ({hits}) AS score
                FROM memories m WHERE m.kind IN ({marks}) {live} AND ({hits}) > 0
                ORDER BY score DESC, m.updated_at DESC LIMIT ?""",
            (*words, *kinds, *words, limit),
        ).fetchall()
        return [(Memory.from_row(r), float(r["score"])) for r in rows]

    def _insert(
        self,
        con: sqlite3.Connection,
        text: str,
        kind: str,
        source: str,
        session_id: str | None,
        replaces: tuple[int, ...] = (),
    ) -> Saved:
        now = time.time()
        with tx(con):
            # Supersede: the same thing said again or updated. Near matches of the same kind
            # (content-word overlap), plus what the caller names in `replaces`, but only a
            # live memory of the same kind that shares a content word with the new one: the
            # model sometimes names an unrelated id (measured in the eval, ADR-0010).
            old = {
                m.id
                for m, _ in self._search(con, text, 20, (kind,))
                if overlap(m.text, text) >= self.supersede_overlap
            }
            for rid in replaces:
                m = self._get(con, rid)
                if (
                    m is not None
                    and m.kind == kind
                    and m.superseded_by is None
                    and (
                        overlap(m.text, text) > 0
                        or (is_address_note(m.text) and is_address_note(text))
                    )
                ):
                    old.add(m.id)
            cur = con.execute(
                "INSERT INTO memories (kind, text, source, session_id, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (kind, text, source, session_id, now, now),
            )
            new_id = int(cur.lastrowid or 0)
            for oid in old:
                con.execute("UPDATE memories SET superseded_by = ? WHERE id = ?", (new_id, oid))
        m = self._get(con, new_id)
        assert m is not None
        return Saved(m, sorted(old))

    # ---- public API -------------------------------------------------------------------

    async def save(
        self,
        text: str,
        kind: str,
        *,
        source: str = "user_said",
        session_id: str | None = None,
        replaces: tuple[int, ...] = (),
    ) -> Saved:
        text = " ".join(text.split())[:MAX_TEXT]
        if kind not in KINDS or not text:
            raise ValueError("bad memory")
        return await self.db.call(
            lambda c: self._insert(c, text, kind, source, session_id, replaces)
        )

    async def save_episode(self, session_id: str, text: str) -> Saved:
        """A conversation summary; it supersedes the session's earlier summary."""

        def go(con: sqlite3.Connection) -> Saved:
            prev = [
                r["id"]
                for r in con.execute(
                    "SELECT id FROM memories WHERE kind = 'episode' AND session_id = ?"
                    " AND superseded_by IS NULL",
                    (session_id,),
                )
            ]
            return self._insert(con, text, "episode", "summary", session_id, tuple(prev))

        return await self.db.call(go)

    async def search(
        self, query: str, limit: int = 5, kinds: tuple[str, ...] = KINDS
    ) -> list[tuple[Memory, float]]:
        return await self.db.call(lambda c: self._search(c, query, limit, kinds))

    async def get(self, mid: int) -> Memory | None:
        return await self.db.call(lambda c: self._get(c, mid))

    async def list(self, q: str = "", kind: str | None = None) -> list[Memory]:
        """For the Memory panel: superseded ones included (shown as history)."""
        kinds = (kind,) if kind else KINDS

        def go(con: sqlite3.Connection) -> list[Memory]:
            if q.strip():
                return [m for m, _ in self._search(con, q, 200, kinds, include_superseded=True)]
            marks = ",".join("?" * len(kinds))
            rows = con.execute(
                f"SELECT {_COLS} FROM memories WHERE kind IN ({marks})"
                " ORDER BY pinned DESC, updated_at DESC",
                kinds,
            ).fetchall()
            return [Memory.from_row(r) for r in rows]

        return await self.db.call(go)

    async def live(self, kinds: tuple[str, ...], *, pinned: bool | None = None) -> list[Memory]:
        """Memories in use (not superseded), newest first."""
        marks = ",".join("?" * len(kinds))
        extra = "" if pinned is None else f" AND pinned = {int(pinned)}"
        sql = (
            f"SELECT {_COLS} FROM memories WHERE kind IN ({marks}) AND superseded_by IS NULL"
            f"{extra} ORDER BY updated_at DESC"
        )
        return await self.db.call(
            lambda c: [Memory.from_row(r) for r in c.execute(sql, kinds).fetchall()]
        )

    async def update(
        self, mid: int, *, text: str | None = None, pinned: bool | None = None
    ) -> Memory | None:
        def go(con: sqlite3.Connection) -> Memory | None:
            m = self._get(con, mid)
            if m is None:
                return None
            with tx(con):
                if text is not None:
                    clean = " ".join(text.split())[:MAX_TEXT]
                    if not clean:
                        raise ValueError("empty memory")
                    con.execute(
                        "UPDATE memories SET text = ?, source = 'user_edited', updated_at = ?"
                        " WHERE id = ?",
                        (clean, time.time(), mid),
                    )
                if pinned is not None:
                    con.execute("UPDATE memories SET pinned = ? WHERE id = ?", (int(pinned), mid))
            return self._get(con, mid)

        return await self.db.call(go)

    async def delete(self, ids: list[int]) -> list[int]:
        """Delete memories; what they superseded comes back into use (Undo)."""

        def go(con: sqlite3.Connection) -> list[int]:
            done = []
            with tx(con):
                for mid in ids:
                    # ON DELETE SET NULL restores the memories this one superseded.
                    if con.execute("DELETE FROM memories WHERE id = ?", (mid,)).rowcount:
                        done.append(mid)
            return done

        return await self.db.call(go)

    async def export(self) -> dict[str, Any]:
        def go(con: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = con.execute(f"SELECT {_COLS} FROM memories ORDER BY id").fetchall()
            return [Memory.from_row(r).as_dict() for r in rows]

        return {
            "exported_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "schema_version": SCHEMA_VERSION,
            "memories": await self.db.call(go),
        }

    async def paused(self) -> bool:
        def go(con: sqlite3.Connection) -> bool:
            r = con.execute("SELECT value FROM meta WHERE key = 'paused'").fetchone()
            return bool(r and r["value"] == "1")

        return await self.db.call(go)

    async def set_paused(self, paused: bool) -> None:
        await self.db.call(
            lambda c: c.execute(
                "INSERT INTO meta (key, value) VALUES ('paused', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("1" if paused else "0",),
            )
        )
