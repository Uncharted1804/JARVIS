"""Opt-in live test against the real Claude API. Costs a fraction of a cent.

Run with:  $env:JARVIS_LIVE_TESTS = "1"; uv run pytest -m live
"""

from __future__ import annotations

import asyncio
import os

import pytest

from jarvis.brain.claude import ClaudeProvider
from jarvis.brain.provider import Done, Error, TextDelta
from jarvis.config import Settings

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("JARVIS_LIVE_TESTS") != "1",
        reason="live test; set JARVIS_LIVE_TESTS=1 to run",
    ),
]


async def test_live_streamed_reply() -> None:
    s = Settings()
    p = ClaudeProvider(
        model=s.model, effort="low", max_tokens=1024, system_prompt=s.load_system_prompt()
    )
    deltas: list[str] = []
    done: Done | None = None
    async for ev in p.stream_chat(
        [{"role": "user", "content": "Reply with the word ready."}], cancel=asyncio.Event()
    ):
        if isinstance(ev, Error):
            pytest.fail(f"{ev.code}: {ev.message}")
        if isinstance(ev, TextDelta):
            deltas.append(ev.text)
        if isinstance(ev, Done):
            done = ev
    text = "".join(deltas).strip()
    assert text, "expected a non-empty streamed reply"
    assert done is not None and done.stop_reason == "end_turn"
    assert done.usage.output_tokens > 0
    print(f"\nlive reply: {text!r} via {done.model}, usage={done.usage.as_dict()}")
