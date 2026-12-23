"""All known tools, which ones are switched on, and what each one can do."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from jarvis.tools.base import Tool, tool_schema


class ToolRegistry:
    def __init__(self, tools: list[Tool], enabled: list[str] | None = None) -> None:
        self._all: dict[str, Tool] = {}
        for t in tools:
            if t.name in self._all:
                raise ValueError(f"duplicate tool name {t.name!r}")
            self._all[t.name] = t
        names = list(self._all) if enabled is None else enabled
        unknown = [n for n in names if n not in self._all]
        if unknown:
            raise ValueError(f"unknown tools enabled: {unknown}")
        self.enabled = [n for n in self._all if n in names]
        # MCP tools (ADR-0011): looked up here, so the executor finds them; which ones
        # the model sees is decided per turn (tools.max_exposed).
        self.dynamic: Callable[[str], Tool | None] | None = None

    def get(self, name: str) -> Tool | None:
        """An enabled tool, or None (unknown or switched off)."""
        if name in self.enabled:
            return self._all[name]
        return self.dynamic(name) if self.dynamic is not None else None

    def schemas(self) -> list[dict[str, Any]]:
        return [tool_schema(self._all[n]) for n in self.enabled]

    def capabilities(self) -> list[dict[str, Any]]:
        return [
            {
                "name": t.name,
                "description": t.description,
                "level": str(t.level),
                "enabled": t.name in self.enabled,
                "network": t.network,
                "uses_network": not t.network.startswith("none"),
                "data_sent": t.data_sent,
            }
            for t in self._all.values()
        ]
