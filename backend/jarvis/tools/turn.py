"""Which tools a turn gets (Phase 5a, ADR-0011): decided in code, before the model runs.

- A message about a known integration that isn't connected: no tools, and a fixed note.
- A file question (tools.intent.file_intent): the built-ins, then the MCP tools of the
  matching groups, within tools.max_exposed, plus a short note on how paths work.
- Anything else: the built-ins only, and MCP is never touched.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from jarvis.integrations import Integration, unconnected_match
from jarvis.mcp.bridge import McpToolset
from jarvis.tools.base import tool_schema
from jarvis.tools.intent import file_intent, follow_up

FILES_NOTE = (
    "File tools work only inside the user's {folder} folder. Use paths relative to it, "
    'like "notes.txt" or "projects/plan.md", and "." for the folder itself. Anything '
    "outside it is refused."
)


@dataclass
class TurnTools:
    integration: Integration | None = None
    schemas: list[dict[str, Any]] | None = None  # None: the default (enabled built-ins)
    note: str | None = None
    mcp_tools: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)  # the MCP tool groups offered
    select_ms: float = 0.0


async def plan_turn(
    text: str,
    *,
    catalog: list[Integration],
    toolset: McpToolset,
    base: list[dict[str, Any]],
    max_exposed: int,
    after_files: bool = False,
) -> TurnTools:
    """`after_files`: the previous turn of this session used file tools, so a follow-up
    ("go ahead and do it") gets them again, write group first."""
    t0 = time.perf_counter()
    out = TurnTools()
    out.integration = unconnected_match(text, catalog)
    if out.integration is not None:
        out.note = out.integration.note()
    else:
        groups = file_intent(text)
        if not groups and after_files and follow_up(text):
            groups = ["write", "read"]
        out.groups = groups
        extra = await toolset.for_turn(groups) if groups else []
        if extra:
            room = max(0, max_exposed - len(base))
            chosen = extra[:room]
            out.schemas = base + [tool_schema(t) for t in chosen]
            out.mcp_tools = [t.name for t in chosen]
            folders = {t.cfg.resolved_sandbox() for t in chosen} - {None}
            if folders:
                out.note = FILES_NOTE.format(
                    folder=", ".join(sorted(f.name for f in folders if f is not None))
                )
    out.select_ms = (time.perf_counter() - t0) * 1000
    return out
