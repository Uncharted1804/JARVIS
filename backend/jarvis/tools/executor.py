"""Runs one tool call: validate, ask the permission engine, run with a timeout, audit.

Never raises for a bad call: unknown tools, invalid arguments, timeouts and tool errors
come back as an error ToolResult for the model. Cancellation (Stop) propagates.
The audit log gets the tool, level, decision, duration and result size; for web_fetch
only the domain. Never the query or page text.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ValidationError

from jarvis.audit import AuditLog
from jarvis.tools.base import ArgumentRefused, Level, Tool, ToolResult, TurnContext
from jarvis.tools.exfil import same_url
from jarvis.tools.permissions import (
    Decision,
    PermissionEngine,
    level_of,
    outbound_reason,
    private_applies,
)
from jarvis.tools.registry import ToolRegistry

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Outcome:
    result: ToolResult
    decision: str  # allowed | approved | denied | timeout | refused | invalid | unknown | ...
    level: Level | None
    duration_ms: int
    args: BaseModel | None = None
    label: str = ""


def _validation_message(e: ValidationError) -> str:
    parts = []
    for err in e.errors()[:5]:
        loc = ".".join(str(x) for x in err["loc"]) or "arguments"
        parts.append(f"{loc}: {err['msg']}")
    return "; ".join(parts)


class ToolExecutor:
    def __init__(
        self, registry: ToolRegistry, permissions: PermissionEngine, audit: AuditLog | None
    ) -> None:
        self.registry = registry
        self.permissions = permissions
        self.audit = audit

    def prepare(self, name: str, arguments: Any) -> tuple[Tool | None, BaseModel | str]:
        """Look up and validate a call: (tool, parsed args) or (tool|None, error text)."""
        tool = self.registry.get(name)
        if tool is None:
            names = ", ".join(self.registry.enabled) or "none"
            return None, f"There is no tool named {name!r}. Available tools: {names}."
        if not isinstance(arguments, dict):
            return tool, "arguments must be a JSON object"
        try:
            return tool, tool.params.model_validate(arguments)
        except ValidationError as e:
            return tool, f"invalid arguments for {name}: {_validation_message(e)}"

    def describe(self, name: str, arguments: Any) -> str:
        tool, args = self.prepare(name, arguments)
        if tool is None or not isinstance(args, BaseModel):
            return f"Using {name}"
        try:
            return tool.describe(args)
        except Exception:
            return f"Using {name}"

    async def execute(self, name: str, arguments: Any, ctx: TurnContext) -> Outcome:
        t0 = time.monotonic()
        tool, parsed = self.prepare(name, arguments)
        if tool is None or isinstance(parsed, str):
            decision = "unknown" if tool is None else "invalid"
            out = Outcome(
                ToolResult.fail(str(parsed), summary=f"{name}: {decision} call"),
                decision,
                tool.level if tool else None,
                0,
            )
            self._audit(name, out, ctx, None)
            return out
        label = self.describe(name, arguments)
        # A tool with guard() checks its arguments before anything else (the MCP path
        # guard: a path outside the sandbox is refused before approval and before the
        # server sees the call). It returns the arguments to run with and to show.
        guard = getattr(tool, "guard", None)
        shown: dict[str, Any] | None = None
        if guard is not None:
            try:
                parsed, shown = guard(parsed)
            except ArgumentRefused as e:
                out = Outcome(
                    ToolResult.fail(
                        f"Refused: {e}. Nothing was done. Tell the user it isn't allowed.",
                        summary=f"{tool.name}: refused",
                    ),
                    "refused_args",
                    tool.level,
                    int((time.monotonic() - t0) * 1000),
                    None,
                    label,
                )
                self._audit(tool.name, out, ctx, None, extra={"reason": "outside_sandbox"})
                return out
        # A tool with plan() shows exactly what it will do on the approval card, and run()
        # does exactly that (ctx.plan). No plan (None) = nothing to do, nothing to approve.
        plan_fn = getattr(tool, "plan", None)
        ctx.plan = None
        args_shown = shown if shown is not None else parsed.model_dump()
        extra = tool.audit_fields(args_shown) if hasattr(tool, "audit_fields") else None
        skip_check = False
        if plan_fn is not None:
            ctx.plan = await plan_fn(parsed)
            if ctx.plan is None:
                skip_check = True
            else:
                args_shown |= ctx.plan
        # The level this call runs at: escalated if tainted, or for a web call in a session
        # with private data (file contents), which the audit records.
        level = level_of(tool, ctx, args_shown)
        if private_applies(tool, ctx, args_shown):
            extra = (extra or {}) | {"private_data": True}
        reason = outbound_reason(tool, ctx, args_shown)
        if reason:
            extra = (extra or {}) | {"outbound": reason}
        decision = (
            Decision(True, "allowed")
            if skip_check
            else await self.permissions.check(tool, args_shown, ctx)
        )
        if not decision.allowed:
            out = Outcome(
                ToolResult.fail(decision.message, summary=f"{tool.name}: {decision.outcome}"),
                decision.outcome,
                level,
                int((time.monotonic() - t0) * 1000),
                parsed,
                label,
            )
            self._audit(tool.name, out, ctx, parsed, decision.after_untrusted, extra)
            blocked = getattr(tool, "blocked_event", None)
            if blocked and self.audit is not None and level != tool.level:
                # An escalated call (memory_save after web content) that didn't go ahead.
                self.audit.write(blocked, session_id=ctx.session_id, decision=decision.outcome)
            return out
        if getattr(tool, "returns_private", False):
            # A sandboxed MCP tool is about to return file contents (or an error that may
            # quote them): from here on the session holds private data.
            mark_private(ctx)
        try:
            result = await asyncio.wait_for(tool.run(parsed, ctx), timeout=tool.timeout_s)
            outcome = decision.outcome
        except asyncio.CancelledError:
            out = Outcome(
                ToolResult.fail("cancelled"),
                "cancelled",
                level,
                int((time.monotonic() - t0) * 1000),
                parsed,
                label,
            )
            self._audit(tool.name, out, ctx, parsed, decision.after_untrusted, extra)
            raise
        except TimeoutError:
            result = ToolResult.fail(
                f"{tool.name} took longer than {tool.timeout_s:.0f} s and was stopped.",
                summary=f"{tool.name}: timed out",
            )
            outcome = "tool_timeout"
        except Exception as e:  # a tool bug must not end the conversation
            log.warning("tool %s failed: %s", tool.name, type(e).__name__, exc_info=True)
            result = ToolResult.fail(f"{tool.name} failed ({type(e).__name__}).")
            outcome = "error"
        if result.error and outcome in ("allowed", "approved"):
            outcome = "failed"
        out = Outcome(
            result,
            outcome,
            level,
            int((time.monotonic() - t0) * 1000),
            parsed,
            label,
        )
        if result.untrusted:  # an error from a server is its text too (MCP error results)
            ctx.tainted = True
        if tool.name == "web_search" and not result.error:
            # A later fetch of one of these is expected, not a page's instruction.
            ctx.result_urls.update(same_url(s.url) for s in result.sources)
        self._audit(tool.name, out, ctx, parsed, decision.after_untrusted, extra)
        return out

    def _audit(
        self,
        name: str,
        out: Outcome,
        ctx: TurnContext,
        args: BaseModel | None,
        after_untrusted: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if self.audit is None:
            return
        domain = None
        if name in ("web_fetch", "open_url") and args is not None:
            domain = urlparse(str(getattr(args, "url", ""))).hostname
        self.audit.write(
            "tool.call",
            session_id=ctx.session_id,
            tool=name,
            level=str(out.level) if out.level else None,
            decision=out.decision,
            duration_ms=out.duration_ms,
            result_chars=len(out.result.content),
            untrusted=out.result.untrusted or None,
            after_untrusted=after_untrusted or None,
            domain=domain,
            **(extra or {}),
        )


def mark_private(ctx: TurnContext) -> None:
    """Private data entered the conversation: for this turn and (on_private) the session."""
    if not ctx.private:
        ctx.private = True
        if ctx.on_private is not None:
            ctx.on_private()
