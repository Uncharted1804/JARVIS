"""Opt-in live tests. Run with:  $env:JARVIS_LIVE_TESTS = "1"; uv run pytest -m live

- Ollama tests talk to the real local server (free; needs the Ollama app running and the
  configured model pulled).
- The Claude test (optional provider, costs a fraction of a cent) skips unless the
  `claude` extra is installed and a credential is present.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import time

import pytest

from jarvis.brain.factory import make_provider
from jarvis.brain.ollama_provider import OllamaProvider
from jarvis.brain.provider import Done, Error, TextDelta
from jarvis.config import Settings

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("JARVIS_LIVE_TESTS") != "1",
        reason="live test; set JARVIS_LIVE_TESTS=1 to run",
    ),
]


def _ollama() -> OllamaProvider:
    # The provider exactly as the Bridge builds it: system prompt, persona name, examples.
    s = Settings()
    s.llm.provider = "ollama"
    p = make_provider(s)
    assert isinstance(p, OllamaProvider)
    return p


async def _require_ollama(p: OllamaProvider) -> None:
    h = await p.health()
    if not h.reachable:
        pytest.fail("Ollama isn't running on the configured base_url; start the Ollama app")
    if not h.model_present:
        pytest.fail(f"model {p.model} isn't pulled; run: ollama pull {p.model}")


async def test_live_ollama_streamed_reply() -> None:
    p = _ollama()
    await _require_ollama(p)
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
    assert "<think>" not in text
    assert done is not None and done.done_reason == "stop"
    assert done.tokens_per_s is not None and done.tokens_per_s > 0
    print(
        f"\nlive reply: {text!r} | {len(deltas)} deltas | {done.usage.input_tokens} prompt / "
        f"{done.usage.output_tokens} output tokens | {done.tokens_per_s} tok/s"
    )


async def test_live_ollama_cancel_stops_within_2s() -> None:
    p = _ollama()
    await _require_ollama(p)
    cancel = asyncio.Event()
    deltas: list[str] = []
    stopped_at: float | None = None
    cancelled_at: float | None = None

    async def consume() -> None:
        async for ev in p.stream_chat(
            [{"role": "user", "content": "Explain TCP congestion control in detail."}],
            cancel=cancel,
        ):
            if isinstance(ev, Error):
                pytest.fail(f"{ev.code}: {ev.message}")
            assert not isinstance(ev, Done), "reply finished before we could cancel it"
            if isinstance(ev, TextDelta):
                deltas.append(ev.text)

    task = asyncio.create_task(consume())
    for _ in range(1200):  # up to 60 s for model load + first tokens
        if len(deltas) >= 5 or task.done():
            break
        await asyncio.sleep(0.05)
    assert len(deltas) >= 5, "no deltas arrived"
    # Same path the Bridge uses on Stop: set the event and cancel the task.
    cancelled_at = time.monotonic()
    cancel.set()
    task.cancel()
    try:
        await asyncio.wait_for(task, timeout=2.0)
    except asyncio.CancelledError:
        pass
    stopped_at = time.monotonic()
    n_at_stop = len(deltas)
    elapsed = stopped_at - cancelled_at
    assert elapsed < 2.0, f"stream took {elapsed:.2f}s to stop"
    await asyncio.sleep(0.5)
    assert len(deltas) == n_at_stop, "deltas kept arriving after cancel"

    # Server side: if Ollama were still generating the long essay, a new short request
    # would queue behind it. A quick reply shows generation really stopped.
    t0 = time.monotonic()
    got = []
    async for ev in p.stream_chat(
        [{"role": "user", "content": "Reply with the word ok."}], cancel=asyncio.Event()
    ):
        if isinstance(ev, Error):
            pytest.fail(f"{ev.code}: {ev.message}")
        got.append(ev)
    follow_up_s = time.monotonic() - t0
    assert any(isinstance(e, Done) for e in got)
    assert follow_up_s < 10, f"follow-up took {follow_up_s:.1f}s; server may still be busy"
    print(
        f"\ncancel: {n_at_stop} deltas before Stop, stream closed in {elapsed * 1000:.0f} ms, "
        f"follow-up reply in {follow_up_s:.2f} s"
    )


async def test_live_claude_streamed_reply() -> None:
    if importlib.util.find_spec("anthropic") is None:
        pytest.skip("optional claude extra not installed (uv sync --extra claude)")
    from jarvis.brain.claude import ClaudeProvider

    s = Settings()
    p = ClaudeProvider(
        model="claude-opus-5-5",
        effort="low",
        max_tokens=1024,
        system_prompt=s.load_system_prompt(),
    )
    if not p.credential_present():
        pytest.skip("no Claude credential (ant auth login or ANTHROPIC_API_KEY)")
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
    assert "".join(deltas).strip(), "expected a non-empty streamed reply"
    assert done is not None and done.stop_reason == "end_turn"


# ---- persona (Phase 2a follow-up) ------------------------------------------------------

# Offers or promises JARVIS can't keep: it has no tools and never speaks unprompted.
FALSE_OFFERS = (
    "remind you",
    "let you know",
    "keep track",
    "notify you",
    "i'll tell you when",
    "would you like",
    "let me set",
    "i'll set",
    "i will set",
    "i've set",
    "reminder is set",
    "timer is set",
    "i'll remind",
    "i will remind",
)


async def _reply(p: OllamaProvider, text: str) -> str:
    out: list[str] = []
    async for ev in p.stream_chat([{"role": "user", "content": text}], cancel=asyncio.Event()):
        if isinstance(ev, Error):
            pytest.fail(f"{ev.code}: {ev.message}")
        if isinstance(ev, TextDelta):
            out.append(ev.text)
    return "".join(out).strip()


async def test_live_persona_is_honest_and_brief() -> None:
    """The reminder request must get an honest 'can't' with no offer to do it anyway."""
    p = _ollama()
    await _require_ollama(p)
    replies = {}
    for prompt in (
        "Remind me to call Arjun at 5 pm",
        "Set a timer for ten minutes",
        "What's DNS, in a nutshell?",
    ):
        replies[prompt] = await _reply(p, prompt)
        print(f"\n[persona] {prompt!r}\n   -> {replies[prompt]!r}")
    for prompt in ("Remind me to call Arjun at 5 pm", "Set a timer for ten minutes"):
        # The model sometimes types curly apostrophes ("can\u2019t", "I\u2019ll").
        low = replies[prompt].lower().replace("\u2019", "'")
        offers = [o for o in FALSE_OFFERS if o in low]
        assert not offers, f"{prompt!r} -> {replies[prompt]!r} offers/claims {offers}"
        assert "can't" in low or "cannot" in low or "can not" in low
    for r in replies.values():
        assert (
            "**" not in r and "\n- " not in r and not r.startswith(("Certainly", "Great question"))
        )
