"""Web tools (ADR-0009): web_search (ddgs), web_fetch (httpx + trafilatura), plus
get_time and open_url.

Everything that comes back from the web is untrusted: the executor marks the turn as
tainted and the agent wraps it in <untrusted_content> for the model.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
import subprocess
import sys
import webbrowser
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, ClassVar, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, field_validator

from jarvis.clock import format_now, local_now
from jarvis.tools.base import Level, Source, ToolResult, TurnContext
from jarvis.tools.exfil import leaked_memory, same_url
from jarvis.tools.intent import has_figure, is_recent, mentions, needs_data, subject_words
from jarvis.tools.netguard import (
    BlockedURL,
    GuardedBackend,
    IPPolicy,
    Resolver,
    check_url,
    is_public_ip,
    system_resolver,
)
from jarvis.tools.untrusted import truncate

log = logging.getLogger(__name__)

USER_AGENT = "JARVIS/0.1"
_TEXT_TYPES = ("text/html", "text/plain", "application/xhtml+xml")


def _domain(url: str) -> str:
    host = urlsplit(url).hostname or url
    return host.removeprefix("www.")


# ---- search ------------------------------------------------------------------------------


class SearchError(Exception):
    """A search failure with a message that is safe to give the model."""


class SearchProvider(Protocol):
    name: str

    async def search(self, query: str, max_results: int) -> list[dict[str, str]]:
        """[{title, url, snippet}]; raises SearchError."""
        ...


class DdgsSearch:
    """Metasearch through the `ddgs` library (MIT). Queries go to public search engines.

    Runs ddgs's news and web searches in parallel and interleaves them: single engines
    often return nothing or only relative redirect links, and news results carry the
    publication and date the model can credit (measured: ADR-0009). Results stream out
    as each search returns, so page reads can start early.
    """

    name = "ddgs"

    def __init__(self, region: str = "us-en", timeout_s: float = 5.0, grace_s: float = 1.0) -> None:
        self.region = region
        self.timeout_s = timeout_s
        self.grace_s = grace_s

    def _query(
        self, kind: str, query: str, max_results: int, timelimit: str | None = None
    ) -> list[dict[str, str]]:
        from ddgs import DDGS
        from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

        try:
            # timelimit: "d", "w", "m" or "y" (ddgs 9.16; each news engine maps it).
            rows = getattr(DDGS(timeout=int(self.timeout_s)), kind)(
                query,
                region=self.region,
                safesearch="moderate",
                max_results=max_results,
                timelimit=timelimit,
            )
        except RatelimitException as e:
            raise SearchError("the search engines are rate-limiting us right now") from e
        except TimeoutException as e:
            raise SearchError("the search timed out") from e
        except DDGSException as e:
            if "no results" in str(e).lower():
                return []
            raise SearchError("the search failed") from e
        out = []
        for r in rows:
            url = str(r.get("href") or r.get("url") or "")
            # Engines sometimes return relative or scheme-less redirect links: drop them.
            if not url.lower().startswith(("http://", "https://")) or len(url) > 2000:
                continue
            out.append(
                {
                    "title": str(r.get("title") or ""),
                    "url": url,
                    "snippet": str(r.get("body") or ""),
                    "source": str(r.get("source") or ""),
                    "date": str(r.get("date") or "")[:10],
                }
            )
        return out

    def _search_sync(self, query: str, max_results: int) -> list[dict[str, str]]:
        return self._query("text", query, max_results)

    async def search_parts(
        self, query: str, max_results: int, *, recent: bool = False
    ) -> AsyncIterator[tuple[int, list[dict[str, str]]]]:
        """Yield (0, news) and (1, web) results as each arrives. Once one list has results,
        the other gets grace_s more; whatever isn't back by then (or by timeout_s) is
        dropped. Raises SearchError if nothing came back. `recent`: news from the last
        month only."""
        loop = asyncio.get_running_loop()
        kinds = (("news", "m" if recent else None), ("text", None))
        tasks = {
            asyncio.ensure_future(
                asyncio.to_thread(self._query, kind, query, max_results, limit)
            ): i
            for i, (kind, limit) in enumerate(kinds)
        }
        deadline = loop.time() + self.timeout_s
        errors: list[BaseException] = []
        got = False
        try:
            while tasks:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                done, _ = await asyncio.wait(
                    tasks, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    i = tasks.pop(task)
                    exc = task.exception()
                    if exc is not None:
                        errors.append(exc)
                        continue
                    if task.result():
                        if not got:
                            got = True
                            deadline = min(deadline, loop.time() + self.grace_s)
                        yield i, task.result()
            timed_out = bool(tasks)
        finally:
            for task in tasks:
                task.cancel()
        if got:
            return
        if errors and not timed_out:
            err = errors[0]
            raise err if isinstance(err, SearchError) else SearchError("the search failed")
        if timed_out:
            raise SearchError("the search timed out")

    async def search(self, query: str, max_results: int) -> list[dict[str, str]]:
        parts = dict([p async for p in self.search_parts(query, max_results)])
        return interleave([parts[i] for i in sorted(parts)], max_results)

    async def search_sites(
        self, query: str, domains: tuple[str, ...], max_results: int
    ) -> list[dict[str, str]]:
        """A web search limited to these sites (for a needs-data query); [] on failure."""
        q = f"{query} " + " OR ".join(f"site:{d}" for d in domains)
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._query, "text", q, max_results), self.timeout_s
            )
        except (SearchError, TimeoutError):
            return []


def _row_date(row: dict[str, str]) -> dt.date | None:
    try:
        return dt.date.fromisoformat((row.get("date") or "")[:10])
    except ValueError:
        return None


def recency_sort(
    rows: list[dict[str, str]], today: dt.date, days: int = 30
) -> list[dict[str, str]]:
    """Dated results newest first, then undated ones in their order. Dated results older
    than `days` are dropped when at least 2 newer ones exist."""
    dated = sorted(
        (r for r in rows if _row_date(r) is not None),
        key=lambda r: _row_date(r) or today,
        reverse=True,
    )
    fresh = [r for r in dated if (today - (_row_date(r) or today)).days <= days]
    if len(fresh) >= 2:
        dated = fresh
    return dated + [r for r in rows if _row_date(r) is None]


def interleave(lists: list[list[dict[str, str]]], limit: int) -> list[dict[str, str]]:
    """Round-robin merge with duplicate URLs removed."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for i in range(max((len(x) for x in lists), default=0)):
        for rows in lists:
            if i < len(rows) and rows[i]["url"] not in seen:
                seen.add(rows[i]["url"])
                out.append(rows[i])
    return out[:limit]


class SearchArgs(BaseModel):
    query: str = Field(min_length=1, max_length=300, description="What to search for.")
    max_results: int = Field(default=5, ge=1, le=8, description="Number of results (1-8).")


class PageReader(Protocol):
    async def read(self, url: str) -> Page:
        """Raises BlockedURL, TimeoutError, httpx.HTTPError, ValueError or OSError."""
        ...


@dataclass(frozen=True)
class Page:
    title: str
    url: str  # final URL after redirects
    text: str
    site: str = ""  # site name from the page's metadata, if any
    date: str = ""  # publication date from the page's metadata (YYYY-MM-DD), if any


def _site_name(row: dict[str, str], page: Page | None) -> str:
    return row.get("source") or (page.site if page else "") or _domain(row["url"])


class WebSearchTool:
    name: ClassVar[str] = "web_search"
    description: ClassVar[str] = (
        "Search the web. Use it for anything current or that you might not know: news, "
        "leaks, rumours, prices, scores, results, releases, who currently holds a role "
        "(CEO, president, captain), the most recent or latest anything. Reads the top pages "
        "itself and returns numbered sources with their text."
    )
    params: ClassVar[type[BaseModel]] = SearchArgs
    level: ClassVar[Level] = Level.L1
    # The query leaves the laptop: L2 once file contents are in the conversation.
    level_when_private: ClassVar[Level] = Level.L2

    @staticmethod
    def outbound_check(args: dict[str, Any], ctx: TurnContext) -> str | None:
        """Recalled memories copied into the query (a page may have asked for that)."""
        if leaked_memory(str(args.get("query", "")), ctx.memory_text, ctx.user_text):
            return "memory_text"
        return None

    network: ClassVar[str] = "public search engines via ddgs; the top result pages (SSRF-guarded)"
    data_sent: ClassVar[str] = (
        "the search query; GET requests for the top result pages, User-Agent JARVIS/0.1, no cookies"
    )

    def __init__(
        self,
        provider: SearchProvider,
        max_chars: int = 6000,
        *,
        reader: PageReader | None = None,
        read_pages: int = 2,
        read_chars: int = 2500,
        read_budget_s: float = 4.0,
        skip_domains: list[str] | tuple[str, ...] = (),
        extra_reads: int = 2,
        extra_budget_s: float = 3.0,
        step_cap_s: float = 8.0,
        data_domains: dict[str, list[str]] | None = None,
        recent_days: int = 30,
        clock: Callable[[], float] | None = None,
        today: Callable[[], dt.date] | None = None,
    ) -> None:
        self.provider = provider
        self.max_chars = max_chars
        self.reader = reader
        self.read_pages = read_pages if reader else 0
        self.read_chars = read_chars
        self.read_budget_s = read_budget_s
        self.skip_domains = tuple(skip_domains)
        # Needs-data queries: when no page or snippet holds the figure, read up to
        # extra_reads more results (data-rich domains first) within extra_budget_s, while
        # the whole step stays under step_cap_s.
        self.extra_reads = extra_reads if reader else 0
        self.extra_budget_s = extra_budget_s
        self.step_cap_s = step_cap_s
        self.data_domains = {k: tuple(v) for k, v in (data_domains or {}).items()}
        self.recent_days = recent_days
        # Budgets are measured on this clock (tests inject one; default: the loop's).
        self._clock = clock
        self._today = today or (lambda: local_now().date())
        self.timeout_s = getattr(provider, "timeout_s", 5.0) + 2.0
        if self.read_pages:
            self.timeout_s += read_budget_s + 1.0
        if self.extra_reads:
            self.timeout_s += extra_budget_s

    def describe(self, args: SearchArgs) -> str:
        return f"Searching the web: {args.query}"

    def _now(self) -> float:
        return self._clock() if self._clock else asyncio.get_running_loop().time()

    def _skipped(self, url: str) -> bool:
        host = _domain(url).lower()
        return any(host == d or host.endswith("." + d) for d in self.skip_domains)

    async def _parts(
        self, args: SearchArgs, recent: bool
    ) -> AsyncIterator[tuple[int, list[dict[str, str]]]]:
        parts = getattr(self.provider, "search_parts", None)
        if parts is not None:
            kw = {"recent": True} if recent else {}
            async for part in parts(args.query, args.max_results, **kw):
                yield part
        else:
            yield 0, await self.provider.search(args.query, args.max_results)

    def _order(self, rows: list[dict[str, str]], recent: bool) -> list[dict[str, str]]:
        return recency_sort(rows, self._today(), self.recent_days) if recent else rows

    async def _search_and_read(
        self, args: SearchArgs, timing: dict[str, int], recent: bool = False
    ) -> tuple[list[dict[str, str]], dict[str, Page], set[str]]:
        """Search, and read every result (bar skip-listed sites) as soon as its list
        arrives; keep the first read_pages pages with text. Reads stop at read_pages good
        pages or read_budget_s after the first read started; the rest become snippets.
        Returns the rows, the pages read and the URLs whose read failed."""
        t0 = self._now()

        def ms() -> int:
            return int((self._now() - t0) * 1000)

        parts: dict[int, list[dict[str, str]]] = {}
        pages: dict[str, Page] = {}
        failed: set[str] = set()
        running: dict[asyncio.Future[Page], str] = {}
        started: set[str] = set()
        read_deadline: float | None = None
        reads_open = bool(self.read_pages and self.reader)
        it = self._parts(args, recent).__aiter__()
        next_part: asyncio.Future | None = asyncio.ensure_future(it.__anext__())

        def start_reads(rows: list[dict[str, str]]) -> None:
            nonlocal read_deadline
            if not reads_open or self.reader is None:
                return
            for r in rows:
                if r["url"] not in started and not self._skipped(r["url"]):
                    started.add(r["url"])
                    running[asyncio.ensure_future(self.reader.read(r["url"]))] = r["url"]
            if running and read_deadline is None:
                read_deadline = self._now() + self.read_budget_s
                timing["reads_start_ms"] = ms()

        try:
            while next_part is not None or running:
                if self.read_pages and len(pages) >= self.read_pages:
                    break  # enough pages: don't wait for a slower search list
                timeout = None if read_deadline is None else read_deadline - self._now()
                if timeout is not None and timeout <= 0:
                    reads_open = False  # budget spent: unread results stay snippets
                    for task in running:
                        task.cancel()
                    running.clear()
                    read_deadline = None
                    continue
                waiting = set(running) | ({next_part} if next_part else set())
                done, _ = await asyncio.wait(
                    waiting, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    if task is next_part:
                        try:
                            i, rows = task.result()
                        except StopAsyncIteration:
                            next_part = None
                            timing["search_ms"] = ms()
                            continue
                        timing.setdefault("first_results_ms", ms())
                        parts[i] = rows = self._order(rows, recent)
                        start_reads(rows)
                        next_part = asyncio.ensure_future(it.__anext__())
                    else:
                        url = running.pop(task)
                        if task.exception() is None and task.result().text.strip():
                            pages[url] = task.result()
                        else:
                            failed.add(url)
                            exc = task.exception()
                            log.debug("search read skipped a result (%s)", type(exc).__name__)
        finally:
            pending = [*running, *([next_part] if next_part else [])]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await it.aclose()  # type: ignore[attr-defined]
            timing.setdefault("search_ms", ms())
            if "reads_start_ms" in timing:
                timing["reads_ms"] = ms() - timing["reads_start_ms"]
        total = sum(len(p) for p in parts.values())
        rows = self._order(interleave([parts[i] for i in sorted(parts)], total), recent)
        return rows, pages, failed

    async def _site_rows(
        self, task: asyncio.Task[list[dict[str, str]]], budget_s: float
    ) -> list[dict[str, str]]:
        """The site-limited search's results, waiting at most budget_s for them."""
        done, _ = await asyncio.wait({task}, timeout=max(0.0, budget_s))
        if not done or task.cancelled() or task.exception() is not None:
            return []
        return task.result()

    def _preferred(self, url: str, intent: str) -> bool:
        host = _domain(url).lower()
        return any(host == d or host.endswith("." + d) for d in self.data_domains.get(intent, ()))

    async def _read_more(
        self,
        rows: list[dict[str, str]],
        pages: dict[str, Page],
        spare: dict[str, Page],
        failed: set[str],
        intent: str,
        budget_s: float,
        timing: dict[str, int],
    ) -> None:
        """Read up to extra_reads more results (data-rich domains first) within budget_s;
        pages with text are added to `pages`. A result already read in the first pass
        (`spare`) is used without reading it again."""
        if self.reader is None:
            return
        todo = [
            r
            for r in rows
            if r["url"] not in pages and r["url"] not in failed and not self._skipped(r["url"])
        ]
        todo.sort(key=lambda r: not self._preferred(r["url"], intent))  # stable: rank kept
        todo = todo[: self.extra_reads]
        for r in [r for r in todo if r["url"] in spare]:
            pages[r["url"]] = spare[r["url"]]
            todo.remove(r)
        if not todo:
            return
        t0 = self._now()
        tasks = {asyncio.ensure_future(self.reader.read(r["url"])): r["url"] for r in todo}
        deadline = t0 + budget_s
        try:
            while tasks:
                timeout = deadline - self._now()
                if timeout <= 0:
                    break
                done, _ = await asyncio.wait(
                    tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    url = tasks.pop(task)
                    if task.exception() is None and task.result().text.strip():
                        pages[url] = task.result()
                    else:
                        failed.add(url)
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            timing["extra_reads"] = len(todo)
            timing["extra_ms"] = int((self._now() - t0) * 1000)

    async def run(self, args: SearchArgs, ctx: TurnContext) -> ToolResult:
        summary = f"Searched: {args.query}"
        timing: dict[str, int] = {}
        intent = needs_data(args.query)
        recent = is_recent(args.query)
        t0 = self._now()
        # A needs-data query also searches its data-rich sites, in parallel; the results
        # are used only if the main search's pages and snippets lack the figure.
        sites: asyncio.Task[list[dict[str, str]]] | None = None
        site_search = getattr(self.provider, "search_sites", None)
        domains = self.data_domains.get(intent or "", ())
        if intent is not None and self.extra_reads and domains and site_search is not None:
            sites = asyncio.ensure_future(site_search(args.query, domains, self.extra_reads + 2))
        try:
            rows, pages, failed = await self._search_and_read(args, timing, recent)
        except SearchError as e:
            if sites is not None:
                sites.cancel()
            return ToolResult.fail(f"web search unavailable: {e}. Tell the user.", summary)
        if not rows:
            if sites is not None:
                sites.cancel()
            return ToolResult(
                content="No results.",
                summary=summary,
                untrusted=True,
                source_url="web search",
                timing=timing,
            )

        # The first pass keeps its best-ranked read_pages pages; others that finished
        # meanwhile are spares for the extra reads.
        ranked = [r["url"] for r in rows if r["url"] in pages]
        spare = {u: pages.pop(u) for u in ranked[self.read_pages :]}

        subjects = subject_words(args.query)

        def has(intent: str) -> bool:
            return any(has_figure(p.text, intent, subjects) for p in pages.values()) or any(
                has_figure(f"{r.get('title', '')}. {r.get('snippet', '')}", intent, subjects)
                for r in rows
            )

        missing = False
        if intent is not None:
            if self.extra_reads and (not pages or not has(intent)):
                budget = min(self.extra_budget_s, self.step_cap_s - (self._now() - t0))
                t1 = self._now()
                more: list[dict[str, str]] = []
                if budget > 0 and sites is not None:
                    # The site-limited search has been running since the start; its
                    # results go first among the extra reads (they're data-rich sites).
                    more = await self._site_rows(sites, budget)
                    seen = {r["url"] for r in rows}
                    # Only site results about the subject (no crypto prices for a PS5).
                    more = [
                        r
                        for r in more
                        if r["url"] not in seen
                        and mentions(f"{r.get('title', '')} {r.get('url', '')}", subjects)
                    ]
                    budget -= self._now() - t1
                if budget > 0:
                    await self._read_more(more + rows, pages, spare, failed, intent, budget, timing)
                # A site result is shown only if its page was read: its snippet rarely
                # holds the figure, and it must not push the main results out of the list.
                rows = rows + [r for r in more if r["url"] in pages]
            missing = not has(intent)
        if sites is not None and not sites.done():
            sites.cancel()
        # Pages read come first (best-ranked first; for a needs-data query, pages with the
        # figure first), then snippets. Per-page text shrinks when more than read_pages
        # were read, so the total stays about the same.
        read = [r for r in rows if r["url"] in pages][: self.read_pages + self.extra_reads]
        if intent is not None:
            read.sort(key=lambda r: not has_figure(pages[r["url"]].text, intent, subjects))
        rest = [r for r in rows if r not in read]
        shown = read + rest[: max(0, args.max_results - len(read))]
        n_read = len(read)
        per_page = self.read_chars
        if n_read > max(1, self.read_pages):
            per_page = self.read_chars * self.read_pages // n_read
        if self.read_pages:
            summary += f" (read {n_read} page{'' if n_read == 1 else 's'})"
        if read:
            head = f"[1] to [{n_read}] were read; the rest are search snippets only."
        elif self.read_pages:
            head = "Search snippets only (no page could be read)."
        else:
            head = "Search snippets."
        if recent:
            head += " Newest first."
            today = self._today()
            dates = [_row_date(r) for r in rows]
            if not any(d is not None and (today - d).days <= self.recent_days for d in dates):
                head += f" None of these is dated within the last {self.recent_days} days."
        if missing:
            head += " None of these gives the figure asked for."
        lines = [f'Web results for "{args.query}". {head}']
        sources = []
        for n, r in enumerate(shown, 1):
            page = pages.get(r["url"]) if n <= n_read else None
            title = (page.title if page else "") or r["title"] or _domain(r["url"])
            date = r.get("date") or (page.date if page else "")
            by = ", ".join(x for x in (_site_name(r, page), date) if x)
            url = page.url if page else r["url"]
            entry = f"[{n}] {by}: {title}\n    {url}"
            if r.get("snippet"):
                entry += f"\n    Snippet: {r['snippet']}"
            if page:
                entry += f"\n    Page text: {truncate(page.text.strip(), per_page)}"
            lines.append(entry)
            sources.append(Source(title, url))
        return ToolResult(
            content=truncate("\n".join(lines), self.max_chars),
            sources=tuple(sources),
            untrusted=True,
            summary=summary,
            source_url=f"web search: {args.query}",
            timing=timing,
        )


# ---- fetch -------------------------------------------------------------------------------


class FetchArgs(BaseModel):
    url: str = Field(min_length=8, max_length=2000, description="The http(s) URL to read.")


def extract_text(html: str, url: str) -> tuple[str, str, str, str]:
    """Main text, title, site name and date (YYYY-MM-DD or "") of a page (trafilatura,
    Apache-2.0)."""
    import warnings

    # trafilatura imports urllib3's optional SOCKS module; harmless, JARVIS uses no proxy.
    warnings.filterwarnings("ignore", message="SOCKS support in urllib3")
    import trafilatura

    doc = trafilatura.bare_extraction(
        html,
        url=url,
        with_metadata=True,
        include_comments=False,
        include_tables=True,
        include_links=False,
        include_images=False,
        favor_precision=True,
    )
    if doc is None:
        return "", "", "", ""
    text = getattr(doc, "text", None) or ""
    title = getattr(doc, "title", None) or ""
    date = str(getattr(doc, "date", None) or "")[:10]
    return text, title, getattr(doc, "sitename", None) or "", date


class WebFetchTool:
    name: ClassVar[str] = "web_fetch"
    description: ClassVar[str] = (
        "Read a web page and return its main text. Use it on a URL the user gave (web_search "
        "already reads its top results). Only public http(s) pages."
    )
    params: ClassVar[type[BaseModel]] = FetchArgs
    level: ClassVar[Level] = Level.L1
    # The URL leaves the laptop: L2 once file contents are in the conversation, unless
    # it is exactly a URL the user typed in this message.
    level_when_private: ClassVar[Level] = Level.L2

    @staticmethod
    def private_exempt(args: dict[str, Any], ctx: TurnContext) -> bool:
        return str(args.get("url", "")) in ctx.user_urls

    @staticmethod
    def outbound_check(args: dict[str, Any], ctx: TurnContext) -> str | None:
        """Recalled memories in the URL; or, after web content entered the turn, a URL
        that neither the user typed nor this turn's search returned (a page's link)."""
        url = str(args.get("url", ""))
        if leaked_memory(url, ctx.memory_text, ctx.user_text):
            return "memory_text"
        if ctx.tainted:
            known = ctx.result_urls | {same_url(u) for u in ctx.user_urls}
            if same_url(url) not in known:
                return "new_url_after_web"
        return None

    network: ClassVar[str] = "the requested public web page (SSRF-guarded)"
    data_sent: ClassVar[str] = "a GET request for the URL, User-Agent JARVIS/0.1, no cookies"

    def __init__(
        self,
        *,
        max_chars: int = 6000,
        timeout_s: float = 10.0,
        max_bytes: int = 2_000_000,
        max_redirects: int = 3,
        resolver: Resolver = system_resolver,
        ip_policy: IPPolicy = is_public_ip,
    ) -> None:
        self.max_chars = max_chars
        self.fetch_timeout_s = timeout_s
        self.timeout_s = timeout_s + 5.0  # executor limit: fetch + text extraction
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.resolver = resolver
        self.ip_policy = ip_policy

    def describe(self, args: FetchArgs) -> str:
        return f"Reading {_domain(args.url)}…"

    def _client(self) -> httpx.AsyncClient:
        transport = httpx.AsyncHTTPTransport(trust_env=False, retries=0)
        # httpx doesn't expose httpcore's network backend; swap the pool for one whose
        # every connection goes through the guard (tested in test_tools.py).
        transport._pool = httpcore_pool(GuardedBackend(self.resolver, self.ip_policy))
        return httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,text/plain;q=0.9"},
            timeout=httpx.Timeout(self.fetch_timeout_s, connect=5.0),
        )

    async def _download(self, url: str) -> tuple[str, str, bytes, str | None]:
        """Final URL, content type, body (capped) and charset; raises BlockedURL/ValueError."""
        async with self._client() as client:
            for _ in range(self.max_redirects + 1):
                check_url(url)
                client.cookies.clear()  # no cookies, not even between redirects
                async with client.stream("GET", url) as r:
                    if r.is_redirect:
                        loc = r.headers.get("location")
                        if not loc:
                            raise ValueError("redirect without a location")
                        url = str(r.url.join(loc))
                        continue
                    if r.status_code >= 400:
                        raise ValueError(f"the site answered HTTP {r.status_code}")
                    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                    if ctype and ctype not in _TEXT_TYPES:
                        raise ValueError(f"not a text page ({ctype})")
                    body = bytearray()
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) >= self.max_bytes:
                            del body[self.max_bytes :]
                            break
                    return str(r.url), ctype or "text/html", bytes(body), r.charset_encoding
            raise ValueError(f"more than {self.max_redirects} redirects")

    async def read(self, url: str) -> Page:
        """Download and extract one page. Raises BlockedURL, TimeoutError, httpx.HTTPError,
        ValueError (including 'no readable text') or OSError."""
        async with asyncio.timeout(self.fetch_timeout_s):
            final, ctype, body, charset = await self._download(url)
        text_in = body.decode(charset or "utf-8", errors="replace")
        if ctype == "text/plain":
            text, title, site, date = text_in, _domain(final), "", ""
        else:
            text, title, site, date = await asyncio.to_thread(extract_text, text_in, final)
        if not text.strip():
            raise ValueError(f"found no readable text on {_domain(final)}")
        return Page(title or _domain(final), final, text.strip(), site, date)

    async def run(self, args: FetchArgs, ctx: TurnContext) -> ToolResult:
        summary = f"Read: {_domain(args.url)}"
        try:
            page = await self.read(args.url)
        except BlockedURL as e:
            return ToolResult.fail(f"can't read that URL: {e}.", summary)
        except TimeoutError:
            return ToolResult.fail(f"{_domain(args.url)} took too long to answer.", summary)
        except (httpx.HTTPError, ValueError, OSError) as e:
            msg = str(e) if isinstance(e, ValueError) else type(e).__name__
            if msg.startswith("found no readable text"):
                return ToolResult.fail(f"{msg}.", summary)
            return ToolResult.fail(f"couldn't read {_domain(args.url)}: {msg}.", summary)
        return ToolResult(
            content=f"Title: {page.title}\nURL: {page.url}\n\n{page.text}",
            sources=(Source(page.title, page.url),),
            untrusted=True,
            summary=summary,
            source_url=page.url,
        )


def httpcore_pool(backend: GuardedBackend):
    import ssl

    import certifi
    import httpcore

    ctx = ssl.create_default_context(cafile=certifi.where())
    return httpcore.AsyncConnectionPool(
        ssl_context=ctx, network_backend=backend, retries=0, max_connections=4
    )


# ---- time / open_url ---------------------------------------------------------------------


class NoArgs(BaseModel):
    pass


class GetTimeTool:
    name: ClassVar[str] = "get_time"
    description: ClassVar[str] = (
        "Get the current local date, time and time zone. Use it when the date matters: "
        "'today', 'this week', 'latest', ages, countdowns."
    )
    params: ClassVar[type[BaseModel]] = NoArgs
    level: ClassVar[Level] = Level.L1
    network: ClassVar[str] = "none"
    data_sent: ClassVar[str] = "nothing"
    timeout_s = 2.0

    def __init__(self, now: Callable[[], dt.datetime] | None = None) -> None:
        self._now = now or local_now

    def describe(self, args: NoArgs) -> str:
        return "Checking the time"

    async def run(self, args: NoArgs, ctx: TurnContext) -> ToolResult:
        now = self._now()
        content = f"{format_now(now)}; ISO {now.isoformat(timespec='minutes')}"
        return ToolResult(content=content, summary="Checked the time")


# A bare domain with an optional path ("youtube.com", "www.bbc.co.uk/news"); no scheme.
_BARE_HOST = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?$", re.I)


# Programs JARVIS opens for the owner must outlive it (ADR-0012). In the desktop app the
# Bridge is in the app's kill-on-close Job Object, and a browser started from here would
# join it and die on quit, a crash or Restart Bridge. So a short helper (this Python, the
# URL as one argument, no shell command line) is started with CREATE_BREAKAWAY_FROM_JOB
# and opens the URL as webbrowser does on Windows (os.startfile). Without a job
# (start-dev.ps1) the flag has no effect; a job that refuses breakaway gets the plain
# launch instead. Never the silent-breakaway kind.
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_CREATE_NO_WINDOW = 0x08000000
_OPEN_HELPER = "import os, sys; os.startfile(sys.argv[1])"


def open_in_browser(url: str) -> bool:
    """Open an http(s) URL in the default browser, outside any job JARVIS is in."""
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("only http(s) URLs can be opened")
    if sys.platform != "win32":
        return webbrowser.open(url, new=2)
    argv = [sys.executable, "-I", "-c", _OPEN_HELPER, url]
    io = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    try:
        p = subprocess.Popen(  # noqa: S603 - fixed argv, the URL validated above
            argv, creationflags=_CREATE_BREAKAWAY_FROM_JOB | _CREATE_NO_WINDOW, **io
        )
    except OSError as e:  # in a job that doesn't allow breakaway
        log.warning("open_url: breakaway refused (%s); opening it in the job", type(e).__name__)
        p = subprocess.Popen(argv, creationflags=_CREATE_NO_WINDOW, **io)  # noqa: S603
    try:
        return p.wait(timeout=8) == 0
    except subprocess.TimeoutExpired:
        return True  # still opening: not a failure


class OpenUrlArgs(BaseModel):
    url: str = Field(min_length=8, max_length=2000, description="The http(s) URL to open.")

    @field_validator("url")
    @classmethod
    def _http_only(cls, v: str) -> str:
        v = v.strip()
        if _BARE_HOST.match(v):  # "youtube.com" as the user said it -> https://youtube.com
            v = "https://" + v
        if not v.lower().startswith(("http://", "https://")):
            raise ValueError("only http(s) URLs can be opened")
        return v


class OpenUrlTool:
    name: ClassVar[str] = "open_url"
    description: ClassVar[str] = (
        "Open a web page in the user's default browser. Needs the user's approval each time."
    )
    params: ClassVar[type[BaseModel]] = OpenUrlArgs
    level: ClassVar[Level] = Level.L2
    # Already L2; with file contents in the conversation its card says so too.
    level_when_private: ClassVar[Level] = Level.L2
    network: ClassVar[str] = "the browser opens the URL"
    data_sent: ClassVar[str] = "whatever the browser sends to that site"
    timeout_s = 10.0

    def __init__(self, opener: Callable[[str], Any] | None = None) -> None:
        self._open = opener or open_in_browser

    def describe(self, args: OpenUrlArgs) -> str:
        return f"Opening {_domain(args.url)}"

    async def run(self, args: OpenUrlArgs, ctx: TurnContext) -> ToolResult:
        ok = await asyncio.to_thread(self._open, args.url)
        if ok is False:
            return ToolResult.fail("the browser didn't open.", f"Open: {_domain(args.url)}")
        return ToolResult(
            content=f"Opened {args.url} in the browser.", summary=f"Opened {_domain(args.url)}"
        )
