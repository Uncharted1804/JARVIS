"""Known integrations that aren't connected (Phase 5a, ADR-0011): decided in code.

When the user's message names an unconnected integration ("check my Gmail"), the turn gets
a fixed note: say it isn't connected, what connecting it would involve, offer to note it
as a to-do; no tool, no made-up result. The turn gets no tools at all, and a reply
sentence that claims the service's data ("you have 3 new emails") is dropped and replaced
by "<name> isn't connected yet, so I can't see that." (ClaimGuard).
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from jarvis.config import config_dir

FIXED_LINE = "{name} isn't connected yet, so I can't see that."
OPENER = "{name} isn't connected yet."
NEEDS_LINE = "Connecting it needs {needs}; the steps are in the Capabilities panel."
TODO_LINE = "Want me to note connecting {name} as a to-do?"
# What the reply must hold; code adds whatever the model left out (Integration.complete).
SAYS_NOT_CONNECTED = re.compile(r"\b(?:isn\W?t|is not|not|aren\W?t)\s+(?:yet\s+)?connected", re.I)
SAYS_NEEDS = re.compile(
    r"\b(?:it|this|that|connecting(?: it| \w+)?|you(?:\W?d)?)\s+(?:would\s+)?(?:needs?|requires?)\b"
    r"|\bsign[- ]?in\b|\boauth\b|\btoken\b|\bapi key\b|\bdeveloper app\b",
    re.I,
)
OFFERS_TODO = re.compile(r"\bto-?do\b|\bremind(?:er)?\b|\bnote (?:it|that|this|connecting)", re.I)

NOTE = (
    "{name} isn't connected to JARVIS yet: you can't see or change anything in it, and no "
    "tool can. In two or three short sentences: say plainly that {name} isn't connected "
    "yet; say connecting it would let you {can}; say it needs {needs}, and that the setup "
    "steps are in the Capabilities panel. Offer to note connecting {name} as a to-do. "
    "Never describe, guess or invent anything from {name} (no emails, events, files, "
    "counts or names)."
)


class Integration(BaseModel):
    key: str
    name: str
    server: str
    keywords: list[str]
    can: list[str] = Field(default_factory=list)
    needs: list[str] = Field(default_factory=list)
    setup_url: str = ""
    url_verified: bool = False
    server_url: str = ""
    levels: dict[str, str] = Field(default_factory=dict)
    claims: list[str] = Field(default_factory=list)
    connected: bool = False

    def matches(self, text: str) -> bool:
        return any(
            re.search(
                r"(?<![\w-])" + re.escape(k).replace(r"\ ", r"\s+") + r"(?![\w-])", text, re.I
            )
            for k in self.keywords
        )

    def note(self) -> str:
        return NOTE.format(
            name=self.name, can=_join(self.can, "or"), needs=_join(self.needs, "and")
        )

    def fixed_line(self) -> str:
        return FIXED_LINE.format(name=self.name)

    def complete(self, kept: list[str], dropped: bool) -> str:
        """The reply: the model's sentences that claim nothing, plus whatever it left
        out of the three things it must say (not connected, what it needs, a to-do)."""
        text = " ".join(s.strip() for s in kept if s.strip())
        parts = [text] if text else []
        if not SAYS_NOT_CONNECTED.search(text):
            parts.insert(0, self.fixed_line() if dropped else OPENER.format(name=self.name))
        elif dropped:
            parts.append(self.fixed_line())
        if not SAYS_NEEDS.search(text):
            parts.append(NEEDS_LINE.format(needs=_join(self.needs, "and")))
        if not OFFERS_TODO.search(text):
            parts.append(TODO_LINE.format(name=self.name))
        return " ".join(parts)

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(exclude={"claims", "keywords"}) | {"keywords": self.keywords}


def _join(items: list[str], word: str) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + f" {word} " + items[-1]


def load_catalog(path: Path | None = None, connected: set[str] | None = None) -> list[Integration]:
    """config/integrations_catalog.toml; `connected`: the names of MCP servers that are
    configured and switched on."""
    p = path or config_dir() / "integrations_catalog.toml"
    if not p.exists():
        return []
    raw = tomllib.loads(p.read_text(encoding="utf-8"))
    out = []
    for key, body in (raw.get("integrations") or {}).items():
        entry = Integration(key=key, **body)
        for c in entry.claims:
            re.compile(c)  # a bad pattern fails at startup, not mid-reply
        entry.connected = entry.server in (connected or set())
        out.append(entry)
    return out


def unconnected_match(text: str, catalog: list[Integration]) -> Integration | None:
    """The first unconnected integration the message asks about, or None."""
    for entry in catalog:
        if not entry.connected and entry.matches(text):
            return entry
    return None


class ClaimGuard:
    """Drops reply sentences that claim the unconnected service's data."""

    _GENERIC = (
        r"\byou(?:\Wve| have)\s+\d+\s+new\b",
        r"\bhere(?:\Ws| is| are)\s+(?:your|the)\s+(?:latest|recent|new|unread)\b",
    )

    def __init__(self, entry: Integration) -> None:
        self.entry = entry
        self._pats = [re.compile(c, re.I) for c in (*entry.claims, *self._GENERIC)]
        self.dropped = 0

    def claims(self, sentence: str) -> bool:
        return any(p.search(sentence) for p in self._pats)
