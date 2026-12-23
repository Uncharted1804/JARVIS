"""Phase 3a.1: needs-data reads, recency sorting, page dates (no network)."""

from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from jarvis.tools.base import TurnContext
from jarvis.tools.intent import has_figure, is_recent, needs_data
from jarvis.tools.web import Page, WebSearchTool, recency_sort

from .test_tools import FakeReader, FakeSearch

TODAY = dt.date(2026, 12, 23)

# ---- classifiers -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "intent"),
    [
        ("Pune weather January", "weather"),
        ("temperature in Delhi today", "weather"),
        ("USD to INR exchange rate", "price"),
        ("bitcoin price", "price"),
        ("how much is the PS5 Pro in India", "price"),
        ("India vs Australia score", "score"),
        ("when does the Rajdhani leave Mumbai", "time"),
        ("next SpaceX launch date", "time"),
        ("how many moons does Saturn have", "count"),
        ("Dune 3 leaks", None),
        ("latest iPhone model", None),
        ("OpenAI CEO", None),
    ],
)
def test_needs_data(query: str, intent: str | None) -> None:
    assert needs_data(query) == intent


@pytest.mark.parametrize(
    ("text", "intent", "found"),
    [
        ("Average highs of 29°C and lows of 12 °C in January.", "weather", True),
        ("Highs around 84 F with clear skies.", "weather", True),
        ("Pune in January 2026: dry and pleasant.", "weather", False),
        ("Bitcoin trades at $94,210 today.", "price", True),
        ("1 USD = 84.2 INR", "price", True),
        ("Gold rates rise in 2026 as demand grows", "price", False),
        ("India won by 6 wickets", "score", True),
        ("Arsenal beat Spurs 2-1", "score", True),
        ("A thrilling match in Pune", "score", False),
        ("Departs at 16:55 from CSMT", "time", True),
        ("Launch set for 28 December", "time", False),  # a date isn't a clock time
        ("Deccan Queen, Pune Intercity cancelled till July 17", "time", False),
        ("leaves at 7.15 am", "time", True),
        ("The 12124 departs PUNE JN at 07:15.", "time", True),
        ("doors open at 7 pm", "time", True),
        ("Launch coming soon", "time", False),
    ],
)
def test_has_figure(text: str, intent: str, found: bool) -> None:
    assert has_figure(text, intent) is found


@pytest.mark.parametrize(
    ("query", "recent"),
    [
        ("latest F1 race winner", True),
        ("most recent Champions League winner", True),
        ("newest Python release", True),
        ("big tech news this week", True),
        ("who won the IPL final", True),
        ("India cricket score", True),
        ("who won the 2011 World Cup", False),
        ("Pune weather January", False),
        ("Dune 3 leaks", False),
    ],
)
def test_is_recent(query: str, recent: bool) -> None:
    assert is_recent(query) is recent


# ---- recency sorting ---------------------------------------------------------------------


def _row(n: int, date: str = "") -> dict[str, str]:
    return {"title": f"R{n}", "url": f"https://s{n}.test/{n}", "snippet": "", "date": date}


def test_recency_sort_newest_first_and_drops_stale_when_two_fresh() -> None:
    rows = [
        _row(1, "2026-11-01"),  # 52 days old
        _row(2),  # undated web result
        _row(3, "2026-12-20"),
        _row(4, "2026-12-01"),
        _row(5, "2026-12-22"),
    ]
    out = [r["title"] for r in recency_sort(rows, TODAY, 30)]
    assert out == ["R5", "R3", "R4", "R2"]  # R1 dropped: 3 newer ones exist


def test_recency_sort_keeps_stale_when_fewer_than_two_fresh() -> None:
    rows = [_row(1, "2026-10-01"), _row(2, "2026-12-21"), _row(3, "2026-11-02")]
    out = [r["title"] for r in recency_sort(rows, TODAY, 30)]
    assert out == ["R2", "R3", "R1"]


class PartsSearch(FakeSearch):
    """A provider with search_parts, recording whether recency was asked for."""

    def __init__(self, rows) -> None:
        super().__init__(rows)
        self.recent: list[bool] = []

    async def search_parts(self, query: str, max_results: int, *, recent: bool = False):
        self.queries.append(query)
        self.recent.append(recent)
        yield 0, self.rows[:max_results]


async def test_recent_query_asks_for_recent_news_and_sorts_newest_first() -> None:
    rows = [_row(1, "2026-11-30"), _row(2, "2026-12-07"), _row(3, "2026-12-21")]
    rows[0]["source"], rows[1]["source"], rows[2]["source"] = "Old", "Mid", "New"
    search = PartsSearch(rows)
    tool = WebSearchTool(search, today=lambda: TODAY)
    r = await tool.run(tool.params(query="latest F1 race winner"), TurnContext("s"))
    assert search.recent == [True]
    assert "Newest first." in r.content
    first, second = r.content.index("[1] New, 2026-12-21"), r.content.index("[2] Mid, 2026-12-07")
    assert first < second and "[3] Old, 2026-11-30" in r.content  # 23 days: still fresh


async def test_recent_query_with_nothing_fresh_says_so() -> None:
    tool = WebSearchTool(PartsSearch([_row(1, "2026-09-01"), _row(2)]), today=lambda: TODAY)
    r = await tool.run(tool.params(query="latest Champions League winner"), TurnContext("s"))
    assert "None of these is dated within the last 30 days." in r.content


async def test_plain_query_is_not_recent() -> None:
    search = PartsSearch([_row(1)])
    tool = WebSearchTool(search)
    await tool.run(tool.params(query="Dune 3 leaks"), TurnContext("s"))
    assert search.recent == [False]


class DatedReader(FakeReader):
    async def read(self, url: str):
        p = await super().read(url)
        return Page(p.title, p.url, p.text, p.site, "2026-12-18")


async def test_read_page_date_is_shown_when_the_result_has_none() -> None:
    tool = WebSearchTool(
        FakeSearch([_row(1)]), reader=DatedReader({"https://s1.test/1": "Body."}), read_pages=1
    )
    r = await tool.run(tool.params(query="q"), TurnContext("s"))
    assert "[1] Site 1, 2026-12-18: Title of 1" in r.content


# ---- needs-data extra reads --------------------------------------------------------------


def _weather_rows(n: int, hosts: dict[int, str] | None = None) -> list[dict[str, str]]:
    hosts = hosts or {}
    return [
        {
            "title": f"R{i}",
            "url": f"https://{hosts.get(i, f's{i}.test')}/{i}",
            "snippet": "Pune in January: pleasant.",
        }
        for i in range(1, n + 1)
    ]


async def test_needs_data_reads_more_pages_when_no_figure_and_prefers_data_domains() -> None:
    rows = _weather_rows(5, {5: "www.timeanddate.com"})
    reader = FakeReader(
        {
            "https://s1.test/1": "Pune is lovely in winter.",
            "https://s2.test/2": "Plan your trip to Pune.",
            "https://s3.test/3": "Pune travel guide.",
            "https://s4.test/4": "More Pune.",
            "https://www.timeanddate.com/5": "January: highs of 29 °C, lows of 12 °C.",
        }
    )
    # Reads of results 3-5 in the first pass are slow, so they are cancelled once two
    # pages are in; the extra reads then try timeanddate first.
    reader.pages["https://s3.test/3"] = (0.2, "Pune travel guide.")
    reader.pages["https://s4.test/4"] = (0.2, "More Pune.")
    slow5 = (0.2, "January: highs of 29 °C, lows of 12 °C.")
    reader.pages["https://www.timeanddate.com/5"] = slow5
    tool = WebSearchTool(
        FakeSearch(rows),
        reader=reader,
        read_pages=2,
        extra_reads=1,
        data_domains={"weather": ["timeanddate.com"]},
    )
    r = await tool.run(tool.params(query="Pune weather January"), TurnContext("s"))
    assert r.summary == "Searched: Pune weather January (read 3 pages)"
    assert "29 °C" in r.content
    assert r.content.index("29 °C") < r.content.index("lovely")  # the figure's page first
    assert r.timing["extra_reads"] == 1
    assert "gives the figure" not in r.content


async def test_needs_data_with_the_figure_in_a_snippet_reads_nothing_more() -> None:
    rows = _weather_rows(3)
    rows[2]["snippet"] = "Highs of 29°C in January."
    reader = FakeReader({u["url"]: "Words." for u in rows})
    tool = WebSearchTool(FakeSearch(rows), reader=reader, read_pages=2)
    r = await tool.run(tool.params(query="Pune weather January"), TurnContext("s"))
    assert "extra_reads" not in r.timing and r.summary.endswith("(read 2 pages)")


async def test_needs_data_still_missing_says_so() -> None:
    rows = _weather_rows(4)
    reader = FakeReader({u["url"]: "No numbers here." for u in rows})
    tool = WebSearchTool(FakeSearch(rows), reader=reader, read_pages=2)
    r = await tool.run(tool.params(query="Pune weather January"), TurnContext("s"))
    assert "None of these gives the figure asked for." in r.content
    assert r.summary.endswith("(read 4 pages)")


async def test_not_a_needs_data_query_reads_no_more() -> None:
    rows = _weather_rows(4)
    reader = FakeReader({u["url"]: "No numbers here." for u in rows})
    tool = WebSearchTool(FakeSearch(rows), reader=reader, read_pages=2)
    r = await tool.run(tool.params(query="Dune 3 leaks"), TurnContext("s"))
    assert r.summary.endswith("(read 2 pages)") and "figure" not in r.content


class Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


async def test_extra_reads_stop_at_their_budget() -> None:
    rows = _weather_rows(4)
    clock = Clock()
    gate = asyncio.Event()

    class SlowExtra(FakeReader):
        async def read(self, url: str):
            if url.endswith(("/3", "/4")):
                clock.t += 10  # the extra read "takes" 10 s on the tool's clock
                gate.set()
                await asyncio.sleep(30)
            return await super().read(url)

    reader = SlowExtra({u["url"]: "No numbers." for u in rows})
    tool = WebSearchTool(FakeSearch(rows), reader=reader, read_pages=2, clock=clock)
    r = await asyncio.wait_for(
        tool.run(tool.params(query="Pune weather January"), TurnContext("s")), 5
    )
    assert gate.is_set()
    assert r.summary.endswith("(read 2 pages)")  # the slow extra reads were cut off
    assert "None of these gives the figure asked for." in r.content


async def test_extra_reads_skipped_when_the_step_cap_is_spent() -> None:
    rows = _weather_rows(4)
    clock = Clock()

    class SlowSearch(FakeSearch):
        async def search(self, query: str, max_results: int):
            clock.t += 8.0  # the search used the whole 8 s cap
            return await super().search(query, max_results)

    reader = FakeReader({u["url"]: "No numbers." for u in rows})
    tool = WebSearchTool(SlowSearch(rows), reader=reader, read_pages=2, clock=clock)
    r = await tool.run(tool.params(query="Pune weather January"), TurnContext("s"))
    assert "extra_reads" not in r.timing and r.summary.endswith("(read 2 pages)")
    assert "None of these gives the figure asked for." in r.content


class SiteSearch(FakeSearch):
    """A provider whose site-limited search returns a data-rich page."""

    def __init__(self, rows, site_rows) -> None:
        super().__init__(rows)
        self.site_rows = site_rows
        self.site_calls: list[tuple[str, tuple[str, ...]]] = []

    async def search_sites(self, query, domains, max_results):
        self.site_calls.append((query, tuple(domains)))
        return self.site_rows


async def test_the_site_search_supplies_the_figure_when_the_main_one_lacks_it() -> None:
    rows = _weather_rows(2)
    xe = {"title": "USD to INR", "url": "https://www.xe.com/usd-inr", "snippet": "Convert"}
    reader = FakeReader(
        {
            "https://s1.test/1": "Rupee news.",
            "https://s2.test/2": "Dollar news.",
            "https://www.xe.com/usd-inr": "1.00 USD = 92.86 INR",
        }
    )
    search = SiteSearch(rows, [xe])
    tool = WebSearchTool(
        search, reader=reader, read_pages=2, data_domains={"price": ["xe.com", "x-rates.com"]}
    )
    r = await tool.run(tool.params(query="USD to INR exchange rate"), TurnContext("s"))
    assert search.site_calls == [("USD to INR exchange rate", ("xe.com", "x-rates.com"))]
    assert "92.86 INR" in r.content and r.content.index("92.86") < r.content.index("Rupee news")
    assert "gives the figure" not in r.content
    assert "https://www.xe.com/usd-inr" in [s.url for s in r.sources]


async def test_the_site_search_is_unused_when_the_figure_is_already_there() -> None:
    rows = _weather_rows(2)
    xe = {"title": "USD to INR", "url": "https://www.xe.com/usd-inr", "snippet": "Convert"}
    reader = FakeReader({"https://s1.test/1": "1 USD = 92.86 INR today.", "https://s2.test/2": "x"})
    search = SiteSearch(rows, [xe])
    tool = WebSearchTool(search, reader=reader, read_pages=2, data_domains={"price": ["xe.com"]})
    r = await tool.run(tool.params(query="USD to INR exchange rate"), TurnContext("s"))
    assert "xe.com" not in r.content and "xe.com/usd-inr" not in reader.asked


def test_subject_words_drop_the_generic_ones() -> None:
    from jarvis.tools.intent import subject_words

    assert subject_words("What's the price of Ethereum right now?") == ("ethereum",)
    assert subject_words("latest India vs Australia cricket match score") == (
        "india",
        "australia",
        "cricket",
    )


def test_a_figure_counts_only_near_a_subject_word() -> None:
    from jarvis.tools.intent import has_figure

    far = "Ethereum channels ranked. " + "x " * 300 + "Bitcoin is at $94,210."
    assert has_figure(far, "price") and not has_figure(far, "price", ("ethereum",))
    assert has_figure("Ethereum trades at $3,120 today.", "price", ("ethereum",))
    # "/" and "per" no longer make a price
    assert not has_figure("Open 24/7, 5 per cent off.", "price")


async def test_site_results_about_something_else_are_dropped() -> None:
    rows = [{"title": "PS5 Pro review", "url": "https://s1.test/1", "snippet": "A console."}]
    cmc = {"title": "BTC to INR", "url": "https://coinmarketcap.com/btc-inr", "snippet": ""}
    reader = FakeReader(
        {"https://s1.test/1": "A console.", "https://coinmarketcap.com/btc-inr": "₹8,000,000"}
    )
    search = SiteSearch(rows, [cmc])
    tool = WebSearchTool(
        search, reader=reader, read_pages=2, data_domains={"price": ["coinmarketcap.com"]}
    )
    r = await tool.run(tool.params(query="PlayStation 5 Pro price in India"), TurnContext("s"))
    assert "coinmarketcap" not in r.content and "gives the figure" in r.content


async def test_unread_site_results_dont_push_the_main_results_out() -> None:
    rows = [
        {"title": f"Pune news {i}", "url": f"https://s{i}.test/{i}", "snippet": "Pune today."}
        for i in range(1, 6)
    ]
    site = [
        {"title": f"Pune forecast {i}", "url": f"https://www.accuweather.com/{i}", "snippet": ""}
        for i in range(1, 4)
    ]
    reader = FakeReader({})  # nothing readable
    tool = WebSearchTool(
        SiteSearch(rows, site),
        reader=reader,
        read_pages=2,
        data_domains={"weather": ["accuweather.com"]},
    )
    r = await tool.run(tool.params(query="weather in Pune this month"), TurnContext("s"))
    assert "accuweather" not in r.content
    assert all(f"Pune news {i}" in r.content for i in range(1, 6))
