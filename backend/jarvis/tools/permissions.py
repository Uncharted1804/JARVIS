"""The permission engine: decides whether a tool call may run (ADR-0008).

Enforced in code. The executor calls `check()` before every `run()`; nothing else runs
tools. L1 runs; L2 asks the user (timeout or disconnect = deny); L3 is refused.

Taint: once untrusted content (web text) has entered a turn, every later L2/L3 request in
that turn carries `after_untrusted=True`, the approval card warns about it, and no
auto-approval rule may ever apply to it. A tool may also declare `level_when_tainted`:
memory_save is L1, but L2 in a tainted turn (ADR-0010, the poisoning guard).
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


def level_of(tool: Tool, ctx: TurnContext) -> Level:
    """The level this call runs at: escalated in a tainted turn if the tool says so."""
    raised = getattr(tool, "level_when_tainted", None)
    if ctx.tainted and raised is not None and _RANK[raised] > _RANK[tool.level]:
        return raised
    return tool.level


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
        level = level_of(tool, ctx)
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
