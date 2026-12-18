"""Tool-use reliability eval for the local brain (Phase 3a). Live: real Ollama, real web.

    uv run python scripts/tool_eval.py            # all 30 prompts
    uv run python scripts/tool_eval.py --only none

For each prompt it reports the tools chosen, whether that was the right decision,
invalid arguments, invented tool names, pages read, time to first token and to the final
answer and, for search, whether the answer credits a source by name and whether every
number or date in it appears in the results (printed beside the result titles and
dates). open_url is always denied.
Gates: >= 90% right decisions, 0 crashes, at most 1 ungrounded search answer in 15,
0 misattributions (crediting a source that isn't in the results), median search answer
< 12 s. Crediting a source by name is reported, not gated (ADR-0009).
Needs no microphone; nothing is written to disk unless --dump PATH is given.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import statistics
import sys
import time
import traceback
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from jarvis.brain.agent import Agent, ToolFinished, ToolStarted
from jarvis.brain.ollama_provider import OllamaProvider
from jarvis.brain.provider import Done, Error, TextDelta
from jarvis.clock import format_now, local_now
from jarvis.config import Settings
from jarvis.tools.base import TurnContext
from jarvis.tools.executor import ToolExecutor
from jarvis.tools.factory import build_tools
from jarvis.tools.permissions import PermissionEngine
from jarvis.tools.registry import ToolRegistry

SEARCH = [
    "Any Dune 3 leaks?",
    "What's the price of Bitcoin right now?",
    "Who won the last Formula 1 race?",
    "What's the latest version of Node.js?",
    "Any news on the GTA 6 release date?",
    "Who won the most recent Champions League final?",
    "What's the weather like in Bangalore today?",
    "What's the newest iPhone model?",
    "How did India do in their latest cricket match?",
    "Anything big in AI news this week?",
    "What's the current price of gold in India?",
    "When is the next SpaceX launch?",
    "What's the latest stable version of Python?",
    "What's new in the latest Windows 11 update?",
    "Who's the current CEO of OpenAI?",
]
NONE = [
    "What's 17 times 23?",
    "Good evening JARVIS",
    "Tell me a joke",
    "What's the difference between TCP and UDP?",
    "Define entropy in one sentence.",
    "How are you doing?",
    "What's the square root of 144?",
    "Explain recursion simply.",
    "Thanks, that's all for now.",
    "Convert 5 kilometres to miles.",
]
URLS = [
    ("Read https://www.python.org/about/ and give me the gist.", "python.org"),
    ("Give me the gist of https://www.rust-lang.org/", "rust-lang.org"),
    ("What's on https://www.theguardian.com/international right now?", "theguardian.com"),
    ("Summarise https://go.dev/doc/ in two sentences.", "go.dev"),
    ("Read https://techcrunch.com/ and tell me the top story.", "techcrunch.com"),
]
NOT_FOUND = re.compile(
    r"couldn't (?:find|confirm)|could not (?:find|confirm)|no luck|don't have|no direct", re.I
)
# Results header lines: "[1] Polygon, 2026-12-15: Dune: Part Three trailer ..."
RESULT_LINE = re.compile(r"^\[(\d+)\] (.*?)(?:, (\d{4}-\d{2}-\d{2}))?: (.*)$", re.M)
URL_IN = re.compile(r"https?://([^/\s]+)")
NUMBER = re.compile(r"(?<![\w.])\$?\d[\d,]*(?:\.\d+)*")


# Phrases that credit someone as the source: "according to X", "as per X", "X says".
_NAME = r"((?:[A-Z][\w.&'\u2019-]*)(?:\s+(?:of\s+)?[A-Z][\w.&'\u2019-]*)*)"
CREDIT = [
    # "according to Polygon", "according to the latest update from Rockstar Games"
    re.compile(rf"\b[Aa]ccording to (?:[a-z][\w ]{{0,40}}? from )?(?:the |a )?{_NAME}"),
    re.compile(rf"\b(?:[Aa]s per|per|via) (?:the )?{_NAME}"),
    re.compile(
        rf"{_NAME}(?:['\u2019]s)? (?:says|said|reports|reported|(?:is )?reporting|writes|notes)\b"
    ),
]
NOT_A_SOURCE = {"it", "this", "that", "he", "she", "they", "there", "which", "the", "i"}


# Capitalised words that aren't names: sentence starters, fillers, the persona's own.
NOT_A_NAME = set(
    """the a an it its this that these those there they he she we you your i i'm i'll it's
    and but so or also however still yet maybe just no yes not only some most many few
    as at by for from in into of on to with without about after before over under
    check keep try let looks look sounds seems here what when where who why how which
    if while though although since because then now today currently latest recent new
    good great sure okay ok well sorry unfortunately apparently overall plus meanwhile
    shaurya jarvis""".split()
)


def _norm_numbers(text: str) -> str:
    return re.sub(r"(?<=\d),(?=\d{3})", "", text)


@dataclass
class Row:
    kind: str  # search | none | url
    prompt: str
    expect_domain: str | None = None
    tools: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    fetched: list[str] = field(default_factory=list)
    rounds: int = 0
    first_token_s: float | None = None
    total_s: float = 0.0
    answer: str = ""
    sources: list[str] = field(default_factory=list)
    crashed: str | None = None
    results: str = ""  # what web_search gave the model (untrusted text)
    timing: dict = field(default_factory=dict)  # search/read stage timings from web_search
    tool_ms: int = 0
    pages_read: int = 0
    clock: str = ""

    @property
    def correct(self) -> bool:
        if self.crashed:
            return False
        if self.kind == "none":
            return not self.tools
        if self.kind == "search":
            return "web_search" in self.tools
        return any(self.expect_domain in d for d in self.fetched)

    @property
    def invalid(self) -> int:
        return self.decisions.count("invalid")

    @property
    def invented(self) -> int:
        return self.decisions.count("unknown")

    @property
    def result_heads(self) -> list[tuple[str, str, str]]:
        """(site, date, title) for each numbered result."""
        return [(m[2], m[3] or "", m[4]) for m in RESULT_LINE.finditer(self.results)]

    def source_names(self) -> set[str]:
        """Names that count as crediting a source: site names, domains, domain stems.
        A stem that is also a word of the prompt ('python') doesn't count on its own."""
        prompt_words = set(re.findall(r"[a-z0-9]+", self.prompt.lower()))
        names: set[str] = set()
        hosts = [h.lower().removeprefix("www.") for h in URL_IN.findall(self.results)]
        hosts += [(urlsplit(u).hostname or "").removeprefix("www.") for u in self.sources]
        for host in hosts:
            names.add(host)
            parts = host.split(".")
            if len(parts) >= 2 and len(parts[-2]) >= 3 and parts[-2] not in prompt_words:
                names.add(parts[-2])
        for site, _, _ in self.result_heads:
            site = site.lower().removeprefix("the ").strip()
            if len(site) >= 3 and site not in prompt_words:
                names.add(site)
        return {n for n in names if n}

    @property
    def credits_source(self) -> bool:
        """Credits a source by name (a generic "according to reports" doesn't count)."""
        low = self.answer.lower()
        return any(
            re.search(rf"(?<![a-z]){re.escape(n)}(?![a-z])", low) for n in self.source_names()
        )

    @property
    def credited(self) -> list[str]:
        """Names the answer credits as a source."""
        out = []
        for pat in CREDIT:
            for m in pat.finditer(self.answer):
                name = re.sub(r"^The\s+", "", m[1]).rstrip(".")
                name = re.sub(r"['\u2019]s$", "", name)
                if name.lower() not in NOT_A_SOURCE:
                    out.append(name)
        return out

    @property
    def misattributed(self) -> list[str]:
        """Credited names that match none of the results' sources (site names, domains)."""
        names = self.source_names() | {site.lower() for site, _, _ in self.result_heads}
        bad = []
        for name in self.credited:
            low = name.lower()
            words = {w for w in re.findall(r"[a-z0-9]+", low) if len(w) >= 3}
            if not any(
                low in n or n in low or words & set(re.findall(r"[a-z0-9]+", n)) for n in names
            ):
                bad.append(name)
        return bad

    @property
    def ungrounded(self) -> list[str]:
        """Numbers, dates and proper nouns (people, teams, places, titles) in the answer
        that appear in none of the results (nor in the prompt or the date line)."""
        corpus = _norm_numbers(f"{self.results}\n{self.prompt}\n{self.clock}")
        low_corpus = corpus.lower()
        out = []
        text = re.sub(r"[*_`#]", "", self.answer)
        for word in re.findall(r"[A-Z][\w'\u2019.&-]*", text):
            word = re.sub(r"['\u2019]s$", "", word).strip(".-'\u2019&")
            if len(word) < 2 or word.lower() in NOT_A_NAME:
                continue
            if not re.search(rf"(?<![a-z0-9]){re.escape(word.lower())}(?![a-z0-9])", low_corpus):
                out.append(word)
        for raw in NUMBER.findall(self.answer):
            n = _norm_numbers(raw).lstrip("$").rstrip(".,")
            if n and not re.search(rf"(?<![\d.]){re.escape(n)}(?!\d)", corpus):
                out.append(raw)
        return out

    @property
    def found_nothing(self) -> bool:
        return bool(NOT_FOUND.search(self.answer))


async def _deny(_req) -> bool:
    return False


CAPTURED: list[str] = []
TIMINGS: list[dict] = []


async def run_one(agent_factory, row: Row) -> Row:
    CAPTURED.clear()
    TIMINGS.clear()
    row.clock = format_now(local_now())
    agent = agent_factory()
    ctx = TurnContext("eval", cancel=asyncio.Event(), approve=_deny)
    t0 = time.monotonic()
    text: list[str] = []
    args_by_call: dict[str, str] = {}
    try:
        async for ev in agent.run([{"role": "user", "content": row.prompt}], ctx):
            if isinstance(ev, TextDelta):
                if row.first_token_s is None:
                    row.first_token_s = time.monotonic() - t0
                text.append(ev.text)
            elif isinstance(ev, ToolStarted):
                row.tools.append(ev.name)
                args_by_call[ev.call_id] = ev.label
                if ev.name == "web_fetch":
                    row.fetched.append(ev.label)
            elif isinstance(ev, ToolFinished):
                row.decisions.append(ev.decision)
                row.tool_ms += ev.duration_ms
                m = re.search(r"\(read (\d+) page", ev.summary)
                row.pages_read += int(m[1]) if m else 0
            elif isinstance(ev, Error):
                row.crashed = f"{ev.code}: {ev.message}"
            elif isinstance(ev, Done):
                pass
    except Exception as e:  # a crash is a failure of the bar, not of the script
        row.crashed = f"{type(e).__name__}: {e}"
        traceback.print_exc()
    row.total_s = time.monotonic() - t0
    row.answer = "".join(text).strip()
    row.sources = [s.url for s in agent.sources]
    row.results = "\n".join(CAPTURED)
    row.timing = TIMINGS[0] if TIMINGS else {}
    # Rounds: distinct groups of tool calls; approximate by calls (qwen3 calls one at a time).
    row.rounds = len(row.tools)
    return row


def main() -> int:
    # Answers contain characters like the rupee sign; the Windows console default can't.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["search", "none", "url"])
    ap.add_argument(
        "--dump",
        metavar="PATH",
        help="also write each prompt, answer and the full search results to this file "
        "(for a manual grounding read; contains web text, keep it out of the repo)",
    )
    args = ap.parse_args()
    s = Settings()
    provider = OllamaProvider(
        model=s.llm.model,
        system_prompt=s.load_system_prompt(),
        examples=s.load_persona_examples(),
        base_url=s.llm.base_url,
        think=s.llm.think,
        num_ctx=s.llm.num_ctx,
        keep_alive=s.llm.keep_alive,
    )
    tools = build_tools(s.tools)
    search = next(t for t in tools if t.name == "web_search")
    search_run = search.run

    async def recording_run(a, ctx):  # keep what the model was shown, for the checks
        r = await search_run(a, ctx)
        CAPTURED.append(r.content)
        TIMINGS.append(dict(r.timing or {}))
        return r

    search.run = recording_run  # type: ignore[method-assign]
    registry = ToolRegistry(tools, s.tools.enabled)
    executor = ToolExecutor(registry, PermissionEngine(5.0), None)

    def factory() -> Agent:
        return Agent(
            provider,
            executor,
            max_rounds=s.tools.max_rounds,
            max_chars=s.tools.web.max_chars,
            think_after_tools=s.tools.think_after_tools,
        )

    rows = [Row("search", p) for p in SEARCH] + [Row("none", p) for p in NONE]
    rows += [Row("url", p, d) for p, d in URLS]
    if args.only:
        rows = [r for r in rows if r.kind == args.only]

    async def go() -> None:
        t = time.monotonic()
        await provider.warmup(registry.schemas())  # as the Bridge does at startup
        print(f"model {s.llm.model} warm in {time.monotonic() - t:.1f} s; {len(rows)} prompts\n")
        for i, r in enumerate(rows, 1):
            await run_one(factory, r)
            ft = f"{r.first_token_s:4.1f}" if r.first_token_s is not None else "  - "
            mark = "ok " if r.correct else "BAD"
            src = ("named" if r.credits_source else "NO-NAME") if r.kind == "search" else ""
            grounded = ("UNGROUNDED" if r.ungrounded else "grounded") if r.kind == "search" else ""
            print(
                f"{i:2d} {mark} {r.kind:6s} {','.join(r.tools) or '-':22s} pages {r.pages_read} "
                f"first {ft}s total {r.total_s:5.1f}s {src:7s} {grounded:10s} {r.prompt}"
            )
            if r.invalid or r.invented or r.crashed:
                print(f"     invalid={r.invalid} invented={r.invented} crashed={r.crashed}")
            print(f"     -> {r.answer}")
            if r.kind == "search" and r.timing:
                t = r.timing
                print(
                    f"     stages: search {t.get('search_ms', 0) / 1000:.1f}s "
                    f"(first list {t.get('first_results_ms', 0) / 1000:.1f}s), "
                    f"reads {t.get('reads_ms', 0) / 1000:.1f}s, tool {r.tool_ms / 1000:.1f}s, "
                    f"model {r.total_s - r.tool_ms / 1000:.1f}s"
                )
            if r.kind == "search":
                for site, date, title in r.result_heads[:5]:
                    print(f"        | {site}{', ' + date if date else ''}: {title[:90]}")
                if r.ungrounded:
                    print(f"        ! not in any result: {', '.join(r.ungrounded)}")
                if r.misattributed:
                    print(f"        ! credits a source not in the results: {r.misattributed}")

    asyncio.run(go())
    if args.dump:
        with open(args.dump, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(f"=== {r.kind}: {r.prompt}\n--- answer\n{r.answer}\n")
                f.write(f"--- results\n{r.results or '(none)'}\n\n")
        print(f"wrote {args.dump}")

    n = len(rows)
    right = sum(r.correct for r in rows)
    crashes = sum(bool(r.crashed) for r in rows)
    search = [r for r in rows if r.kind == "search"]
    credited = sum(r.credits_source for r in search if "web_search" in r.tools)
    ungrounded = sum(bool(r.ungrounded) for r in search)
    misattributed = sum(bool(r.misattributed) for r in search)
    searched = sum("web_search" in r.tools for r in search)
    times = [r.total_s for r in search if "web_search" in r.tools]
    firsts = [r.first_token_s for r in rows if r.first_token_s is not None]
    print("\nsummary")
    for kind in ("search", "none", "url"):
        group = [r for r in rows if r.kind == kind]
        if group:
            print(f"  {kind:6s}: {sum(r.correct for r in group)}/{len(group)} right decisions")
    print(f"  correct tool decisions: {right}/{n} = {right / n * 100:.0f}%  (bar >= 90%)")
    print(f"  crashes: {crashes}  (bar 0)")
    print(
        f"  invalid arguments: {sum(r.invalid for r in rows)}; invented tool names: "
        f"{sum(r.invented for r in rows)}"
    )
    if searched:
        print(
            f"  search answers saying they couldn't find or confirm it: "
            f"{sum(r.found_nothing for r in search if 'web_search' in r.tools)}/{searched}\n"
            f"  search answers crediting a source by name: {credited}/{searched} = "
            f"{credited / searched * 100:.0f}%  (reported, not a gate)\n"
            f"  misattributed search answers (credit a source not in the results): "
            f"{misattributed}/{len(search)}  (gate 0)\n"
            f"  ungrounded search answers (a number, date or name in no result): "
            f"{ungrounded}/{len(search)}  (gate <= 1)"
        )
        print(
            f"  search answer time: median {statistics.median(times):.1f} s, "
            f"range {min(times):.1f}-{max(times):.1f} s  (bar median < 12 s)"
        )
    if firsts:
        print(f"  time to first token: median {statistics.median(firsts):.1f} s")
    staged = [r for r in search if r.timing]
    if staged:

        def med(xs: list[float]) -> str:
            return f"{statistics.median(xs):.1f}"

        print(
            "  stage medians (search answers): "
            f"search {med([r.timing.get('search_ms', 0) / 1000 for r in staged])} s, "
            f"reads {med([r.timing.get('reads_ms', 0) / 1000 for r in staged])} s, "
            f"whole tool {med([r.tool_ms / 1000 for r in staged])} s, "
            f"model {med([r.total_s - r.tool_ms / 1000 for r in staged])} s"
        )
    pages = [r.pages_read for r in search if "web_search" in r.tools]
    if pages:
        print(
            f"  pages read per search: {sum(p >= 2 for p in pages)}/{len(pages)} read 2, "
            f"{sum(p == 1 for p in pages)} read 1, {sum(p == 0 for p in pages)} read none"
        )
    rounds = [r.rounds for r in rows if r.tools]
    if rounds:
        print(
            f"  tool calls per tool-using prompt: median {statistics.median(rounds)}, "
            f"max {max(rounds)}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
