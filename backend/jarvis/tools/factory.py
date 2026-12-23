"""Build the shipped tools from config."""

from __future__ import annotations

from jarvis.config import ToolsConfig
from jarvis.tools.base import Tool
from jarvis.tools.web import DdgsSearch, GetTimeTool, OpenUrlTool, WebFetchTool, WebSearchTool


def build_tools(cfg: ToolsConfig) -> list[Tool]:
    w = cfg.web
    fetch = WebFetchTool(
        max_chars=w.max_chars,
        timeout_s=w.fetch_timeout_s,
        max_bytes=w.max_download_bytes,
        max_redirects=w.max_redirects,
    )
    return [
        WebSearchTool(
            DdgsSearch(w.region, w.search_timeout_s, w.search_grace_s),
            max_chars=w.max_chars,
            reader=fetch,  # same SSRF guard and limits as web_fetch
            read_pages=w.read_pages,
            read_chars=w.read_chars,
            read_budget_s=w.read_budget_s,
            skip_domains=w.read_skip_domains,
            extra_reads=w.extra_reads,
            extra_budget_s=w.extra_budget_s,
            step_cap_s=w.step_cap_s,
            data_domains=w.data_domains,
            recent_days=w.recent_days,
        ),
        fetch,
        GetTimeTool(),
        OpenUrlTool(),
    ]
