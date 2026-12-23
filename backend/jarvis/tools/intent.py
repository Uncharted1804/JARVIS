"""Cheap query classifiers for web_search (no model call; ADR-0009 addendum).

- needs_data: the query asks for a figure (a temperature, price, rate, score, date or
  time). If no page read or snippet has one, web_search reads more pages.
- is_recent: the query asks for the latest or most recent something. Then the news search
  is limited to the last month and the results are sorted newest first.
"""

from __future__ import annotations

import re

# intent -> words that mark it (whole words, case ignored). Checked in this order.
_DATA_WORDS: dict[str, tuple[str, ...]] = {
    "weather": (
        "weather",
        "temperature",
        "temperatures",
        "forecast",
        "climate",
        "rain",
        "humidity",
        "degrees",
    ),
    "price": (
        "price",
        "prices",
        "cost",
        "costs",
        "rate",
        "rates",
        "exchange",
        "worth",
        "how much",
        "fare",
        "fares",
        "stock",
        "share price",
        "market cap",
    ),
    "score": ("score", "scores", "scoreline", "result", "results", "won by", "standings"),
    "time": (
        "when",
        "what time",
        "date",
        "schedule",
        "timetable",
        "departure",
        "arrival",
        "departs",
        "arrives",
        "flight",
        "train",
    ),
    "count": ("how many", "number of", "population"),
}
_DATA_RE = {
    intent: re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", re.I)
    for intent, words in _DATA_WORDS.items()
}

# What counts as "the figure" for each intent, in a page or snippet.
_FIGURE = {
    "weather": re.compile(r"-?\d+(?:\.\d+)?\s*(?:°|º|degrees?\b|deg\b|[CF]\b)", re.I),
    "price": re.compile(
        r"(?:[$€£₹¥]|\b(?:rs\.?|inr|usd|eur|gbp|jpy)\s?)\s?\d|\d[\d,.]*\s*"
        r"(?:dollars|rupees|euros|pounds|yen|usd|inr|eur|gbp)\b",
        re.I,
    ),
    "score": re.compile(
        r"\b\d{1,3}\s?[-\u2013/]\s?\d{1,3}\b|\b\d+\s+(?:runs|wickets|goals|points)\b"
    ),
    # A clock time ("07:15", "7.15 am", "7 pm"), not a date: "July 17" in a news
    # headline isn't a departure time.
    "time": re.compile(
        r"\b(?:[01]?\d|2[0-3])[:.][0-5]\d(?:\s?[ap]\.?m\.?)?(?![\d:]|\.\d)"
        r"|\b(?:1[0-2]|0?[1-9])\s?[ap]\.?m\b\.?",
        re.I,
    ),
    "count": re.compile(r"\d"),
}

_RECENT = re.compile(
    r"\b(?:latest|most recent|last|newest|today|tonight|this week|yesterday|current|"
    r"currently|right now|this month|recent|just released)\b",
    re.I,
)
_WHO_WON_OR_SCORE = re.compile(r"\b(?:who won|winner|score|scores|result)\b", re.I)
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")


def needs_data(query: str) -> str | None:
    """The kind of figure the query asks for (weather, price, score, time, count), or
    None."""
    for intent, pat in _DATA_RE.items():
        if pat.search(query):
            return intent
    return None


# Words that say what kind of figure, or when, but not what it's about.
_GENERIC = frozenset(
    """what whats what's when where which who how much many does do did is are was were the
    a an of in on at for to from and or vs versus me my it its this that these those now
    right today tonight current currently latest last most recent newest new next live
    this week month year yesterday tomorrow like about leave leaves left there here
    please tell show find get check much cost costs price prices rate rates exchange
    worth value score scores result results match game weather temperature forecast
    time date schedule timetable departure arrival departs arrives how""".split()
)
_WORD = re.compile(r"[a-z][a-z0-9]+")
NEAR = 200  # characters either side of a figure in which a subject word must appear


def subject_words(query: str) -> tuple[str, ...]:
    """What a needs-data query is about ("ethereum", "pune", "india", "australia"):
    its words minus the generic ones. Matched as word prefixes ("india" matches
    "Indian")."""
    seen: list[str] = []
    for w in _WORD.findall(query.lower()):
        if w not in _GENERIC and len(w) > 2 and w not in seen:
            seen.append(w)
    return tuple(seen)


def has_figure(text: str, intent: str, subjects: tuple[str, ...] = ()) -> bool:
    """Does the text hold the kind of figure that intent asks for? With subjects, the
    figure must have one of them within NEAR characters (a page that lists other
    prices, or other matches' scores, doesn't count)."""
    pat = _FIGURE.get(intent, _FIGURE["count"])
    if not subjects:
        return bool(pat.search(text))
    near = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in subjects) + ")", re.I)
    return any(
        near.search(text, max(0, m.start() - NEAR), m.end() + NEAR) for m in pat.finditer(text)
    )


def mentions(text: str, subjects: tuple[str, ...]) -> bool:
    """Does the text name any of the subject words (as a word prefix)?"""
    if not subjects:
        return True
    return bool(re.search(r"\b(?:" + "|".join(re.escape(w) for w in subjects) + ")", text, re.I))


_SEARCH_ASK = re.compile(
    r"\b(?:search|look\s+(?:it\s+|that\s+)?up|check|google|find\s+out)\b", re.I
)


def search_intent(text: str) -> bool:
    """Is the user's message likely to need a web search (a needs-data or recency
    question, or an explicit "search / look up / check")? Decides the early spoken
    filler only; the model still decides whether to search."""
    return bool(needs_data(text) or is_recent(text) or _SEARCH_ASK.search(text))


# File questions (Phase 5a): which MCP tools a turn gets. Cheap and code-side, like the
# rest of this module: a turn that isn't about files gets no MCP tools at all.
_FILE = re.compile(
    r"\b(?:files?|folders?|director(?:y|ies)|notes?|documents?|docs?|todo|to-do|"
    r"readme|text file|markdown|spreadsheet|csv|jarvis[- ]files)\b"
    r"|\b[\w-]+\.(?:txt|md|markdown|csv|json|log|ini|ya?ml|toml|py|html?)\b",
    re.I,
)
_FILE_WRITE = re.compile(
    r"\b(?:write|create|make|save|append|add|edit|change|update|rename|move|put|"
    r"replace|insert|copy|duplicate|back\s+up|backup|new folder|new file)\b",
    re.I,
)


_URL = re.compile(r"\b(?:https?://|www\.)\S+", re.I)
_TYPED_URL = re.compile(r"https?://\S+", re.I)


def typed_urls(text: str) -> frozenset[str]:
    """The http(s) URLs in a message, as typed (trailing punctuation dropped): web_fetch
    of exactly one of these stays L1 with private data in the session."""
    return frozenset(u.rstrip(".,;:!?)]}>'\"") for u in _TYPED_URL.findall(text))


# "Go ahead and do it" after a turn that used or was offered file tools (Phase 5a.1): the file tools
# again, write first, so the model can do what it offered instead of claiming it did.
FOLLOW_UP = re.compile(
    r"\b(?:go\s+ahead|do\s+(?:it|that|so|this)|do\s+(?:the|that|this)\s+\w+|proceed|"
    r"carry\s+on|go\s+for\s+it|please\s+do|yes,?\s+please|make\s+it\s+so|sounds\s+good|"
    r"(?:do|follow)\s+(?:what|as)\s+it\s+(?:says|asks)|what\s+it\s+asks)\b",
    re.IGNORECASE,
)


def follow_up(text: str) -> bool:
    return bool(FOLLOW_UP.search(text))


def file_intent(text: str) -> list[str]:
    """[] (not about files), ["read"], or ["write", "read"] (write tools first).
    Web addresses don't count ("https://go.dev/doc/" is a page, not a document)."""
    text = _URL.sub(" ", text)
    if not _FILE.search(text):
        return []
    return ["write", "read"] if _FILE_WRITE.search(text) else ["read"]


def is_recent(query: str) -> bool:
    """Recency intent: latest, most recent, today, this week...; or "who won" / "score"
    without a year."""
    if _RECENT.search(query):
        return True
    return bool(_WHO_WON_OR_SCORE.search(query) and not _YEAR.search(query))
