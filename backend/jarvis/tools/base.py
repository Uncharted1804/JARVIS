"""Tool interface: what a tool is, what it returns, and the per-turn context it runs in."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar, Protocol

from pydantic import BaseModel


class Level(StrEnum):
    """Permission level (SECURITY.md). Enforced by the permission engine, not the prompt."""

    L1 = "L1"  # autonomous: read-only, no side effects on the machine
    L2 = "L2"  # needs the user's approval in the Face, every time
    L3 = "L3"  # restricted: always refused in Phase 3a


class ArgumentRefused(ValueError):
    """A tool's guard refused the arguments before the call (e.g. a path outside the
    sandbox). The message is for the model and the user; it never echoes the path."""


@dataclass(frozen=True)
class Source:
    title: str
    url: str

    def as_dict(self) -> dict[str, str]:
        return {"title": self.title, "url": self.url}


@dataclass(frozen=True)
class ToolResult:
    content: str  # for the model
    sources: tuple[Source, ...] = ()
    # Content came from outside (the web): it is wrapped as <untrusted_content> for the
    # model, and it taints the rest of the turn.
    untrusted: bool = False
    summary: str = ""  # short label for the UI, e.g. "Searched: dune 3 leaks"
    error: bool = False
    source_url: str | None = None  # what untrusted content came from (for the wrapper)
    # Stage timings in ms (web_search: search, reads); diagnostics only, never sent.
    timing: dict[str, int] | None = field(default=None, compare=False)

    @classmethod
    def fail(cls, message: str, summary: str = "") -> ToolResult:
        return cls(content=f"Error: {message}", summary=summary or message, error=True)


@dataclass(frozen=True)
class ApprovalRequest:
    id: str
    session_id: str
    tool: str
    level: Level
    args: dict[str, Any]
    after_untrusted: bool
    timeout_s: float
    # File contents (a sandboxed MCP tool's results) are in this conversation: the card
    # says so (a web call now could send them out).
    private_data: bool = False
    # Why a web call is asking (permissions.outbound_reason): "memory_text" (recalled
    # memories in the query or URL) or "new_url_after_web" (a fetch after web content to
    # a URL neither the user nor this turn's search gave). None otherwise.
    reason: str | None = None


# Asks the user; returns True (approve), False (deny). Timeouts/disconnects are False.
Approver = Callable[[ApprovalRequest], Awaitable[bool]]


async def _deny(_: ApprovalRequest) -> bool:
    return False


@dataclass
class TurnContext:
    """State for one user turn (all of its tool rounds)."""

    session_id: str
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    approve: Approver = _deny
    tainted: bool = False  # untrusted content has entered this turn
    # Private data (file contents from a sandboxed MCP tool) is in this conversation.
    # Unlike `tainted` it lasts for the session (the text stays in the history); the app
    # sets it from the session and on_private records it there.
    private: bool = False
    on_private: Callable[[], None] | None = None
    # The URLs the user typed in this message: web_fetch of exactly one stays L1.
    user_urls: frozenset[str] = frozenset()
    # Outbound checks (Phase 5a.1): the user's message, the recalled <memory> text, and
    # the URLs of this turn's search results (normalised, exfil.same_url).
    user_text: str = ""
    memory_text: str = ""
    result_urls: set[str] = field(default_factory=set)
    sources: list[Source] = field(default_factory=list)
    # Sends an event to the Face (e.g. memory.saved); None outside a live connection.
    notify: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    # What the approval covered (a tool's plan(), e.g. the exact memories to delete);
    # set by the executor just before run().
    plan: dict[str, Any] | None = None


class Tool(Protocol):
    name: ClassVar[str]
    description: ClassVar[str]
    params: ClassVar[type[BaseModel]]
    level: ClassVar[Level]
    timeout_s: float
    network: ClassVar[str]  # for /capabilities: "none" | what it contacts
    data_sent: ClassVar[str]  # for /capabilities: what leaves the laptop

    def describe(self, args: BaseModel) -> str:
        """Activity line for the UI, e.g. "Searching the web: dune 3 leaks"."""
        ...

    async def run(self, args: BaseModel, ctx: TurnContext) -> ToolResult: ...


def tool_schema(tool: Tool) -> dict[str, Any]:
    """The function definition given to the model (Ollama / OpenAI shape)."""
    schema = tool.params.model_json_schema()
    schema.pop("title", None)
    for prop in schema.get("properties", {}).values():
        prop.pop("title", None)
    return {
        "type": "function",
        "function": {"name": tool.name, "description": tool.description, "parameters": schema},
    }
