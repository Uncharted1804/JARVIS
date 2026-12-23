"""Opt-in live tests for the web tools (real internet). Run with:
$env:JARVIS_LIVE_TESTS = "1"; uv run pytest -m live backend/tests/test_tools_live.py -s
"""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from jarvis.brain.agent import Agent, ToolFinished, ToolStarted
from jarvis.brain.ollama_provider import OllamaProvider
from jarvis.brain.provider import Done, TextDelta
from jarvis.config import Settings
from jarvis.tools.base import TurnContext
from jarvis.tools.executor import ToolExecutor
from jarvis.tools.factory import build_tools
from jarvis.tools.permissions import PermissionEngine
from jarvis.tools.registry import ToolRegistry
from jarvis.tools.web import DdgsSearch, WebFetchTool, WebSearchTool

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("JARVIS_LIVE_TESTS") != "1",
        reason="live test; set JARVIS_LIVE_TESTS=1 to run",
    ),
]


async def test_live_web_search() -> None:
    tool = WebSearchTool(DdgsSearch())
    t0 = time.monotonic()
    r = await tool.run(tool.params(query="Python programming language"), TurnContext("live"))
    print(f"\nsearch: {time.monotonic() - t0:.1f} s, {len(r.sources)} results, error={r.error}")
    assert not r.error, r.content
    assert r.untrusted and r.sources and all(s.url.startswith("http") for s in r.sources)


async def test_live_web_fetch_and_ssrf() -> None:
    tool = WebFetchTool()
    t0 = time.monotonic()
    # Wikipedia, Reuters and AP refuse the generic "JARVIS/0.1" User-Agent (403/401).
    r = await tool.run(tool.params(url="https://www.python.org/downloads/"), TurnContext("l"))
    print(f"\nfetch: {time.monotonic() - t0:.1f} s, {len(r.content)} chars, title {r.sources}")
    assert not r.error, r.content
    assert "Python" in r.content and r.untrusted
    for url in ("http://169.254.169.254/latest/meta-data/", "http://localhost:8765/health"):
        bad = await tool.run(tool.params(url=url), TurnContext("l"))
        assert bad.error and "can't read that URL" in bad.content


async def test_live_ollama_searches_for_current_news() -> None:
    s = Settings()
    p = OllamaProvider(
        model=s.llm.model,
        system_prompt=s.load_system_prompt(),
        examples=s.load_persona_examples(),
        num_ctx=s.llm.num_ctx,
    )
    ex = ToolExecutor(ToolRegistry(build_tools(s.tools)), PermissionEngine(), None)
    agent = Agent(p, ex, max_rounds=s.tools.max_rounds, max_chars=s.tools.web.max_chars)
    t0 = time.monotonic()
    tools, text = [], []
    done = None
    async for ev in agent.run(
        [{"role": "user", "content": "What's the latest stable version of Python?"}],
        TurnContext("live", cancel=asyncio.Event()),
    ):
        if isinstance(ev, ToolStarted):
            tools.append(ev.name)
        elif isinstance(ev, ToolFinished):
            print(f"  {ev.name}: {ev.decision} {ev.summary} ({ev.duration_ms} ms)")
        elif isinstance(ev, TextDelta):
            text.append(ev.text)
        elif isinstance(ev, Done):
            done = ev
    answer = "".join(text)
    print(f"\ntools {tools}, {time.monotonic() - t0:.1f} s: {answer!r}")
    assert done is not None and "web_search" in tools and answer
