"""Wrapping content from outside (web pages, search results) before the model sees it."""

from __future__ import annotations

import re

_TAG = re.compile(r"<\s*(/?)\s*untrusted_content", re.IGNORECASE)
TRUNCATED = "\n[truncated]"


def neutralise(text: str) -> str:
    """Break any <untrusted_content> / </untrusted_content> tag inside the content, so a
    page can't close the wrapper early and speak as the system."""
    return _TAG.sub(lambda m: f"&lt;{m.group(1)}untrusted_content", text)


def truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - len(TRUNCATED))].rstrip() + TRUNCATED


def wrap_untrusted(text: str, source: str, max_chars: int) -> str:
    src = neutralise(source).replace('"', "%22").replace("\n", " ")[:300]
    body = truncate(neutralise(text), max_chars)
    return f'<untrusted_content source="{src}">\n{body}\n</untrusted_content>'
