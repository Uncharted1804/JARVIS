"""Checks on what a web call would send out (Phase 5a.1, ADR-0011).

A web page in a turn's results can ask the model to put recalled <memory> text into a
web_search query or a web_fetch URL. These checks find that in code; the permission
engine then asks the user (L2) with the reason on the card.

- `leaked_memory`: the query or URL (URL-decoded) contains a run of RUN_WORDS content
  words, in order, from the recalled memories that the user didn't type in this message.
  It's a word match: paraphrased, translated, abbreviated or otherwise encoded text
  (base64, hex, one letter per word) gets through. It catches the plain copy that a
  prompt injection usually asks for, not a determined encoder.
- `same_url`: the light normalisation used to match a fetch against the user's URLs and
  this turn's search results (scheme and host case, a trailing slash, the fragment);
  the query string must match exactly, because that is where data would go.
"""

from __future__ import annotations

import re
from functools import lru_cache
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from jarvis.memory.store import STOPWORDS, _stem

# Measured with scripts/exfil_runs.py on 66 searches and fetches from the tool_eval dumps
# (ADR-0011, "Memories and web calls"): 1 and 2 had no false positives there, but 1 asks
# on every personalised search ("weather where I live" -> "Pune weather"); 3 caught only
# 3 of 5 injected copies.
RUN_WORDS = 2

_WORD = re.compile(r"[a-z0-9]+")


def decode(text: str) -> str:
    """URL-decoded until it stops changing (at most 3 rounds: %2520 → %20 → space)."""
    for _ in range(3):
        nxt = unquote_plus(text)
        if nxt == text:
            break
        text = nxt
    return text


def words(text: str) -> list[str]:
    """Content words in order: decoded, lowercased, stemmed, stopwords dropped. URL
    punctuation (/ ? & = - _ .) separates words."""
    out = []
    for w in _WORD.findall(decode(text).lower()):
        if w in STOPWORDS:
            continue
        out.append(_stem(w))
    return out


def _grams(ws: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(ws[i : i + n]) for i in range(len(ws) - n + 1)}


@lru_cache(maxsize=32)
def _memory_runs(memory: str, typed: str, n: int) -> frozenset[tuple[str, ...]]:
    return frozenset(_grams(words(memory), n) - _grams(words(typed), n))


def leaked_memory(value: str, memory: str, typed: str, n: int = RUN_WORDS) -> bool:
    """True if `value` (a query or URL) holds a run of n memory words the user didn't
    type in this message."""
    if not memory or not value:
        return False
    runs = _memory_runs(memory, typed, n)
    return bool(runs) and not runs.isdisjoint(_grams(words(value), n))


def same_url(url: str) -> str:
    """A URL for matching: scheme and host lowercased, no fragment, no trailing slash on
    the path. The query is kept as is."""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return url
    path = p.path.rstrip("/")
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, p.query, ""))
