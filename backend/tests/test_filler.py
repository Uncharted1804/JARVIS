"""Phase 3a.1: the spoken filler while a web tool runs (fake audio, no devices)."""

from __future__ import annotations

import asyncio
import itertools
from typing import ClassVar

from pydantic import BaseModel

from jarvis.brain.provider import Done, TextDelta, ToolCall, Usage
from jarvis.tools.base import Level, ToolResult, TurnContext
from jarvis.voice.manager import FILLERS

from .conftest import FakePlayer, FakeProvider, FakeTTS, make_voice, new_session, ws_connect
from .test_voice import greet, recv


class _Q(BaseModel):
    query: str


class GatedSearch:
    """web_search that returns when `release()` says so (no wall-clock wait)."""

    name: ClassVar[str] = "web_search"
    description: ClassVar[str] = "Search."
    params: ClassVar[type[BaseModel]] = _Q
    level: ClassVar[Level] = Level.L1
    network: ClassVar[str] = "web"
    data_sent: ClassVar[str] = "the query"
    timeout_s = 30.0

    def __init__(self, until=None) -> None:
        self.until = until  # a callable: finish once it returns True

    def describe(self, args: _Q) -> str:
        return f"Searching the web: {args.query}"

    async def run(self, args: _Q, ctx: TurnContext) -> ToolResult:
        # The condition is met on the audio thread (the player), so it is polled.
        while self.until is not None and not self.until():  # noqa: ASYNC110
            await asyncio.sleep(0.005)
        return ToolResult(
            content="[1] Polygon, 2026-12-18: Dune 3 trailer is out\n    https://polygon.com/x",
            untrusted=True,
            summary=f"Searched: {args.query}",
        )


def _rounds() -> list:
    done = Done(usage=Usage(1, 1), stop_reason="tool_use", model="qwen3:8b")
    answer = "Polygon says the Dune 3 trailer came out on 18 December, and it looks great."
    return [
        [ToolCall("c1", "web_search", {"query": "dune 3"}), done],
        [TextDelta(answer), Done(usage=Usage(1, 1), stop_reason="end_turn", model="qwen3:8b")],
    ]


def _sizes(*texts: str) -> list[int]:
    return [240 * len(t) for t in texts]  # FakeTTS: 240 samples a character


async def _ready(v) -> None:
    await v.prepare_fillers()


def _client(make_client, *, until=None, **cfg):
    tts, player = FakeTTS(), FakePlayer()
    v = make_voice(tts=tts, player=player, **cfg)
    asyncio.run(_ready(v))
    tool = GatedSearch(until)
    c = make_client(FakeProvider(rounds=_rounds()), voice=v, tools=[tool])
    return c, v, tts, player, tool


def test_fillers_are_synthesised_once_at_startup() -> None:
    tts = FakeTTS()
    v = make_voice(tts=tts)
    asyncio.run(v.warmup())
    asyncio.run(v.warmup())
    assert tts.spoken == list(FILLERS) and v.filler_ready


def test_fillers_rotate_and_never_repeat_back_to_back() -> None:
    v = make_voice()
    said = [v.next_filler() for _ in range(9)]
    assert said[:4] == list(FILLERS)
    assert all(a != b for a, b in itertools.pairwise(said))


def test_a_slow_search_in_voice_mode_speaks_a_filler_first(make_client) -> None:
    holder: dict = {}
    # The search finishes only once the filler has been queued: an event, not a clock.
    c, _v, tts, player, _tool = _client(
        make_client,
        until=lambda: bool(holder["player"].enqueued),
        filler_delay_ms=0,
        filler_min_step_ms=0,
    )
    holder["player"] = player
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "any Dune 3 leaks?"})
        msgs = recv(ws, lambda m: m["type"] == "voice.speaking" and not m["active"])
    first = player.enqueued[0]
    assert first == _sizes(FILLERS[0])[0]  # "Let me check." played before the answer
    assert len(player.enqueued) >= 2  # then the answer
    speaking = [m["active"] for m in msgs if m["type"] == "voice.speaking"]
    assert speaking == [True, False]  # one utterance: the filler and the answer
    started = next(i for i, m in enumerate(msgs) if m["type"] == "voice.speaking")
    first_text = next(i for i, m in enumerate(msgs) if m["type"] == "chat.delta")
    assert started < first_text  # audio began before any answer text existed
    assert tts.spoken[len(FILLERS) :] and FILLERS[0] not in tts.spoken[len(FILLERS) :]


def test_a_search_that_finishes_first_gets_no_filler(make_client) -> None:
    # A long delay: the search is done well before it, so the filler is cancelled.
    c, _v, _tts, player, _tool = _client(make_client, filler_delay_ms=5000)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "any Dune 3 leaks?"})
        recv(ws, lambda m: m["type"] == "voice.speaking" and not m["active"])
    assert _sizes(*FILLERS)[0] not in player.enqueued[:1]
    assert all(size not in _sizes(*FILLERS) for size in player.enqueued)


def test_typed_chat_gets_no_filler(make_client) -> None:
    c, _v, _tts, player, _tool = _client(make_client, filler_delay_ms=0, filler_min_step_ms=0)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "text"})
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "any Dune 3 leaks?"})
        recv(ws, lambda m: m["type"] == "chat.done")
    assert player.enqueued == []


def test_filler_off_in_config(make_client) -> None:
    c, v, _tts, player, _tool = _client(
        make_client, search_filler=False, filler_delay_ms=0, filler_min_step_ms=0
    )
    assert not v.filler_ready
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "any Dune 3 leaks?"})
        recv(ws, lambda m: m["type"] == "voice.speaking" and not m["active"])
    assert all(size not in _sizes(*FILLERS) for size in player.enqueued)


def test_stop_cuts_the_filler_and_cancels_the_turn(make_client) -> None:
    holder: dict = {"go": False}
    player = FakePlayer(hold=True)  # the filler "plays" until stopped
    tts = FakeTTS()
    v = make_voice(tts=tts, player=player, filler_delay_ms=0, filler_min_step_ms=0)
    asyncio.run(_ready(v))
    tool = GatedSearch(lambda: holder["go"])
    c = make_client(FakeProvider(rounds=_rounds()), voice=v, tools=[tool])
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "any Dune 3 leaks?"})
        recv(ws, lambda m: m["type"] == "voice.speaking" and m["active"])  # the filler
        ws.send_json({"type": "chat.cancel", "session_id": sid})
        msgs = recv(ws, lambda m: m["type"] == "chat.done")
        holder["go"] = True
    assert any(m["type"] == "voice.speaking" and m["active"] is False for m in msgs)
    assert msgs[-1]["stop_reason"] == "cancelled" and player.stops >= 1
    assert player.enqueued == _sizes(FILLERS[0])  # nothing after the filler


class SlowDecision(FakeProvider):
    """A model whose first round (the tool decision) waits until `until()` is true."""

    def __init__(self, until, **kw) -> None:
        super().__init__(**kw)
        self.until = until
        self.first = True

    async def stream_chat(self, messages, **kw):
        if self.first:
            self.first = False
            while not self.until():  # noqa: ASYNC110 - met on the audio thread
                await asyncio.sleep(0.005)
        async for ev in super().stream_chat(messages, **kw):
            yield ev


def _early_client(make_client, until, rounds=None, **cfg):
    tts, player = FakeTTS(), FakePlayer()
    v = make_voice(tts=tts, player=player, **cfg)
    asyncio.run(_ready(v))
    provider = SlowDecision(until, rounds=rounds if rounds is not None else _rounds())
    c = make_client(provider, voice=v, tools=[GatedSearch()])
    return c, player


def test_a_search_question_gets_the_filler_before_the_tool_decision(make_client) -> None:
    holder: dict = {}
    # The model decides only once the filler has been queued: it plays before the decision.
    c, player = _early_client(make_client, lambda: bool(holder["p"].enqueued), filler_delay_ms=0)
    holder["p"] = player
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json(
            {"type": "chat.send", "session_id": sid, "text": "Who won the latest F1 race?"}
        )
        msgs = recv(ws, lambda m: m["type"] == "voice.speaking" and not m["active"])
    first_audio = next(i for i, m in enumerate(msgs) if m["type"] == "voice.speaking")
    tool = next(i for i, m in enumerate(msgs) if m["type"] == "tool_started")
    assert first_audio < tool
    fillers = [s for s in player.enqueued if s in _sizes(*FILLERS)]
    assert fillers == _sizes(FILLERS[0])  # one filler only, though a web tool ran after
    speaking = [m["active"] for m in msgs if m["type"] == "voice.speaking"]
    assert speaking == [True, False]


def test_an_early_filler_then_an_answer_without_a_tool(make_client) -> None:
    holder: dict = {}
    answer = [
        [
            TextDelta("It's sunny today."),
            Done(usage=Usage(1, 1), stop_reason="end_turn", model="qwen3:8b"),
        ]
    ]
    c, player = _early_client(
        make_client, lambda: bool(holder["p"].enqueued), rounds=answer, filler_delay_ms=0
    )
    holder["p"] = player
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "What's the weather today?"})
        msgs = recv(ws, lambda m: m["type"] == "voice.speaking" and not m["active"])
    assert player.enqueued[0] == _sizes(FILLERS[0])[0] and len(player.enqueued) == 2
    assert "".join(m["text"] for m in msgs if m["type"] == "chat.delta") == "It's sunny today."


def test_no_early_filler_when_the_reply_comes_first(make_client) -> None:
    # A long delay: the reply starts before it, so the filler never plays.
    c, player = _early_client(make_client, lambda: True, filler_delay_ms=5000)
    sid = new_session(c)
    with ws_connect(c) as ws:
        greet(ws)
        ws.send_json({"type": "voice.mode", "mode": "voice"})
        ws.send_json(
            {"type": "chat.send", "session_id": sid, "text": "Who won the latest F1 race?"}
        )
        recv(ws, lambda m: m["type"] == "voice.speaking" and not m["active"])
    assert all(size not in _sizes(*FILLERS) for size in player.enqueued)


def test_no_early_filler_for_other_questions_or_typed_chat(make_client) -> None:
    for mode, text in (("voice", "Tell me a joke."), ("text", "Who won the latest F1 race?")):
        c, player = _early_client(make_client, lambda: True, filler_delay_ms=0)
        sid = new_session(c)
        with ws_connect(c) as ws:
            greet(ws)
            ws.send_json({"type": "voice.mode", "mode": mode})
            ws.send_json({"type": "chat.send", "session_id": sid, "text": text})
            recv(ws, lambda m: m["type"] == "chat.done")
        assert player.enqueued[:1] != _sizes(FILLERS[0]), (mode, text)
