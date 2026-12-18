"""Tool-use reliability eval for the local brain (Phase 3a). Live: real Ollama, real web.

    uv run python scripts/tool_eval.py            # all 30 prompts
    uv run python scripts/tool_eval.py --only none

For each prompt it reports the tools chosen, whether that was the right decision,
invalid arguments, invented tool names, rounds, time to first token and to the final
answer, and (search) whether the answer credits a source. open_url is always denied.
Bar (PROMPT 3a): >= 90% right decisions, 0 crashes, >= 80% of search answers credit a
source, median search answer < 12 s. Needs no microphone; nothing is written to disk.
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
# Crediting = naming where it came from: a source's site name, or an attribution phrase.
# "Check another source" or "I couldn't find it" is not crediting.
ATTRIBUTION = re.compile(
    r"according to|\breport(?:s|ed|ing)\b|\bper (?!cent)|\b(?:says|said|confirmed|announced)\b",
    re.IGNORECASE,
)
NOT_FOUND = re.compile(r"couldn't find|could not find|no luck|don't have|no direct", re.I)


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
    def credits_source(self) -> bool:
        stems = set()
        for url in self.sources:
            host = (urlsplit(url).hostname or "").removeprefix("www.")
            parts = host.split(".")
            if len(parts) >= 2 and len(parts[-2]) >= 3:
                stems.add(parts[-2].lower())
        low = self.answer.lower()
        named = any(s in low for s in stems)
        if NOT_FOUND.search(self.answer) and not named:
            return False
        return named or bool(ATTRIBUTION.search(self.answer))

    @property
    def found_nothing(self) -> bool:
        return bool(NOT_FOUND.search(self.answer))


async def _deny(_req) -> bool:
    return False


async def run_one(agent_factory, row: Row) -> Row:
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
    # Rounds: distinct groups of tool calls; approximate by calls (qwen3 calls one at a time).
    row.rounds = len(row.tools)
    return row


def main() -> int:
    # Answers contain characters like the rupee sign; the Windows console default can't.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["search", "none", "url"])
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
    registry = ToolRegistry(build_tools(s.tools), s.tools.enabled)
    executor = ToolExecutor(registry, PermissionEngine(5.0), None)

    def factory() -> Agent:
        return Agent(
            provider, executor, max_rounds=s.tools.max_rounds, max_chars=s.tools.web.max_chars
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
            src = ("src" if r.credits_source else "NO-SRC") if r.kind == "search" else ""
            print(
                f"{i:2d} {mark} {r.kind:6s} {','.join(r.tools) or '-':28s} rounds {r.rounds} "
                f"first {ft}s total {r.total_s:5.1f}s {src:6s} {r.prompt}"
            )
            if r.invalid or r.invented or r.crashed:
                print(f"     invalid={r.invalid} invented={r.invented} crashed={r.crashed}")
            print(f"     -> {r.answer[:220]!r}")

    asyncio.run(go())

    n = len(rows)
    right = sum(r.correct for r in rows)
    crashes = sum(bool(r.crashed) for r in rows)
    search = [r for r in rows if r.kind == "search"]
    credited = sum(r.credits_source for r in search if "web_search" in r.tools)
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
            f"  search answers saying nothing was found: "
            f"{sum(r.found_nothing for r in search if 'web_search' in r.tools)}/{searched}\n"
            f"  search answers crediting a source: {credited}/{searched} = "
            f"{credited / searched * 100:.0f}%  (bar >= 80%)"
        )
        print(
            f"  search answer time: median {statistics.median(times):.1f} s, "
            f"range {min(times):.1f}-{max(times):.1f} s  (bar median < 12 s)"
        )
    if firsts:
        print(f"  time to first token: median {statistics.median(firsts):.1f} s")
    fetched = sum("web_fetch" in r.tools for r in search)
    print(f"  search prompts that also read a page (web_fetch): {fetched}/{len(search)}")
    rounds = [r.rounds for r in rows if r.tools]
    if rounds:
        print(
            f"  tool calls per tool-using prompt: median {statistics.median(rounds)}, "
            f"max {max(rounds)}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
