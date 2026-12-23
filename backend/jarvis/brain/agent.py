"""The tool loop for one user turn (ADR-0008).

    model (with tool definitions) ──ToolCall──► executor (validate → permission → run)
          ▲                                            │
          └──── tool result (untrusted = wrapped) ◄─────┘   at most `max_rounds` times,
                                                             then one answer without tools

Text streams to the caller as it arrives. On a turn that answers from web results, text
streams sentence by sentence through the grounding guard (grounding.py): a sentence with
a claim that's in no result is held back, the answer is regenerated once with a note
listing those claims, and any sentence of the second attempt that still fails is dropped
("I couldn't confirm the rest."). Tool exchanges live only for this turn: the
session stores the final answer, not the tool results (they would crowd the 8k context).
Stop cancels the task running this generator, which cancels the provider stream or the
tool that is running.
"""

from __future__ import annotations

import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from jarvis.brain.action_claims import ActionClaims
from jarvis.brain.grounding import Evidence, SentenceSplitter, _dates, unsupported
from jarvis.brain.provider import (
    BrainEvent,
    Done,
    Error,
    LLMProvider,
    Message,
    TextDelta,
    ToolCall,
    Usage,
)
from jarvis.clock import format_now, local_now
from jarvis.integrations import ClaimGuard, Integration
from jarvis.tools.base import Source, TurnContext
from jarvis.tools.executor import ToolExecutor
from jarvis.tools.intent import is_recent
from jarvis.tools.untrusted import wrap_untrusted

FINAL_ANSWER_NUDGE = (
    "You've used the tools as many times as allowed for this question. Answer now with "
    "what you have, and say if something couldn't be checked."
)
MAX_SOURCES = 5
# A reply that promises or claims an action ("I'll open that", "I've sent it", "let me
# check again", "I'll forget that") in a round that made no tool call gets one re-prompt
# per turn. "I'll remember that" is fine: saving is not a tool (the extractor does it).
BROKEN_PROMISE = re.compile(
    r"\b(?:I['\u2019]ll|I will|I['\u2019]m going to|let me)\s+(?:go ahead and |now |just |also )?"
    r"(?:open|send|set|launch|start|play|call|text|book|order|remind|check|try|look|search"
    r")\b"
    r"|\bI(?:['\u2019]ve| have)\s+(?:just |now |also )?"
    r"(?:opened|sent|set|launched|started|played|booked|ordered|texted|called"
    r")\b"
    r"|\bopening (?:it|that|this|the|[\w-]+\.(?:com|org|net|in|io))\b",
    re.IGNORECASE,
)
REPROMPT = "Call the tool or say you can't."
# A reply with a tool call written out as text, anywhere in it ('Web_search "weather in
# Pune"', '<memory_search query="...">', '{"name": "web_search", ...}', 'get_time()') is
# held back (never shown or spoken) and re-prompted once; if the retry does it again, the
# reply is a fixed line.
TOOL_TEXT_REPROMPT = "Call the tool properly or answer without it."
TOOL_TEXT_FAILED = "Sorry, I tripped over that. Could you ask again?"
# An empty reply: the model called a tool it wasn't offered (qwen3 tries "copy_file" or
# "delete_file"; Ollama drops the call, so nothing arrives). One re-prompt, then this line.
NO_SUCH_TOOL_REPROMPT = (
    "That tool doesn't exist. Use only the tools you were given, or say plainly that you "
    "can't do it."
)
NO_SUCH_TOOL_FAILED = "I can't do that with the tools I have."
_QUOTES = "`\"'*"


def _alts(names: list[str]) -> str:
    return "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))


def is_tool_text(text: str, names: list[str]) -> bool:
    """A registered tool name (any case) written as a call anywhere in the text."""
    if not names:
        return False
    a, q = _alts(names), re.escape(_QUOTES)
    shapes = (
        rf"<\s*/?\s*(?:{a})(?![\w])",  # <tool ...>...</tool>, <tool .../>
        rf"\{{\s*\"(?:{a})\"\s*:",  # {"tool": ...}
        rf"\{{\s*\"(?:name|tool|tool_name|function)\"\s*:\s*\"(?:{a})\"",  # {"name": "tool"}
        rf"(?<![\w])(?:{a})\s*\(",  # tool(...)
        rf"(?<![\w])(?:{a})[{q}]*\s*:?\s*(?:[\"'{{\[]|\w+\s*=)",  # tool "x", tool: {...}, tool q=
        rf"^\s*[{q}]*(?:{a})[{q}]*\s*(?:\(|:|\s+\S)",  # a reply that starts with the name
    )
    return any(re.search(p, text, re.IGNORECASE) for p in shapes)


class ToolTextScanner:
    """Releases streamed text up to the first place a tool call could start ('<', '{' or
    a registered tool name); from there it holds everything until the reply is complete.
    A trailing word that could still become a tool name waits for the next chunk."""

    def __init__(self, names: list[str]) -> None:
        self.names = [n.lower() for n in names]
        self._name = (
            re.compile(rf"(?<![\w])(?:{_alts(names)})(?![\w])", re.IGNORECASE) if names else None
        )
        self.text = ""
        self.released = 0
        self.locked = False

    def feed(self, chunk: str) -> str:
        self.text += chunk
        if self.locked:
            return ""
        rest = self.text[self.released :]
        if self._name is None:
            self.released = len(self.text)
            return rest
        found = [i for i in (rest.find("<"), rest.find("{")) if i >= 0]
        if m := self._name.search(rest):
            found.append(m.start())
        if found:
            cut = min(found)
            self.locked = True
        else:
            w = re.search(r"\w+$", rest)
            partial = w is not None and any(n.startswith(w.group().lower()) for n in self.names)
            cut = w.start() if partial and w else len(rest)
        self.released += cut
        return rest[:cut]

    @property
    def pending(self) -> str:
        return self.text[self.released :]

    @property
    def shown(self) -> str:
        return self.text[: self.released]


def _strip_markup(text: str) -> str:
    return re.sub(r"<[^>]*>|[*_`#]", "", text).strip()


# The action-claim guard holds a sentence until it ends, or until it is this long.
LONG_SENTENCE = 200
# Tools whose results an answer must stay within (the grounding guard's evidence).
GROUNDED_TOOLS = frozenset({"web_search", "web_fetch"})
# L1 tools that do something: once one has worked, "I'll remember that" is a true claim.
ACTION_TOOLS = frozenset({"memory_save", "memory_forget"})
GUARD_NOTE = "These are not in the results: {claims}. Remove them or say you couldn't confirm them."
GUARD_CONTINUE = (
    "You've already said: \"{said}\". Write only the rest of the answer; don't repeat that."
)
# After an action the user turned down (or didn't answer), the turn ends with a fixed line:
# left to narrate, qwen3:8b sometimes claimed the page had opened anyway.
NOT_DONE = {"denied": "Okay, I've left it.", "timeout": "No answer, so I've left it."}
COULDNT_CONFIRM_REST = "I couldn't confirm the rest."
COULDNT_CONFIRM = "I couldn't confirm that from what I found."
# Personal questions (ADR-0010): the answer may only use <memory> and the conversation.
PERSONAL_NOTE = "Not in memory: {claims}. Say you don't know and offer to remember it."
# After a tool returned untrusted web content (ADR-0010): pages can't be saved.
UNTRUSTED_NOTE = "You can't save anything from web pages. Don't say 'got it' about their contents."
# Save claims (ADR-0010). On a turn where nothing can be saved (memory paused, or web
# content in the turn) a sentence claiming a save is dropped before it is shown or spoken.
SAVE_CLAIM = re.compile(
    r"\bI(?:['\u2019]ve| have)\s+(?:just |now |also )?(?:saved|noted|stored|remembered|"
    r"made a note)\b"
    r"|\bI(?:['\u2019]ll| will)\s+(?:be sure to |make sure to )?(?:remember|note|save|store|"
    r"keep (?:that|it|this)(?: in mind)?)\b"
    r"|\bnoted\b|\bsaved (?:that|it|this)\b|\b(?:in|to) (?:my )?memory\b",
    re.IGNORECASE,
)
_GOT_IT = re.compile(r"^\s*[\"'*]*(?:got it|noted|understood)\b", re.IGNORECASE)
REMEMBER_ASK = re.compile(
    r"\b(?:remember|keep (?:it |that |this )?in mind|make a note|note (?:that|down)"
    r"|don['\u2019]t forget)\b",
    re.IGNORECASE,
)
PAUSED_LINE = "Memory is paused, so I won't keep that."
# A "remember ..." request holding a password, PIN or account number gets this fixed
# reply; the model isn't asked at all (ADR-0010).
NO_SECRETS_REPLY = (
    "I won't keep that. I don't store passwords, PINs or account numbers. "
    "A password manager is the safe place for it."
)
PERSONAL_FALLBACK = "You haven't told me that yet. Want me to remember it?"
# Thin answers (ADR-0009 addendum): a web answer left with fewer than THIN_WORDS content
# words after the guard is held back and, at the end, replaced by a line built from the
# top source's name, date and headline (never its body). One that still holds a figure
# keeps it, with where and when it came from added.
THIN_WORDS = 8
THIN_FALLBACK = "The {lead} I found is from {by}: {headline}. I couldn't confirm more than that."
THIN_SOURCE = "That's from {by}."
_FUNCTION_WORDS = frozenset(
    """a an the this that these those it its it's is are was were be been being am do does
    did has have had i i'm i've i'd you your we our they their he she his her him them me my
    of in on at to for from by with as and or but if so than then there here what which who
    whom when where why how not no yes just also very about into over up out can could would
    should will shall may might must""".split()
)
_RESULT_HEAD = re.compile(r"^\[(\d+)\] (.*?)(?:, (\d{4}-\d{2}-\d{2}))?: (.*)$", re.M)
_MONTHS = (
    "January February March April May June July August September October November December"
).split()


def content_word_count(text: str) -> int:
    """Words that carry meaning (not articles, pronouns, auxiliaries or prepositions),
    counted with repeats; numbers count."""
    words = re.findall(r"[A-Za-z0-9$€£₹][\w'\u2019$€£₹.,%-]*", text)
    return sum(
        1 for w in words if w.lower().replace("\u2019", "'").strip(".,") not in _FUNCTION_WORDS
    )


def _without_fixed_lines(text: str) -> str:
    for line in (COULDNT_CONFIRM_REST, COULDNT_CONFIRM):
        text = text.replace(line, " ")
    return " ".join(text.split())


def _headline(raw: str) -> str:
    """A result title as safe, speakable text: no markdown, URLs or brackets; short."""
    t = re.sub(r"https?://\S+|www\.\S+", "", raw)
    t = re.sub(r"[*_`#<>\[\]{}|]", "", t)
    t = " ".join(t.split()).strip(" .:;,-")
    if len(t) > 140:
        t = t[:140].rsplit(" ", 1)[0].rstrip(" .:;,-") + "..."
    return t


def _when(date: str) -> str:
    try:
        _y, m, d = (int(x) for x in date.split("-"))
        return f"{d} {_MONTHS[m - 1]}" if 1 <= m <= 12 else ""
    except ValueError:
        return ""


def top_source(results: list[str]) -> tuple[str, str, str] | None:
    """(site, date, headline) of the top read source in this turn's web results: the
    first read page of a search, else a fetched page, else the top search result."""
    first: tuple[str, str, str] | None = None
    for content in results:
        if content.startswith("Title: "):  # web_fetch
            title = content.split("\n", 1)[0].removeprefix("Title: ")
            url = re.search(r"^URL: (\S+)", content, re.M)
            host = (
                re.sub(r"^www\.", "", re.sub(r"^https?://([^/]+).*", r"\1", url[1])) if url else ""
            )
            return host, "", title
        m = _RESULT_HEAD.search(content)
        if m is None:
            continue
        site, date, title = m[2], m[3] or "", m[4]
        if " were read;" in content.split("\n", 1)[0]:
            return site, date, title
        first = first or (site, date, title)
    return first


# Recency (ADR-0009 addendum): an answer to a "latest" question that gives no date gets
# the date of the source it used: RECENCY_DATE. It names the report's date, which isn't
# always the event's (a race on 6 December, reported on 22 December).
RECENCY_DATE = "That's from a {site} report on {when}."
RECENCY_DATE_NO_SITE = "That's from a report on {when}."
_WHEN_WORDS = re.compile(
    r"\b(?:today|yesterday|tonight|this (?:week|month|morning|evening)|last (?:week|month|"
    r"night)|(?:jan|febr)uary|march|april|may|june|july|august|september|october|november|"
    r"december)\b",
    re.I,
)
_NOT_FOUND = re.compile(
    r"\b(?:couldn't|could not|can't|cannot|didn't|did not) (?:find|confirm|see)|"
    r"\b(?:isn't|is not|aren't|wasn't|not) (?:available|listed|mentioned|clear|shown|in the)|"
    r"\b(?:don't|doesn't|do not|does not) (?:show|mention|say|give)|"
    r"\bnone of (?:the|these) results|\bnothing recent",
    re.I,
)
_ENTRY = re.compile(r"^\[\d+\] ", re.M)
_LONG_WORD = re.compile(r"[a-z][a-z0-9']{3,}")


def has_when(text: str) -> bool:
    """Does the answer say when (a date, a month, today or yesterday)?"""
    return bool(_dates(text) or _WHEN_WORDS.search(text))


def source_used(results: list[str], answer: str) -> tuple[str, str, str] | None:
    """(site, date, headline) of the result the answer most likely came from: the one
    whose headline and snippet share the most words (of 4+ letters) with it, at least 2;
    else the top source."""
    words = set(_LONG_WORD.findall(answer.lower()))
    best: tuple[int, tuple[str, str, str]] | None = None
    for content in results:
        for entry in _ENTRY.split(content)[1:]:
            m = _RESULT_HEAD.search("[0] " + entry)
            if m is None:
                continue
            snippet = re.search(r"^\s+Snippet: (.*)$", entry, re.M)
            text = f"{m[4]} {snippet[1] if snippet else ''}".lower()
            score = len(words & set(_LONG_WORD.findall(text)))
            if score >= 2 and (best is None or score > best[0]):
                best = (score, (m[2], m[3] or "", m[4]))
    return best[1] if best else top_source(results)


@dataclass
class GroundingStats:
    """What the guard did this turn (audited; never the claims themselves)."""

    active: bool = False  # the turn answered from web results
    triggered: bool = False  # a sentence had a claim that's in no result
    retry: bool = False  # the answer was regenerated once
    dropped: int = 0  # sentences of the second attempt left out
    hold_ms: int = 0  # first model token -> first sentence released
    retry_ms: int = 0  # failed sentence found -> end of the regenerated answer
    fallback: bool = False  # personal: the retry failed too, so the fixed line was said
    thin: str | None = None  # web answer too thin: "replaced" or "sourced" (ADR-0009)
    dated: bool = False  # a "latest" answer got its source's date added (ADR-0009)


@dataclass
class _Gate:
    evidence: Evidence
    stats: GroundingStats
    said: list[str]  # sentences released so far this turn
    drop: bool = False  # second attempt: drop failing sentences instead of stopping
    raw: list[str] = field(default_factory=list)  # everything the model wrote
    failed: list[str] | None = None  # unsupported claims of the sentence that failed
    started: float | None = None
    personal: bool = False  # evidence is <memory> and the conversation, not web results


@dataclass(frozen=True)
class ToolStarted:
    call_id: str
    name: str
    label: str  # "Searching the web: …" (UI only, never audited)


@dataclass(frozen=True)
class ToolFinished:
    call_id: str
    name: str
    decision: str
    summary: str
    error: bool
    duration_ms: int


AgentEvent = TextDelta | ToolStarted | ToolFinished | Done | Error


def _same(a: str, b: str) -> bool:
    def norm(t: str) -> str:
        return re.sub(r"\W+", " ", t).strip().lower()

    return norm(a) == norm(b)


def pick_sources(found: list[tuple[str, Source]]) -> list[Source]:
    """Pages actually read first, then search results; unique URLs, at most MAX_SOURCES."""
    ordered = [s for t, s in found if t == "web_fetch"] + [s for t, s in found if t != "web_fetch"]
    out: list[Source] = []
    seen: set[str] = set()
    for s in ordered:
        if s.url and s.url not in seen:
            seen.add(s.url)
            out.append(s)
    return out[:MAX_SOURCES]


def _sum(a: Usage, b: Usage) -> Usage:
    return Usage(
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        cache_read_input_tokens=a.cache_read_input_tokens + b.cache_read_input_tokens,
        cache_creation_input_tokens=a.cache_creation_input_tokens + b.cache_creation_input_tokens,
    )


class Agent:
    def __init__(
        self,
        provider: LLMProvider,
        executor: ToolExecutor | None,
        *,
        max_rounds: int = 4,
        max_chars: int = 6000,
        think_after_tools: bool = False,
        grounding_guard: bool = False,
        context: str | None = None,
        personal: str | None = None,
        paused: bool = False,
        secret: bool = False,
        tools: list[dict[str, Any]] | None = None,
        integration: Integration | None = None,
        earlier_actions: set[str] | None = None,
    ) -> None:
        self.provider = provider
        # No false claims of completed actions (Phase 5a.1, jarvis.brain.action_claims):
        # `earlier_actions` are the kinds of action that worked earlier in the session.
        self.action_claims = ActionClaims(earlier=set(earlier_actions or ()))
        # The tool definitions this turn offers (the built-ins plus MCP tools picked for
        # it, ADR-0011); None: every enabled tool.
        self.tools = tools
        # A message about an unconnected integration ("check my Gmail"): no tools, and a
        # sentence claiming its data is replaced by a fixed line (jarvis.integrations).
        self.integration = integration
        self.integration_dropped = 0
        self.executor = executor
        self.max_rounds = max_rounds
        self.max_chars = max_chars
        self.think_after_tools = think_after_tools
        self.grounding_guard = grounding_guard
        self.context = context  # per-turn system text: the <memory> block (ADR-0010)
        self.grounding = GroundingStats()
        # A question about the user: answers are checked against this (the <memory> block
        # and names) plus the conversation, when no web results are in play.
        self.personal = personal
        self.personal_stats = GroundingStats()
        self.paused = paused  # memory is paused: save claims are dropped (ADR-0010)
        # A "remember ..." request holding a password, PIN or account number (found in the
        # user's message before the reply): the fixed reply, no model call.
        self.secret = secret
        self._web_turn = False  # untrusted web content entered this turn
        self._remember_ask = False  # the user's message asks to remember something
        self._claim_first = True  # the next released sentence is the reply's first
        self.claims_dropped = 0
        self.tool_text_reprompted = False  # a tool call written as text was re-prompted
        self.tool_text_failed = False  # ...and the retry did it again (fixed line said)
        self.found: list[tuple[str, Source]] = []
        self._evidence: list[str] = []  # web tool results this turn
        self._fixed_end = False  # the turn ends with a fixed line (declined, tripped up)
        self._asked = ""  # the user's message

    def _passes(self, sentence: str, gate: _Gate) -> bool:
        """Release this sentence? Records a failure (first attempt) or a drop (second)."""
        if not sentence.strip():
            return True
        claims = unsupported(sentence, gate.evidence)
        if not claims:
            if gate.drop and any(_same(sentence, s) for s in gate.said):
                return False  # the retry repeated something already said
            if not gate.said and gate.started is not None:
                gate.stats.hold_ms = round((time.monotonic() - gate.started) * 1000)
            gate.said.append(sentence)
            return True
        gate.stats.triggered = True
        if gate.drop:
            gate.stats.dropped += 1
        else:
            gate.failed = claims
        return False

    async def _gated(
        self, stream: AsyncIterator[BrainEvent], gate: _Gate
    ) -> AsyncIterator[BrainEvent]:
        """Release text a sentence at a time, each only once it's checked. Stops at the
        first failing sentence of a first attempt (gate.failed is then set)."""
        split = SentenceSplitter()
        try:
            async for ev in stream:
                if isinstance(ev, TextDelta):
                    if gate.started is None:
                        gate.started = time.monotonic()
                    gate.raw.append(ev.text)
                    for sentence in split.feed(ev.text):
                        if self._passes(sentence, gate):
                            yield TextDelta(sentence)
                        elif gate.failed:
                            return
                    continue
                if isinstance(ev, Done):
                    rest = split.flush()
                    if self._passes(rest, gate):
                        if rest:
                            yield TextDelta(rest)
                    elif gate.failed:
                        return
                yield ev
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()

    async def _regenerate(
        self, msgs: list[Message], gate: _Gate, usage: Usage, ctx: TurnContext
    ) -> AsyncIterator[AgentEvent]:
        """One more attempt with the unsupported claims named; failing sentences dropped."""
        t0 = time.monotonic()
        gate.stats.retry = True
        msgs.append({"role": "assistant", "content": "".join(gate.raw)})
        note = GUARD_NOTE.format(claims=", ".join(gate.failed or []))
        if gate.said:
            note += " " + GUARD_CONTINUE.format(said="".join(gate.said).strip())
        msgs.append({"role": "system", "content": note})
        again = _Gate(gate.evidence, gate.stats, gate.said, drop=True)
        had_said = bool(gate.said)
        first = True
        done: Done | None = None
        stream: AsyncIterator[Any] = self._gated(
            self.provider.stream_chat(
                msgs, cancel=ctx.cancel, tools=None, think=None, context=self.context
            ),
            again,
        )
        if self._claims_on():
            stream = self._claim_filtered(stream)
        async for ev in stream:
            if isinstance(ev, TextDelta):
                if first and had_said:  # a continuation: its own sentence, capitalised
                    body = ev.text.lstrip()
                    ev = TextDelta(" " + body[:1].upper() + body[1:])
                first = False
                yield ev
            elif isinstance(ev, Error):
                yield ev
                return
            elif isinstance(ev, Done):
                done = ev
        if done is None:  # cancelled
            return
        if again.stats.dropped or not gate.said:
            tail = COULDNT_CONFIRM_REST if gate.said else COULDNT_CONFIRM
            yield TextDelta((" " if gate.said else "") + tail)
        gate.stats.retry_ms = round((time.monotonic() - t0) * 1000)
        stop = done.stop_reason if done.stop_reason != "tool_use" else "end_turn"
        yield Done(
            usage=_sum(usage, done.usage),
            stop_reason=stop,
            model=done.model,
            content=[],  # store the released text, not either attempt verbatim
            detail=done.detail,
            tokens_per_s=done.tokens_per_s,
            done_reason=done.done_reason,
        )

    def _claims_on(self) -> bool:
        return self.paused or self._web_turn

    def _keep(self, sentence: str) -> bool:
        """False for a sentence claiming a save on a turn where nothing can be saved."""
        if not sentence.strip():
            return True
        first, self._claim_first = self._claim_first, False
        lead = first and _GOT_IT.match(sentence) and (self._remember_ask or self._web_turn)
        if SAVE_CLAIM.search(sentence) or lead:
            self.claims_dropped += 1
            return False
        return True

    async def _claim_filtered(self, stream: AsyncIterator[Any]) -> AsyncIterator[Any]:
        """Release whole sentences, without save claims; on a paused turn that asked to
        remember (or claimed a save), end with the fixed paused line."""
        split = SentenceSplitter()
        released = False

        def out(sentence: str) -> TextDelta | None:
            nonlocal released
            if not self._keep(sentence):
                return None
            if not released:  # after a dropped first sentence, no leading space
                sentence = sentence.lstrip()
            released = released or bool(sentence)
            return TextDelta(sentence) if sentence else None

        try:
            async for ev in stream:
                if isinstance(ev, TextDelta):
                    for sentence in split.feed(ev.text):
                        if (d := out(sentence)) is not None:
                            yield d
                    continue
                if isinstance(ev, Done):
                    if (d := out(split.flush())) is not None:
                        yield d
                    if self.paused and (self._remember_ask or self.claims_dropped):
                        yield TextDelta((" " if released else "") + PAUSED_LINE)
                        released = True
                yield ev
            # The stream stopped without Done (a guard cut it): release what's checked.
            if (d := out(split.flush())) is not None:
                yield d
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()

    async def _regenerate_personal(
        self, msgs: list[Message], gate: _Gate, usage: Usage, ctx: TurnContext
    ) -> AsyncIterator[AgentEvent]:
        """One more attempt with the unsupported claims named, checked whole; if it still
        has one, the fixed line instead."""
        t0 = time.monotonic()
        gate.stats.retry = True
        msgs.append({"role": "assistant", "content": "".join(gate.raw)})
        note = PERSONAL_NOTE.format(claims=", ".join(gate.failed or []))
        if gate.said:
            note += " " + GUARD_CONTINUE.format(said="".join(gate.said).strip())
        msgs.append({"role": "system", "content": note})
        parts: list[str] = []
        done: Done | None = None
        async for ev in self.provider.stream_chat(
            msgs, cancel=ctx.cancel, tools=None, think=None, context=self.context
        ):
            if isinstance(ev, TextDelta):
                parts.append(ev.text)
            elif isinstance(ev, Error):
                yield ev
                return
            elif isinstance(ev, Done):
                done = ev
        if done is None:  # cancelled
            return
        body = "".join(parts).strip()
        if not _strip_markup(body) or unsupported(body, gate.evidence):
            gate.stats.fallback = True
            body = PERSONAL_FALLBACK
        if gate.said:  # a continuation: its own sentence, capitalised
            body = " " + body[:1].upper() + body[1:]
        yield TextDelta(body)
        gate.stats.retry_ms = round((time.monotonic() - t0) * 1000)
        stop = done.stop_reason if done.stop_reason != "tool_use" else "end_turn"
        yield Done(
            usage=_sum(usage, done.usage),
            stop_reason=stop,
            model=done.model,
            content=[],
            detail=done.detail,
            tokens_per_s=done.tokens_per_s,
            done_reason=done.done_reason,
        )

    def _gate(self, msgs: list[Message]) -> _Gate | None:
        if self.grounding_guard and not self._evidence and self.personal is not None:
            self.personal_stats.active = True
            said = [m["content"] for m in msgs if isinstance(m.get("content"), str)]
            ev = Evidence(self.personal, *said, format_now(local_now()))
            return _Gate(ev, self.personal_stats, said=[], personal=True)
        if not (self.grounding_guard and self._evidence):
            return None
        self.grounding.active = True
        users = [
            m["content"] for m in msgs if m["role"] == "user" and isinstance(m["content"], str)
        ]
        ev = Evidence(*self._evidence, *users, format_now(local_now()))
        return _Gate(ev, self.grounding, said=[])

    def _tool_message(self, call: ToolCall, content: str) -> Message:
        return {"role": "tool", "tool_call_id": call.id, "name": call.name, "content": content}

    def _thin_answer(self, text: str) -> str:
        """The answer to send in place of a thin one (see THIN_FALLBACK)."""
        top = top_source(self._evidence)
        if top is None:
            return text
        site, date, title = top
        by = f"{site} on {_when(date)}" if _when(date) else site
        body = _without_fixed_lines(text)
        if re.search(r"\d", body) and not unsupported(body, Evidence(*self._evidence)):
            self.grounding.thin = "sourced"
            source = THIN_SOURCE.format(by=by)
            head, sep, _ = text.rstrip().rpartition(COULDNT_CONFIRM_REST)
            if sep:  # the source goes before "I couldn't confirm the rest."
                return f"{head.rstrip()} {source} {COULDNT_CONFIRM_REST}"
            return f"{text.rstrip()} {source}"
        headline = _headline(title)
        if not headline:
            return text
        self.grounding.thin = "replaced"
        lead = "latest" if is_recent(self._asked) else "best match"
        return THIN_FALLBACK.format(lead=lead, by=by, headline=headline)

    def _recency_date(self, answer: str) -> str | None:
        """The clause to add to a "latest" answer that says no date (RECENCY_DATE), or
        None: not a recency question, the answer has a date or says it found nothing,
        or the source it used is undated."""
        if not is_recent(self._asked) or has_when(answer) or _NOT_FOUND.search(answer):
            return None
        used = source_used(self._evidence, answer)
        when = _when(used[1]) if used else ""
        if not used or not when:
            return None
        self.grounding.dated = True
        site = _headline(used[0])
        if not site:
            return RECENCY_DATE_NO_SITE.format(when=when)
        return RECENCY_DATE.format(site=site, when=when)

    async def run(self, history: list[Message], ctx: TurnContext) -> AsyncIterator[AgentEvent]:
        """The turn, a sentence at a time: a sentence claiming an action that no tool
        did this turn ("Backed up notes.txt …") is replaced before it is shown or spoken
        (ActionClaims). The other guards run inside (_run_guarded)."""
        claims = self.action_claims
        asked = next((m["content"] for m in reversed(history) if m.get("role") == "user"), "")
        claims.user_text = asked if isinstance(asked, str) else ""
        split = SentenceSplitter()

        def checked(sentence: str, after: str = "") -> TextDelta | None:
            out = claims.check(sentence)
            text = sentence if out is None else out
            return TextDelta(text + after) if text else None

        async for ev in self._run_guarded(history, ctx):
            if isinstance(ev, TextDelta):
                done = split.feed(ev.text)
                for i, sentence in enumerate(done):
                    # the space after the last one goes with it (speech sees the end now)
                    after = split.take_space() if i == len(done) - 1 else ""
                    if (d := checked(sentence, after)) is not None:
                        yield d
                # A run-on sentence isn't held for ever: past LONG_SENTENCE characters
                # what's there is checked and released (a claim in it is still caught).
                if len(split.pending) > LONG_SENTENCE and (d := checked(split.flush())):
                    yield d
                continue
            if isinstance(ev, ToolFinished):
                claims.tool_finished(ev.name, ev.decision, ev.error)
            elif isinstance(ev, ToolStarted | Done | Error):
                # text before a tool call, or the reply's end: release what's held
                if (d := checked(split.flush())) is not None:
                    yield d
            yield ev
        if (d := checked(split.flush())) is not None:  # the stream stopped without Done
            yield d

    async def _run_guarded(
        self, history: list[Message], ctx: TurnContext
    ) -> AsyncIterator[AgentEvent]:
        """The turn. On an unconnected-integration turn the (short) reply is held to its
        end: sentences claiming the service's data are dropped (ClaimGuard), and code adds
        whatever it left out of: not connected, what connecting needs, a to-do offer."""
        if self.integration is None:
            async for ev in self._run_web(history, ctx):
                yield ev
            return
        guard = ClaimGuard(self.integration)
        split = SentenceSplitter()
        kept: list[str] = []

        def take(sentence: str) -> None:
            # After one made-up claim the rest elaborates on it: drop it all.
            if self.integration_dropped or guard.claims(sentence):
                self.integration_dropped += 1
            elif sentence.strip() in (k.strip() for k in kept):
                pass  # the model said it twice (seen in the Phase 5a eval)
            else:
                kept.append(sentence)

        async for ev in self._run_web(history, ctx):
            if isinstance(ev, TextDelta):
                for sentence in split.feed(ev.text):
                    take(sentence)
                continue
            if isinstance(ev, Done):
                rest = split.flush()
                if rest:
                    take(rest)
                yield TextDelta(self.integration.complete(kept, bool(self.integration_dropped)))
            yield ev

    async def _run_web(self, history: list[Message], ctx: TurnContext) -> AsyncIterator[AgentEvent]:
        """The turn, with a web answer held back until it has THIN_WORDS content words; a
        thinner one is replaced or sourced at the end (THIN_FALLBACK). A "latest" answer
        with no date gets its source's (RECENCY_DATE)."""
        held: list[str] = []
        said: list[str] = []  # the answer text sent since the last tool round
        released = False  # this answer reached THIN_WORDS: the rest streams as it comes
        async for ev in self._run(history, ctx):
            web_answer = self.grounding_guard and bool(self._evidence)
            if isinstance(ev, TextDelta) and web_answer and not released:
                held.append(ev.text)
                so_far = "".join(held)
                if content_word_count(_without_fixed_lines(so_far)) >= THIN_WORDS:
                    held.clear()
                    released = True
                    said.append(so_far)
                    yield TextDelta(so_far)
                continue
            if isinstance(ev, TextDelta):
                said.append(ev.text)
            if held and isinstance(ev, Done):
                text = "".join(held)
                held.clear()
                if not self._fixed_end:
                    text = self._thin_answer(text)
                said.append(text)
                yield TextDelta(text)
            elif isinstance(ev, ToolStarted):
                if held:  # text before another tool round
                    yield TextDelta("".join(held))
                    held.clear()
                said.clear()
                released = False
            if (
                isinstance(ev, Done)
                and web_answer
                and not self._fixed_end
                and self.grounding.thin is None
                and said
            ):
                answer = "".join(said)
                clause = self._recency_date(answer)
                if clause:
                    yield TextDelta(clause if answer[-1:].isspace() else " " + clause)
            yield ev

    async def _run(self, history: list[Message], ctx: TurnContext) -> AsyncIterator[AgentEvent]:
        if self.secret:
            yield TextDelta(NO_SECRETS_REPLY)
            yield Done(usage=Usage(), stop_reason="end_turn", model=self.provider.model, content=[])
            return
        if self.integration is not None:
            schemas: list[dict[str, Any]] = []  # nothing can reach an unconnected service
        elif self.tools is not None:
            schemas = list(self.tools)
        else:
            schemas = self.executor.registry.schemas() if self.executor else []
        msgs: list[Message] = list(history)
        usage = Usage()
        rounds = 0
        reprompted = False  # one re-prompt per turn for a promise without a tool call
        tool_text_reprompted = False  # one re-prompt per turn for a call written as text
        names = [sc["function"]["name"] for sc in schemas]
        untrusted_noted = False
        shown: list[str] = []  # text released to the user this turn
        asked = next((m["content"] for m in reversed(history) if m.get("role") == "user"), "")
        self._asked = asked if isinstance(asked, str) else ""
        self._remember_ask = bool(REMEMBER_ASK.search(self._asked))
        acted = False  # an action tool (L2+) ran and worked this turn
        separate = False  # put a space between the promise and the re-prompted reply
        while True:
            last = rounds >= self.max_rounds or not schemas
            if last and rounds:
                msgs.append({"role": "system", "content": FINAL_ANSWER_NUDGE})
            calls: list[ToolCall] = []
            text: list[str] = []
            done: Done | None = None
            # Think only on a turn that answers from tool results (rounds > 0); the tool
            # decision and plain replies keep the provider's default (fast).
            think = True if self.think_after_tools and rounds else None
            stream = self.provider.stream_chat(
                msgs,
                cancel=ctx.cancel,
                tools=None if last else schemas,
                think=think,
                context=self.context,
            )
            gate = self._gate(msgs)
            if gate is not None:
                stream = self._gated(stream, gate)
            if self._claims_on():
                stream = self._claim_filtered(stream)
            # Hold back anything that could be a tool call written as text.
            scan = ToolTextScanner(names)
            async for ev in stream:
                if isinstance(ev, TextDelta):
                    text.append(ev.text)
                    out = scan.feed(ev.text)
                    if out:
                        if separate and not out[0].isspace():
                            yield TextDelta(" ")
                        separate = False
                        shown.append(out)
                        yield TextDelta(out)
                elif isinstance(ev, ToolCall):
                    calls.append(ev)
                elif isinstance(ev, Error):
                    yield ev
                    return
                elif isinstance(ev, Done):
                    done = ev
            # A tool call written as text comes before the grounding guards: the guard may
            # have stopped the stream on it (gate.raw has everything the model wrote).
            stopped = gate is not None and gate.failed is not None
            wrote = "".join(gate.raw) if stopped and gate is not None else scan.text
            if (
                not calls
                and (stopped or (scan.pending and done is not None))
                and is_tool_text(wrote, names)
            ):
                if done is not None:
                    usage = _sum(usage, done.usage)
                if not tool_text_reprompted:
                    tool_text_reprompted = self.tool_text_reprompted = True
                    msgs.append({"role": "assistant", "content": wrote})
                    msgs.append({"role": "system", "content": TOOL_TEXT_REPROMPT})
                    separate = bool(scan.shown.strip())
                    continue
                self.tool_text_failed = self._fixed_end = True
                yield TextDelta((" " if "".join(shown).strip() else "") + TOOL_TEXT_FAILED)
                model = done.model if done is not None else self.provider.model
                yield Done(usage=usage, stop_reason="end_turn", model=model, content=[])
                return
            if scan.pending and done is not None:
                held = scan.pending
                if held.strip():  # not a tool call after all
                    if separate and not held[0].isspace():
                        yield TextDelta(" ")
                    separate = False
                    shown.append(held)
                    yield TextDelta(held)
            if gate is not None and gate.failed:
                regen = self._regenerate_personal if gate.personal else self._regenerate
                async for out in regen(msgs, gate, usage, ctx):
                    yield out
                return
            if done is None:  # cancelled
                return
            usage = _sum(usage, done.usage)
            said = "".join(text)
            if not calls and not said.strip() and not "".join(shown).strip():
                if not tool_text_reprompted:
                    tool_text_reprompted = self.tool_text_reprompted = True
                    msgs.append({"role": "system", "content": NO_SUCH_TOOL_REPROMPT})
                    continue
                self.tool_text_failed = self._fixed_end = True
                yield TextDelta(NO_SUCH_TOOL_FAILED)
                yield Done(usage=usage, stop_reason="end_turn", model=done.model, content=[])
                return
            if not calls and not reprompted and not acted and BROKEN_PROMISE.search(said):
                reprompted = separate = True
                msgs.append({"role": "assistant", "content": said})
                msgs.append({"role": "system", "content": REPROMPT})
                continue
            if not calls or last or self.executor is None:
                stop = done.stop_reason if done.stop_reason != "tool_use" else "end_turn"
                # Personal question, nothing left after markup: the fixed line (ADR-0010).
                if self.personal_stats.active and not _strip_markup("".join(shown)):
                    self.personal_stats.fallback = True
                    yield TextDelta(PERSONAL_FALLBACK)
                yield Done(
                    usage=usage,
                    stop_reason=stop,
                    model=done.model,
                    content=done.content,
                    detail=done.detail,
                    tokens_per_s=done.tokens_per_s,
                    done_reason=done.done_reason,
                )
                return
            rounds += 1
            msgs.append(
                {
                    "role": "assistant",
                    "content": "".join(text),
                    "tool_calls": [
                        {"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls
                    ],
                }
            )
            declined: str | None = None
            untrusted_now = False
            for call in calls:
                yield ToolStarted(
                    call.id, call.name, self.executor.describe(call.name, call.arguments)
                )
                out = await self.executor.execute(call.name, call.arguments, ctx)
                r = out.result
                # Untrusted text is wrapped even in an error (an MCP server's error text
                # is the server's, and may quote a file).
                content = (
                    wrap_untrusted(r.content, r.source_url or call.name, self.max_chars)
                    if r.untrusted
                    else r.content
                )
                msgs.append(self._tool_message(call, content))
                untrusted_now = untrusted_now or r.untrusted
                if call.name in GROUNDED_TOOLS:
                    self._evidence.append(r.content)
                if not r.error:
                    self.found += [(call.name, s) for s in r.sources]
                    # an L2 action ran, or a memory was saved or forgotten
                    acted = acted or out.decision == "approved" or call.name in ACTION_TOOLS
                yield ToolFinished(
                    call.id, call.name, out.decision, r.summary, r.error, out.duration_ms
                )
                if out.decision in NOT_DONE:
                    declined = declined or out.decision
            if untrusted_now and not untrusted_noted:
                untrusted_noted = self._web_turn = True
                msgs.append({"role": "system", "content": UNTRUSTED_NOTE})
            if declined:
                self._fixed_end = True
                yield TextDelta((" " if "".join(text).strip() else "") + NOT_DONE[declined])
                yield Done(usage=usage, stop_reason="end_turn", model=done.model, content=[])
                return

    @property
    def sources(self) -> list[Source]:
        return pick_sources(self.found)
