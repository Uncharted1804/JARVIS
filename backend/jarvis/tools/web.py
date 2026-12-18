"""Web tools (ADR-0009): web_search (ddgs), web_fetch (httpx + trafilatura), plus
get_time and open_url.

Everything that comes back from the web is untrusted: the executor marks the turn as
tainted and the agent wraps it in <untrusted_content> for the model.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, field_validator

from jarvis.clock import format_now, local_now
from jarvis.tools.base import Level, Source, ToolResult, TurnContext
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

    Runs ddgs's web and news searches in parallel and interleaves them: single engines
    often return nothing or only relative redirect links, and news results carry the
    publication and date the model can credit (measured: ADR-0009).
    """

    name = "ddgs"

    def __init__(self, region: str = "us-en", timeout_s: float = 10.0) -> None:
        self.region = region
        self.timeout_s = timeout_s

    def _query(self, kind: str, query: str, max_results: int) -> list[dict[str, str]]:
        from ddgs import DDGS
        from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

        try:
            rows = getattr(DDGS(timeout=int(self.timeout_s)), kind)(
                query, region=self.region, safesearch="moderate", max_results=max_results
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

    async def search(self, query: str, max_results: int) -> list[dict[str, str]]:
        jobs = [
            asyncio.to_thread(self._query, kind, query, max_results) for kind in ("news", "text")
        ]
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*jobs, return_exceptions=True), self.timeout_s
            )
        except TimeoutError as e:
            raise SearchError("the search timed out") from e
        lists = [r for r in results if isinstance(r, list)]
        if not lists:
            err = next(r for r in results if isinstance(r, BaseException))
            raise err if isinstance(err, SearchError) else SearchError("the search failed")
        return interleave(lists, max_results)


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
        read_budget_s: float = 6.0,
        skip_domains: list[str] | tuple[str, ...] = (),
    ) -> None:
        self.provider = provider
        self.max_chars = max_chars
        self.reader = reader
        self.read_pages = read_pages if reader else 0
        self.read_chars = read_chars
        self.read_budget_s = read_budget_s
        self.skip_domains = tuple(skip_domains)
        self.timeout_s = getattr(provider, "timeout_s", 10.0) + 2.0
        if self.read_pages:
            self.timeout_s += read_budget_s + 1.0

    def describe(self, args: SearchArgs) -> str:
        return f"Searching the web: {args.query}"

    async def _read_top(self, rows: list[dict[str, str]]) -> dict[int, Page]:
        """Read all results at once (except skip-listed sites); keep the first read_pages
        that come back with text; failures (blocked, error, no text) are just skipped.
        Whatever hasn't finished when the budget runs out is cancelled."""
        if not self.read_pages or self.reader is None:
            return {}
        reader = self.reader
        good: dict[int, Page] = {}
        todo = iter(i for i in range(len(rows)) if not self._skipped(rows[i]["url"]))
        running: dict[asyncio.Task[Page], int] = {}

        def start_next() -> None:
            i = next(todo, None)
            if i is not None:
                running[asyncio.create_task(reader.read(rows[i]["url"]))] = i

        for _ in range(len(rows)):
            start_next()
        try:
            async with asyncio.timeout(self.read_budget_s):
                while running and len(good) < self.read_pages:
                    done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        i = running.pop(task)
                        exc = task.exception()
                        if exc is None and task.result().text.strip():
                            good[i] = task.result()
                        else:
                            log.debug("search read skipped result %d (%s)", i, type(exc).__name__)
                            start_next()
        except TimeoutError:
            log.info("search read: budget used up with %d page(s) read", len(good))
        finally:
            for task in running:
                task.cancel()
            if running:
                await asyncio.gather(*running, return_exceptions=True)
        return dict(sorted(good.items())[: self.read_pages])

    def _skipped(self, url: str) -> bool:
        host = _domain(url).lower()
        return any(host == d or host.endswith("." + d) for d in self.skip_domains)

    async def run(self, args: SearchArgs, ctx: TurnContext) -> ToolResult:
        summary = f"Searched: {args.query}"
        try:
            rows = await self.provider.search(args.query, args.max_results)
        except SearchError as e:
            return ToolResult.fail(f"web search unavailable: {e}. Tell the user.", summary)
        if not rows:
            return ToolResult(
                content="No results.", summary=summary, untrusted=True, source_url="web search"
            )
        pages = await self._read_top(rows)
        if self.read_pages:
            summary += f" (read {len(pages)} page{'' if len(pages) == 1 else 's'})"
        # Pages read come first, then the other results as snippets.
        order = [i for i in range(len(rows)) if i in pages]
        order += [i for i in range(len(rows)) if i not in pages]
        if pages:
            head = f"[1] to [{len(pages)}] were read; the rest are search snippets only."
        elif self.read_pages:
            head = "Search snippets only (no page could be read)."
        else:
            head = "Search snippets."
        lines = [f'Web results for "{args.query}". {head}']
        sources = []
        for n, i in enumerate(order, 1):
            r, page = rows[i], pages.get(i)
            title = (page.title if page else "") or r["title"] or _domain(r["url"])
            by = ", ".join(x for x in (_site_name(r, page), r.get("date")) if x)
            entry = f"[{n}] {by}: {title}\n    {page.url if page else r['url']}"
            if r.get("snippet"):
                entry += f"\n    Snippet: {r['snippet']}"
            if page:
                entry += f"\n    Page text: {truncate(page.text.strip(), self.read_chars)}"
            lines.append(entry)
            sources.append(Source(title, page.url if page else r["url"]))
        return ToolResult(
            content=truncate("\n".join(lines), self.max_chars),
            sources=tuple(sources),
            untrusted=True,
            summary=summary,
            source_url=f"web search: {args.query}",
        )


# ---- fetch -------------------------------------------------------------------------------


class FetchArgs(BaseModel):
    url: str = Field(min_length=8, max_length=2000, description="The http(s) URL to read.")


def extract_text(html: str, url: str) -> tuple[str, str, str]:
    """Main text, title and site name of a page (trafilatura, Apache-2.0)."""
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
        return "", "", ""
    text = getattr(doc, "text", None) or ""
    title = getattr(doc, "title", None) or ""
    return text, title, getattr(doc, "sitename", None) or ""


class WebFetchTool:
    name: ClassVar[str] = "web_fetch"
    description: ClassVar[str] = (
        "Read a web page and return its main text. Use it on a URL the user gave (web_search "
        "already reads its top results). Only public http(s) pages."
    )
    params: ClassVar[type[BaseModel]] = FetchArgs
    level: ClassVar[Level] = Level.L1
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
            text, title, site = text_in, _domain(final), ""
        else:
            text, title, site = await asyncio.to_thread(extract_text, text_in, final)
        if not text.strip():
            raise ValueError(f"found no readable text on {_domain(final)}")
        return Page(title or _domain(final), final, text.strip(), site)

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


class OpenUrlArgs(BaseModel):
    url: str = Field(min_length=8, max_length=2000, description="The http(s) URL to open.")

    @field_validator("url")
    @classmethod
    def _http_only(cls, v: str) -> str:
        v = v.strip()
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
    network: ClassVar[str] = "the browser opens the URL"
    data_sent: ClassVar[str] = "whatever the browser sends to that site"
    timeout_s = 10.0

    def __init__(self, opener: Callable[[str], Any] | None = None) -> None:
        self._open = opener or (lambda url: webbrowser.open(url, new=2))

    def describe(self, args: OpenUrlArgs) -> str:
        return f"Opening {_domain(args.url)}"

    async def run(self, args: OpenUrlArgs, ctx: TurnContext) -> ToolResult:
        ok = await asyncio.to_thread(self._open, args.url)
        if ok is False:
            return ToolResult.fail("the browser didn't open.", f"Open: {_domain(args.url)}")
        return ToolResult(
            content=f"Opened {args.url} in the browser.", summary=f"Opened {_domain(args.url)}"
        )
