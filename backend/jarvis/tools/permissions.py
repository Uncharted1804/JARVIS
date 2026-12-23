"""The permission engine: decides whether a tool call may run (ADR-0008).

Enforced in code. The executor calls `check()` before every `run()`; nothing else runs
tools. L1 runs; L2 asks the user (timeout or disconnect = deny); L3 is refused.

Taint: once untrusted content (web text) has entered a turn, every later L2/L3 request in
that turn carries `after_untrusted=True`, the approval card warns about it, and no
auto-approval rule may ever apply to it. A tool may also declare `level_when_tainted`:
memory_save is L1, but L2 in a tainted turn (ADR-0010, the poisoning guard).

Private data: once a sandboxed MCP tool has returned file contents in a session
(`ctx.private`, kept for the whole session), a tool that declares `level_when_private`
(web_search, web_fetch: anything that sends text off the laptop) runs at that level, so
an injected file can't send itself out without an approval card. A tool may exempt a
call with `private_exempt(args, ctx)` (web_fetch of a URL the user typed this message).

Outbound checks (Phase 5a.1): a tool may declare `outbound_check(args, ctx)`, which
names a reason the call could carry data out (recalled memory text in a query or URL,
or a fetch after web content to a URL neither the user nor this turn's search gave).
Such a call runs at L2 and its card says why.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass
from typing import Any

from jarvis.tools.base import ApprovalRequest, Level, Tool, TurnContext

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    # allowed | approved | denied | timeout | refused
    outcome: str
    after_untrusted: bool = False
    message: str = ""  # for the model when not allowed


L3_MESSAGE = (
    "This action is restricted (level L3) and can't be run in this version, even if asked. "
    "Tell the user it isn't allowed."
)


def level_of(tool: Tool, ctx: TurnContext, args: dict[str, Any] | None = None) -> Level:
    """The level this call runs at: escalated in a tainted turn, or in a session with
    private data, if the tool says so."""
    level = tool.level
    raised = getattr(tool, "level_when_tainted", None)
    if ctx.tainted and raised is not None and _RANK[raised] > _RANK[level]:
        level = raised
    if private_applies(tool, ctx, args):
        private: Level = tool.level_when_private  # type: ignore[attr-defined]
        if _RANK[private] > _RANK[level]:
            level = private
    if _RANK[level] < _RANK[Level.L2] and outbound_reason(tool, ctx, args):
        level = Level.L2
    return level


def outbound_reason(tool: Tool, ctx: TurnContext, args: dict[str, Any] | None) -> str | None:
    """Why this call needs approval to go out ("memory_text", "new_url_after_web"), or
    None. Cheap: word sets and a URL comparison, no I/O."""
    check = getattr(tool, "outbound_check", None)
    if check is None or args is None:
        return None
    return check(args, ctx)


def private_applies(tool: Tool, ctx: TurnContext, args: dict[str, Any] | None) -> bool:
    """True if private data is in the conversation and this call could send it out: it
    runs at the tool's level_when_private, and its approval card says so."""
    if not ctx.private or getattr(tool, "level_when_private", None) is None:
        return False
    exempt = getattr(tool, "private_exempt", None)
    return not (exempt is not None and args is not None and exempt(args, ctx))


_RANK = {Level.L1: 1, Level.L2: 2, Level.L3: 3}


class PermissionEngine:
    def __init__(self, approval_timeout_s: float = 60.0) -> None:
        self.approval_timeout_s = approval_timeout_s

    def auto_approves(self, tool: Tool, args: dict[str, Any], ctx: TurnContext) -> bool:
        """Auto-approval rules for L2. None exist in 3a; tainted turns never qualify."""
        if ctx.tainted:
            return False
        return False

    async def check(self, tool: Tool, args: dict[str, Any], ctx: TurnContext) -> Decision:
        tainted = ctx.tainted
        level = level_of(tool, ctx, args)
        if level == Level.L1:
            return Decision(True, "allowed")
        if level == Level.L3:
            return Decision(False, "refused", after_untrusted=tainted, message=L3_MESSAGE)
        if self.auto_approves(tool, args, ctx):
            return Decision(True, "approved")
        req = ApprovalRequest(
            id=secrets.token_urlsafe(9),
            session_id=ctx.session_id,
            tool=tool.name,
            level=level,
            args=args,
            after_untrusted=tainted,
            timeout_s=self.approval_timeout_s,
            private_data=private_applies(tool, ctx, args),
            reason=outbound_reason(tool, ctx, args),
        )
        try:
            ok = await asyncio.wait_for(ctx.approve(req), timeout=self.approval_timeout_s)
        except TimeoutError:
            return Decision(
                False,
                "timeout",
                after_untrusted=tainted,
                message="The user didn't approve this in time, so it was not done.",
            )
        except (ConnectionError, OSError):
            ok = False
        if ok is True:
            return Decision(True, "approved", after_untrusted=tainted)
        return Decision(
            False,
            "denied",
            after_untrusted=tainted,
            message=(
                "The user said no, so it was not done. Say you've left it; it didn't fail. "
                "Don't retry it."
            ),
        )
