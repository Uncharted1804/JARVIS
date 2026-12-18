"""The tool loop for one user turn (ADR-0008).

    model (with tool definitions) ──ToolCall──► executor (validate → permission → run)
          ▲                                            │
          └──── tool result (untrusted = wrapped) ◄─────┘   at most `max_rounds` times,
                                                             then one answer without tools

Text streams to the caller as it arrives. Tool exchanges live only for this turn: the
session stores the final answer, not the tool results (they would crowd the 8k context).
Stop cancels the task running this generator, which cancels the provider stream or the
tool that is running.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass

from jarvis.brain.provider import Done, Error, LLMProvider, Message, TextDelta, ToolCall, Usage
from jarvis.tools.base import Source, TurnContext
from jarvis.tools.executor import ToolExecutor
from jarvis.tools.untrusted import wrap_untrusted

FINAL_ANSWER_NUDGE = (
    "You've used the tools as many times as allowed for this question. Answer now with "
    "what you have, and say if something couldn't be checked."
)
MAX_SOURCES = 5
# A reply that promises or claims an action ("I'll open that", "I've sent it", "let me
# check again") in a round that made no tool call gets one re-prompt per turn.
BROKEN_PROMISE = re.compile(
    r"\b(?:I['\u2019]ll|I will|I['\u2019]m going to|let me)\s+(?:go ahead and |now |just )?"
    r"(?:open|send|set|launch|start|play|call|text|book|order|remind|check|try|look|search)\b"
    r"|\bI(?:['\u2019]ve| have)\s+(?:just |now )?"
    r"(?:opened|sent|set|launched|started|played|booked|ordered|texted|called)\b"
    r"|\bopening (?:it|that|this|the|[\w-]+\.(?:com|org|net|in|io))\b",
    re.IGNORECASE,
)
REPROMPT = "Call the tool or say you can't."


@dataclass(frozen=True)
class ToolStarted:
    call_id: str
    name: str
    label: str  # "Searching the web: …" (UI only, never audited)


@dataclass(frozen=True)
class ToolFinished:
    call_id: str
    name: str
    decision: str
    summary: str
    error: bool
    duration_ms: int


AgentEvent = TextDelta | ToolStarted | ToolFinished | Done | Error


def pick_sources(found: list[tuple[str, Source]]) -> list[Source]:
    """Pages actually read first, then search results; unique URLs, at most MAX_SOURCES."""
    ordered = [s for t, s in found if t == "web_fetch"] + [s for t, s in found if t != "web_fetch"]
    out: list[Source] = []
    seen: set[str] = set()
    for s in ordered:
        if s.url and s.url not in seen:
            seen.add(s.url)
            out.append(s)
    return out[:MAX_SOURCES]


def _sum(a: Usage, b: Usage) -> Usage:
    return Usage(
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        cache_read_input_tokens=a.cache_read_input_tokens + b.cache_read_input_tokens,
        cache_creation_input_tokens=a.cache_creation_input_tokens + b.cache_creation_input_tokens,
    )


class Agent:
    def __init__(
        self,
        provider: LLMProvider,
        executor: ToolExecutor | None,
        *,
        max_rounds: int = 4,
        max_chars: int = 6000,
        think_after_tools: bool = False,
    ) -> None:
        self.provider = provider
        self.executor = executor
        self.max_rounds = max_rounds
        self.max_chars = max_chars
        self.think_after_tools = think_after_tools
        self.found: list[tuple[str, Source]] = []

    def _tool_message(self, call: ToolCall, content: str) -> Message:
        return {"role": "tool", "tool_call_id": call.id, "name": call.name, "content": content}

    async def run(self, history: list[Message], ctx: TurnContext) -> AsyncIterator[AgentEvent]:
        schemas = self.executor.registry.schemas() if self.executor else []
        msgs: list[Message] = list(history)
        usage = Usage()
        rounds = 0
        reprompted = False  # one re-prompt per turn for a promise without a tool call
        acted = False  # an action tool (L2+) ran and worked this turn
        separate = False  # put a space between the promise and the re-prompted reply
        while True:
            last = rounds >= self.max_rounds or not schemas
            if last and rounds:
                msgs.append({"role": "system", "content": FINAL_ANSWER_NUDGE})
            calls: list[ToolCall] = []
            text: list[str] = []
            done: Done | None = None
            # Think only on a turn that answers from tool results (rounds > 0); the tool
            # decision and plain replies keep the provider's default (fast).
            think = True if self.think_after_tools and rounds else None
            async for ev in self.provider.stream_chat(
                msgs, cancel=ctx.cancel, tools=None if last else schemas, think=think
            ):
                if isinstance(ev, TextDelta):
                    if separate and ev.text and not ev.text[0].isspace():
                        yield TextDelta(" ")
                    separate = False
                    text.append(ev.text)
                    yield ev
                elif isinstance(ev, ToolCall):
                    calls.append(ev)
                elif isinstance(ev, Error):
                    yield ev
                    return
                elif isinstance(ev, Done):
                    done = ev
            if done is None:  # cancelled
                return
            usage = _sum(usage, done.usage)
            said = "".join(text)
            if not calls and not reprompted and not acted and BROKEN_PROMISE.search(said):
                reprompted = separate = True
                msgs.append({"role": "assistant", "content": said})
                msgs.append({"role": "system", "content": REPROMPT})
                continue
            if not calls or last or self.executor is None:
                stop = done.stop_reason if done.stop_reason != "tool_use" else "end_turn"
                yield Done(
                    usage=usage,
                    stop_reason=stop,
                    model=done.model,
                    content=done.content,
                    detail=done.detail,
                    tokens_per_s=done.tokens_per_s,
                    done_reason=done.done_reason,
                )
                return
            rounds += 1
            msgs.append(
                {
                    "role": "assistant",
                    "content": "".join(text),
                    "tool_calls": [
                        {"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls
                    ],
                }
            )
            for call in calls:
                yield ToolStarted(
                    call.id, call.name, self.executor.describe(call.name, call.arguments)
                )
                out = await self.executor.execute(call.name, call.arguments, ctx)
                r = out.result
                content = (
                    wrap_untrusted(r.content, r.source_url or call.name, self.max_chars)
                    if r.untrusted and not r.error
                    else r.content
                )
                msgs.append(self._tool_message(call, content))
                if not r.error:
                    self.found += [(call.name, s) for s in r.sources]
                    acted = acted or out.decision == "approved"  # an L2 action ran
                yield ToolFinished(
                    call.id, call.name, out.decision, r.summary, r.error, out.duration_ms
                )

    @property
    def sources(self) -> list[Source]:
        return pick_sources(self.found)
