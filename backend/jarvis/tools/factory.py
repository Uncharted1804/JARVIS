"""Build the shipped tools from config."""

from __future__ import annotations

from jarvis.config import ToolsConfig
from jarvis.tools.base import Tool
from jarvis.tools.web import DdgsSearch, GetTimeTool, OpenUrlTool, WebFetchTool, WebSearchTool


def build_tools(cfg: ToolsConfig) -> list[Tool]:
    w = cfg.web
    return [
        WebSearchTool(DdgsSearch(w.region, w.search_timeout_s), max_chars=w.max_chars),
        WebFetchTool(
            max_chars=w.max_chars,
            timeout_s=w.fetch_timeout_s,
            max_bytes=w.max_download_bytes,
            max_redirects=w.max_redirects,
        ),
        GetTimeTool(),
        OpenUrlTool(),
    ]
