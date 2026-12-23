"""Grounding guard for answers built from web results (ADR-0009).

A small local model, answering from search results, sometimes fills gaps from memory: a
price that's in no result, last year's winner, an old version number. The guard checks
the claims in each sentence against the full text the model was shown and holds back any
sentence with a claim that isn't there.

Claims are numbers (prices, scores, versions, percentages), dates (month and day) and
proper names: capitalised words that aren't the first word of a sentence, list item or
clause and aren't common words. Matching ignores case and normalises currency signs,
thousands separators (1,27,740 and 127,740 alike), "$45k" and date formats ("Dec 6",
"6 December", "2026-12-06").
"""

from __future__ import annotations

import re

MONTHS = {
    m: i + 1
    for i, names in enumerate(
        [
            ("january", "jan"),
            ("february", "feb"),
            ("march", "mar"),
            ("april", "apr"),
            ("may",),
            ("june", "jun"),
            ("july", "jul"),
            ("august", "aug"),
            ("september", "sep", "sept"),
            ("october", "oct"),
            ("november", "nov"),
            ("december", "dec"),
        ]
    )
    for m in names
}
WEEKDAYS = {
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
}  # fmt: skip

# Capitalised words that aren't names: sentence starters, fillers, the persona's own.
NOT_A_NAME = (
    set(
        """the a an it its this that these those there they he she we you your i
    and but so or also however still yet maybe just no yes not only some most many few
    as at by for from in into of on to with without about after before over under
    check keep try let looks look sounds seems here what when where who why how which
    if while though although since because then now today currently latest recent new
    good great sure okay ok well sorry unfortunately apparently overall plus meanwhile
    shaurya jarvis sir both note notes source sources mostly stay either neither each
    every all any none other another such more less much very really quite
    am pm utc ist gmt celsius fahrenheit""".split()
    )
    | set(MONTHS)
    | WEEKDAYS
)

_MONTH = r"(?:" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\.?"
# "December 6", "Dec 6th", "6 December", "6th of Dec"
DATE_MD = re.compile(rf"\b(?P<m>{_MONTH})\s+(?P<d>\d{{1,2}})(?:st|nd|rd|th)?\b", re.I)
DATE_DM = re.compile(rf"\b(?P<d>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<m>{_MONTH})\b", re.I)
DATE_ISO = re.compile(r"\b\d{4}-(?P<m>\d{2})-(?P<d>\d{2})\b")
# A score or series result, hyphen or en dash: "2-1" (both <= 20; "22-25" is a range).
SCORE = re.compile(r"(?<![\w.])(?P<a>\d{1,2})\s?[-\u2013]\s?(?P<b>\d{1,2})(?![\w%]|\.\d)")
NUMBER = re.compile(
    r"(?<![\w.])(?:[vV](?=\d))?(?P<cur>[$\u20b9\u20ac\u00a3])?\s?"
    r"(?P<n>\d(?:[\d,]*\d)?(?:\.\d+)*)(?P<k>[kK]\b)?"
)
URL_HOST = re.compile(r"https?://([^/\s]+)")
_NAME_WORD = re.compile(r"[A-Za-z][\w'\u2019.&-]*")
_SENTENCE = re.compile(r"(?<=[.!?:;])\s+|\n+")


def _digits(raw: str, *, thousands: bool) -> str:
    """'1,27,740' -> '127740'; '$45k' -> '45000' when ``thousands``."""
    n = re.sub(r"(?<=\d),(?=\d)", "", raw).rstrip(".,")
    if thousands:
        try:
            n = str(round(float(n) * 1000))
        except ValueError:
            pass
    return n


def _norm_corpus(text: str) -> str:
    text = re.sub(r"(?<=\d),(?=\d)", "", text)  # thousands separators, Indian or not
    # "$45k" / "₹2.5k" -> 45000 / 2500, so either form in the answer matches.
    return re.sub(
        r"(?<=[$\u20b9\u20ac\u00a3])\s?(\d+(?:\.\d+)?)[kK]\b",
        lambda m: str(round(float(m[1]) * 1000)),
        text,
    )


def _dates(text: str) -> set[tuple[int, int]]:
    out: set[tuple[int, int]] = set()
    for pat in (DATE_MD, DATE_DM):
        for m in pat.finditer(text):
            out.add((MONTHS[m["m"].lower().rstrip(".")], int(m["d"])))
    for m in DATE_ISO.finditer(text):
        out.add((int(m["m"]), int(m["d"])))
    return out


class Evidence:
    """The text an answer may draw on: the tool results, the user's words, the date line."""

    def __init__(self, *texts: str) -> None:
        raw = "\n".join(t for t in texts if t)
        self.text = _norm_corpus(raw)
        self.low = self.text.lower()
        self.dates = _dates(raw)
        self.hosts = [h.lower() for h in URL_HOST.findall(raw)]
        dashes = re.sub(r"\s?[-\u2013]\s?", "-", self.text)
        self.scores = {(m["a"], m["b"]) for m in SCORE.finditer(dashes)}

    def has_word(self, word: str) -> bool:
        low = word.lower()
        if re.search(rf"(?<![a-z0-9]){re.escape(low)}(?![a-z0-9])", self.low):
            return True
        return len(low) >= 4 and any(low in h for h in self.hosts)  # The Guardian

    def has_number(self, n: str) -> bool:
        return bool(re.search(rf"(?<![\d.]){re.escape(n)}(?!\d)", self.text))


def unsupported(sentence: str, ev: Evidence) -> list[str]:
    """Claims in one sentence (or a whole answer) that the evidence doesn't contain."""
    out: list[str] = []
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", sentence)  # markdown links
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[*_`#]", "", text)

    # Dates first; their digits aren't checked again as numbers.
    def date(m: re.Match[str]) -> str:
        md = (MONTHS[m["m"].lower().rstrip(".")], int(m["d"]))
        if md not in ev.dates:
            out.append(m.group().strip())
        return " "

    for pat in (DATE_MD, DATE_DM):
        text = pat.sub(date, text)
    for m in DATE_ISO.finditer(text):
        if (int(m["m"]), int(m["d"])) not in ev.dates:
            out.append(m.group())
    text = DATE_ISO.sub(" ", text)

    # Scores: the pair must appear as a pair.
    def score(m: re.Match[str]) -> str:
        if (m["a"], m["b"]) not in ev.scores:
            out.append(m.group())
        return " "

    text = SCORE.sub(lambda m: score(m) if max(int(m["a"]), int(m["b"])) <= 20 else m[0], text)

    for part in _SENTENCE.split(text):
        part = re.sub(r"^\s*(?:[-\u2022+>]|\d+[.)])\s+", "", part)
        part = re.sub(r"^[\s\"'(\u201c\u2018]+", "", part)
        for j, word in enumerate(_NAME_WORD.findall(part)):
            for piece in word.split("-"):
                piece = re.sub(r"['\u2019]s$", "", piece).strip(".'\u2019&")
                if j == 0 or len(piece) < 2 or not piece[0].isupper():
                    continue
                if "'" in piece or "\u2019" in piece or piece.lower() in NOT_A_NAME:
                    continue  # contractions ("I'd", "Let's") and common words
                if not ev.has_word(piece):
                    out.append(piece)

    for m in NUMBER.finditer(text):
        n = _digits(m["n"], thousands=bool(m["k"] and m["cur"]))
        if n and not ev.has_number(n):
            out.append(m.group().strip())
    return list(dict.fromkeys(out))


class SentenceSplitter:
    """Splits streamed text into sentences, so each is checked as soon as it's complete."""

    # A sentence ends at . ! ? (plus closing quotes or brackets) before whitespace, or at a
    # newline. "3.11" doesn't end one, nor does "Dec." or "Dr." before a word.
    _END = re.compile(r"[.!?][\"'\u201d\u2019)\]*]*(?=\s)|\n+")
    _ABBREV = re.compile(
        r"(?:\b(?:jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec|mr|mrs|ms|dr|st|vs|e\.g|i\.e"
        r"|u\.s|approx|inc|ltd|jr|sr))\.$",
        re.I,
    )

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, text: str) -> list[str]:
        self._buf += text
        out: list[str] = []
        pos = 0
        while m := self._END.search(self._buf, pos):
            if self._ABBREV.search(self._buf[: m.end()]):
                pos = m.end()
                continue
            out.append(self._buf[: m.end()])  # the next sentence keeps its leading space
            self._buf = self._buf[m.end() :]
            pos = 0
        return out

    def flush(self) -> str:
        rest, self._buf = self._buf, ""
        return rest

    @property
    def pending(self) -> str:
        """The unfinished sentence held so far."""
        return self._buf

    def take_space(self) -> str:
        """The whitespace that starts the held text, removed from it: sent with the
        sentence before, so a reader downstream (speech) sees that sentence has ended."""
        rest = self._buf.lstrip()
        space, self._buf = self._buf[: len(self._buf) - len(rest)], rest
        return space
