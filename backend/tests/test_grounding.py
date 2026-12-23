"""The grounding guard: claims checked against the web results before they're released."""

from __future__ import annotations

import json
from typing import ClassVar

from pydantic import BaseModel

from jarvis.brain.agent import COULDNT_CONFIRM, COULDNT_CONFIRM_REST, Agent, GroundingStats
from jarvis.brain.grounding import Evidence, SentenceSplitter, unsupported
from jarvis.brain.provider import Done, TextDelta, ToolCall, Usage
from jarvis.tools.base import Level, ToolResult, TurnContext
from jarvis.tools.web import GetTimeTool
from tests.conftest import FakeProvider, new_session, recv_until, ws_connect
from tests.test_tools import _executor

BITCOIN = """[1] CoinDesk, 2026-12-03: Bitcoin slides 22% in a month
    https://www.coindesk.com/markets/btc
    Snippet: Bitcoin traded at $60,784 on Dec 3, down 22% over 30 days.
[2] Reuters, 2026-12-06: Crypto fears push bitcoin toward $42k
    https://www.reuters.com/crypto
    Snippet: Fears of AI-driven attacks pushed bitcoin below $42,000 on 6 December."""

UCL = """[1] UEFA.com, 2026-05-30: Paris Saint-Germain win the Champions League final
    https://www.uefa.com/final
    Page text: PSG beat Inter 2-1 in Budapest to retain the trophy."""

PYTHON = """[1] Python.org, 2026-12-08: Python 3.15.3 is now available
    https://www.python.org/downloads/release/python-3153/
    Snippet: Python 3.15.3 is the third maintenance release of 3.15."""

CLOCK = "Friday 18 December 2026, 14:03, IST (UTC+05:30)"


# ---- the check ----------------------------------------------------------------------------


def test_invented_price_is_unsupported() -> None:
    ev = Evidence(BITCOIN, "What's the price of Bitcoin right now?", CLOCK)
    assert unsupported("Bitcoin is trading at about $45,600 right now.", ev) == ["$45,600"]
    assert unsupported("CoinDesk had it at $60,784 on December 3rd, down 22%.", ev) == []


def test_last_years_winner_is_unsupported() -> None:
    ev = Evidence(UCL, "Who won the most recent Champions League final?", CLOCK)
    bad = unsupported("The last final saw Real Madrid beat Arsenal 2-0 in 2026.", ev)
    assert {"Real", "Madrid", "Arsenal", "2-0"} <= set(bad)
    assert unsupported("It was Paris Saint-Germain, who beat Inter 2-1 in Budapest.", ev) == []


def test_version_from_memory_is_unsupported() -> None:
    ev = Evidence(PYTHON, "What's the latest stable version of Python?", CLOCK)
    assert unsupported("The latest stable version is Python 3.11.", ev) == ["3.11"]
    assert unsupported("The latest stable release is Python 3.15.3, out December 8.", ev) == []


def test_normalises_currency_separators_and_dates() -> None:
    ev = Evidence(
        "Gold: ₹1,27,740 per 10 grams. Bitcoin near $45k on 2026-12-06. Rain on Dec 9.", CLOCK
    )
    for ok in [
        "Gold is ₹127,740 for 10 grams.",
        "Bitcoin was near $45,000 on December 6th.",
        "It rained on 9 December.",
        "Today is Friday, 18 December 2026.",
    ]:
        assert unsupported(ok, ev) == [], ok
    assert unsupported("It rained on December 10.", ev) == ["December 10"]


def test_sentence_starts_common_words_and_hosts_are_not_flagged() -> None:
    ev = Evidence("[1] theguardian.com: Max Verstappen wins\n    https://www.theguardian.com/f1")
    assert unsupported("Sources say Verstappen won, per The Guardian.", ev) == []
    assert unsupported("Note: I'd say Verstappen won. However, check it.", ev) == []
    assert unsupported("It's said Hamilton won.", ev) == ["Hamilton"]


def test_sentence_splitter_waits_for_whole_sentences() -> None:
    sp = SentenceSplitter()
    out: list[str] = []
    for chunk in ["Python 3.", "15 is out. It came", " out on Dec. 8! Next"]:
        out += sp.feed(chunk)
    assert out == ["Python 3.15 is out.", " It came out on Dec. 8!"]
    assert sp.flush() == " Next"


# ---- in the agent -------------------------------------------------------------------------


class _Q(BaseModel):
    query: str


class FixedSearch:
    """web_search that returns fixed result text."""

    name: ClassVar[str] = "web_search"
    description: ClassVar[str] = "Search."
    params: ClassVar[type[BaseModel]] = _Q
    level: ClassVar[Level] = Level.L1
    network: ClassVar[str] = "web"
    data_sent: ClassVar[str] = "the query"
    timeout_s = 1.0

    def __init__(self, text: str) -> None:
        self.text = text

    def describe(self, args: _Q) -> str:
        return f"Searching the web: {args.query}"

    async def run(self, args: _Q, ctx: TurnContext) -> ToolResult:
        return ToolResult(content=self.text, untrusted=True, summary=f"Searched: {args.query}")


def _done(reason: str = "end_turn") -> Done:
    return Done(usage=Usage(10, 5), stop_reason=reason, model="qwen3:8b")


def _search_round() -> list:
    return [ToolCall("c1", "web_search", {"query": "q"}), _done("tool_use")]


async def _ask(p: FakeProvider, results: str, prompt: str, guard: bool = True):
    agent = Agent(p, _executor(FixedSearch(results), GetTimeTool()), grounding_guard=guard)
    evs = [ev async for ev in agent.run([{"role": "user", "content": prompt}], TurnContext("s"))]
    text = "".join(e.text for e in evs if isinstance(e, TextDelta))
    return agent, evs, text


def _deltas(*parts: str) -> list:
    return [TextDelta(x) for x in parts]


async def test_grounded_answer_streams_unchanged() -> None:
    answer = ["CoinDesk had Bitcoin at ", "$60,784 on Dec 3.", " It's down 22% in a month."]
    p = FakeProvider(rounds=[_search_round(), [*_deltas(*answer), _done()]])
    agent, evs, text = await _ask(p, BITCOIN, "Bitcoin price?")
    assert text == "".join(answer)
    # Released in whole sentences, never a partial one; the first is held until the
    # answer has 8 content words (the thin-answer check), and each is then checked for an
    # action claim (Phase 5a.1).
    assert [e.text for e in evs if isinstance(e, TextDelta)] == [
        "CoinDesk had Bitcoin at $60,784 on Dec 3. ",
        "It's down 22% in a month.",
    ]
    g = agent.grounding
    assert g.active and not g.triggered and not g.retry and g.dropped == 0
    assert len(p.calls) == 2


async def test_unsupported_claim_is_never_shown_and_the_answer_is_redone() -> None:
    p = FakeProvider(
        rounds=[
            _search_round(),
            [*_deltas("Bitcoin is at ", "$45,600 right now.", " Markets are jittery."), _done()],
            [*_deltas("I couldn't confirm today's price; CoinDesk had $60,784 on Dec 3."), _done()],
        ]
    )
    agent, evs, text = await _ask(p, BITCOIN, "What's the price of Bitcoin right now?")
    assert "45,600" not in text
    assert text == "I couldn't confirm today's price; CoinDesk had $60,784 on Dec 3."
    retry_msgs = p.calls[2]
    assert retry_msgs[-1]["role"] == "system"
    assert "These are not in the results: $45,600." in retry_msgs[-1]["content"]
    assert p.tools_seen[2] is None and p.think_seen[2] is None  # answer only, no thinking
    g = agent.grounding
    assert g.triggered and g.retry and g.dropped == 0
    assert evs[-1].content == []  # the session stores the released text


async def test_a_good_first_sentence_streams_and_the_retry_continues_after_it() -> None:
    p = FakeProvider(
        rounds=[
            _search_round(),
            [*_deltas("PSG won the final.", " They beat Real Madrid 3-0."), _done()],
            [*_deltas("PSG won the final.", " They beat Inter 2-1 in Budapest."), _done()],
        ]
    )
    agent, _evs, text = await _ask(p, UCL, "Who won the most recent Champions League final?")
    # no repeat; 7 content words, so where and when it's from is added
    assert (
        text
        == "PSG won the final. They beat Inter 2-1 in Budapest. That's from UEFA.com on 30 May."
    )
    note = p.calls[2][-1]["content"]
    assert "Madrid" in note and "3-0" in note
    assert 'You\'ve already said: "PSG won the final."' in note
    assert agent.grounding.dropped == 0


async def test_a_lowercase_continuation_is_capitalised() -> None:
    p = FakeProvider(
        rounds=[
            _search_round(),
            [*_deltas("PSG won the final.", " They beat Real Madrid 3-0."), _done()],
            [*_deltas("they beat Inter 2-1 in Budapest."), _done()],
        ]
    )
    _, _, text = await _ask(p, UCL, "Who won the most recent Champions League final?")
    assert text.startswith("PSG won the final. They beat Inter 2-1 in Budapest.")


async def test_second_failure_drops_the_sentence_and_says_so() -> None:
    p = FakeProvider(
        rounds=[
            _search_round(),
            [*_deltas("The latest is Python 3.11."), _done()],
            [*_deltas("Python 3.15.3 is out.", " Python 3.11 is still popular."), _done()],
        ]
    )
    agent, _, text = await _ask(p, PYTHON, "What's the latest stable version of Python?")
    assert (
        text
        == f"Python 3.15.3 is out. That's from Python.org on 8 December. {COULDNT_CONFIRM_REST}"
    )
    g = agent.grounding
    assert g.triggered and g.retry and g.dropped == 1


async def test_nothing_confirmed_says_so() -> None:
    p = FakeProvider(
        rounds=[
            _search_round(),
            [*_deltas("Real Madrid won in 2024."), _done()],
            [*_deltas("Real Madrid won it in 2024 against Dortmund."), _done()],
        ]
    )
    _, _, text = await _ask(p, UCL, "Who won the most recent Champions League final?")
    assert COULDNT_CONFIRM not in text  # nothing left: the thin-answer fallback instead
    assert text == (
        "The latest I found is from UEFA.com on 30 May: Paris Saint-Germain win the "
        "Champions League final. I couldn't confirm more than that."
    )


async def test_no_web_results_no_guard() -> None:
    p = FakeProvider(rounds=[[*_deltas("17 times 23 ", "is 391."), _done()]])
    agent, evs, _text = await _ask(p, BITCOIN, "What's 17 times 23?")
    # whole sentences (the action-claim guard, Phase 5a.1), text unchanged
    assert [e.text for e in evs if isinstance(e, TextDelta)] == ["17 times 23 is 391."]
    assert not agent.grounding.active


async def test_guard_off_streams_as_before() -> None:
    p = FakeProvider(rounds=[_search_round(), [*_deltas("Bitcoin is $45,600."), _done()]])
    agent, _, text = await _ask(p, BITCOIN, "Bitcoin?", guard=False)
    assert text == "Bitcoin is $45,600." and not agent.grounding.active


# ---- over the WebSocket: audit counts, never claims ---------------------------------------


def test_guard_is_audited_without_claim_text(make_client, settings) -> None:

    p = FakeProvider(
        rounds=[
            _search_round(),
            [*_deltas("Bitcoin is at $45,600 right now."), _done()],
            [*_deltas("CoinDesk had it at $60,784 on Dec 3."), _done()],
        ]
    )
    c = make_client(p, tools=[FixedSearch(BITCOIN), GetTimeTool()])
    sid = new_session(c)
    with ws_connect(c) as ws:
        for _ in range(3):
            ws.receive_json()  # hello, state, listening mode
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "Bitcoin price?"})
        msgs = recv_until(ws, lambda m: m["type"] == "chat.done")
    shown = "".join(m["text"] for m in msgs if m["type"] == "chat.delta")
    assert shown == "CoinDesk had it at $60,784 on Dec 3. That's from CoinDesk on 3 December."
    s = c.app.state.store.get(sid)
    assert s.messages[-1]["content"] == shown
    lines = [
        line
        for f in sorted(settings.audit.dir.glob("*.jsonl"))
        for line in f.read_text(encoding="utf-8").splitlines()
    ]
    rec = next(json.loads(x) for x in lines if '"tool.grounding"' in x)
    assert rec["guard_triggered"] is True and rec["retry"] is True and rec["dropped_count"] == 0
    assert "45,600" not in "\n".join(lines)


# ---- thin answers (Phase 3a.1) -------------------------------------------------------------

GOLD = """Web results for "gold". [1] to [1] were read; the rest are search snippets only.
[1] Economic Times, 2026-12-22: **Gold price today**: yellow metal steady https://et.com/x
    https://economictimes.indiatimes.com/gold
    Snippet: Gold held steady as traders waited for the Fed.
    Page text: Gold held steady on Tuesday as traders waited for the Fed.
[2] Mint, 2026-12-21: Gold demand slips
    https://www.livemint.com/gold
    Snippet: Demand slipped in December."""


async def test_the_exact_thin_gold_answer_becomes_the_source_line() -> None:
    p = FakeProvider(
        rounds=[
            _search_round(),
            [
                *_deltas(
                    "This price is based on real-time data from reliable sources.",
                    " Gold is at ₹99,999 per gram.",
                ),
                _done(),
            ],
            [
                *_deltas(
                    "This price is based on real-time data from reliable sources.",
                    " It is ₹99,999.",
                ),
                _done(),
            ],
        ]
    )
    agent, evs, text = await _ask(p, GOLD, "What's the current price of gold in India?")
    # Without the fallback this turn said exactly:
    # "This price is based on real-time data from reliable sources. I couldn't confirm the rest."
    assert agent.grounding.dropped == 1
    assert text == (
        "The latest I found is from Economic Times on 22 December: Gold price today: "
        "yellow metal steady. I couldn't confirm more than that."
    )
    assert "real-time" not in text and "https" not in text and "**" not in text
    assert agent.grounding.thin == "replaced"
    # nothing leaked first: the fallback's two sentences, each whole
    assert [e.text for e in evs if isinstance(e, TextDelta)] == [
        "The latest I found is from Economic Times on 22 December: Gold price today: "
        "yellow metal steady. ",
        "I couldn't confirm more than that.",
    ]


def test_thin_answer_counts() -> None:
    from jarvis.brain.agent import content_word_count

    assert content_word_count("This price is based on real-time data from reliable sources.") == 6
    assert (
        content_word_count(
            "The latest F1 race was won by Max Verstappen at Abu Dhabi on 7 December."
        )
        == 10
    )


async def test_a_full_answer_is_not_touched() -> None:
    answer = "Economic Times says gold held steady on Tuesday as traders waited for the Fed."
    p = FakeProvider(rounds=[_search_round(), [*_deltas(answer), _done()]])
    agent, _, text = await _ask(p, GOLD, "Gold price in India?")
    assert text == answer and agent.grounding.thin is None


async def test_not_recent_uses_best_match_and_a_fetched_page_counts() -> None:
    from jarvis.brain.agent import top_source

    fetched = "Title: About Python\nURL: https://www.python.org/about/\n\nPython is a language."
    assert top_source([fetched]) == ("python.org", "", "About Python")
    snippets_only = GOLD.replace("[1] to [1] were read; the rest are", "Search snippets")
    assert top_source([snippets_only])[0] == "Economic Times"  # top result when none read
    p = FakeProvider(rounds=[_search_round(), [*_deltas("Not sure."), _done()]])
    _, _, text = await _ask(p, GOLD, "Tell me about gold in India")
    assert text.startswith("The best match I found is from Economic Times on 22 December:")


async def test_a_declined_action_line_is_never_replaced() -> None:
    from jarvis.tools.web import OpenUrlTool

    p = FakeProvider(
        rounds=[
            _search_round(),
            [ToolCall("c2", "open_url", {"url": "https://example.com"}), _done("tool_use")],
        ]
    )

    async def deny(_req) -> bool:
        return False

    agent = Agent(
        p,
        _executor(FixedSearch(GOLD), OpenUrlTool(opener=lambda u: True)),
        grounding_guard=True,
    )
    ctx = TurnContext("s", approve=deny)
    evs = [ev async for ev in agent.run([{"role": "user", "content": "open it"}], ctx)]
    text = "".join(e.text for e in evs if isinstance(e, TextDelta))
    assert text == "Okay, I've left it." and agent.grounding.thin is None


# ---- recency date (Phase 3a.1) -------------------------------------------------------

_F1 = (
    'Web results for "latest F1 race winner". [1] to [1] were read; the rest are search '
    "snippets only. Newest first.\n"
    "[1] Sporting News, 2026-12-09: F1 2026 schedule: full race calendar\n"
    "    https://sportingnews.com/f1\n"
    "    Snippet: Every round of the season.\n"
    "[2] BBC Sport, 2026-12-07: Verstappen wins Abu Dhabi Grand Prix to end the season\n"
    "    https://bbc.com/f1\n"
    "    Snippet: Max Verstappen won the Abu Dhabi Grand Prix on Sunday.\n"
)


def _recent_agent(asked: str = "Who won the latest F1 race?"):
    from jarvis.brain.agent import Agent

    a = Agent.__new__(Agent)
    a._asked = asked
    a._evidence = [_F1]
    a.grounding = GroundingStats()
    return a


def test_a_latest_answer_without_a_date_gets_its_sources_date() -> None:
    a = _recent_agent()
    clause = a._recency_date("Max Verstappen won the Abu Dhabi Grand Prix.")
    assert clause == "That's from a BBC Sport report on 7 December." and a.grounding.dated
    # [2] (the answer's words), not the top result [1]


def test_no_date_clause_when_the_answer_has_one_or_found_nothing() -> None:
    a = _recent_agent()
    assert a._recency_date("Max Verstappen won in Abu Dhabi on 6 December.") is None
    assert a._recency_date("Verstappen won the Abu Dhabi race last week.") is None
    assert a._recency_date("I couldn't find the latest F1 race winner.") is None
    assert a._recency_date("The winner isn't mentioned in the results.") is None
    assert _recent_agent("Who won the 2021 F1 title?")._recency_date("Verstappen won.") is None


def test_the_date_clause_falls_back_to_the_top_source() -> None:
    a = _recent_agent()
    assert a._recency_date("Formula One had a big year.") == (
        "That's from a Sporting News report on 9 December."
    )


def test_the_date_clause_without_a_site_name() -> None:
    a = _recent_agent()
    a._evidence = [
        'Web results for "latest F1 race winner". Newest first.\n'
        "[1] , 2026-12-07: Verstappen wins Abu Dhabi Grand Prix\n"
        "    https://example.test/f1\n"
    ]
    assert a._recency_date("Verstappen won the Abu Dhabi Grand Prix.") == (
        "That's from a report on 7 December."
    )
