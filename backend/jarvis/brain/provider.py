"""The provider interface between the Bridge and a language model."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol

# A message in Messages-API shape: {"role": "user"|"assistant", "content": str | list[dict]}.
# Within a tool turn (never stored in a session) two more shapes appear:
#   {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "arguments"}]}
#   {"role": "tool", "tool_call_id": str, "name": str, "content": str}
Message = dict[str, Any]
ToolSpec = dict[str, Any]  # {"type": "function", "function": {name, description, parameters}}


@dataclass(frozen=True)
class Usage:
    # For Ollama: input_tokens = prompt_eval_count, output_tokens = eval_count.
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    # Per-attempt breakdown when a server-side fallback ran: [(model, Usage), ...].
    iterations: tuple[tuple[str | None, Usage], ...] = ()

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
        }


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: Any  # normally a dict; validated by the tool executor, never trusted


@dataclass(frozen=True)
class Done:
    usage: Usage
    # Normalised stop reason: end_turn | max_tokens | refusal | tool_use | ... (Claude
    # vocabulary). tool_use: run the ToolCalls just yielded, then call again.
    stop_reason: str | None
    model: str
    # Assistant content to store in history (already safe to send back to the API).
    # Empty means "store the streamed text as a plain string".
    content: list[dict[str, Any]] = field(default_factory=list)
    # Extra human-readable detail for non-normal stop reasons (e.g. refusal category).
    detail: str | None = None
    # Generation speed (output tokens / generation seconds), when the provider reports it.
    tokens_per_s: float | None = None
    # The provider's raw stop reason when it differs in vocabulary (Ollama: stop | length).
    done_reason: str | None = None


@dataclass(frozen=True)
class Error:
    code: str
    message: str


BrainEvent = TextDelta | ToolCall | Done | Error


@dataclass(frozen=True)
class ProviderHealth:
    provider: str
    model: str
    # None = not checked for this provider (e.g. Claude: no network call in /health).
    reachable: bool | None
    model_present: bool | None
    credential_present: bool | None = None
    load_error: str | None = None  # the model failed to load (Ollama, ADR-0009 addendum)

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "provider": self.provider,
            "model": self.model,
            "reachable": self.reachable,
            "model_present": self.model_present,
        }
        if self.credential_present is not None:
            d["credential_present"] = self.credential_present
        if self.load_error is not None:
            d["load_error"] = self.load_error
        return d


class LLMProvider(Protocol):
    name: str  # "ollama" | "claude"
    model: str
    paid: bool  # True: cost meter and daily spend cap apply

    def stream_chat(
        self,
        messages: list[Message],
        *,
        cancel: asyncio.Event,
        tools: list[ToolSpec] | None = None,
        think: bool | None = None,
        context: str | None = None,
    ) -> AsyncIterator[BrainEvent]:
        """Stream one assistant turn. Must stop promptly once ``cancel`` is set.

        ``context`` is per-turn system text (the <memory> block, ADR-0010), sent after the
        fixed prefix and the date line so the cached prefix stays the same.

        ``think`` overrides the provider's thinking setting for this turn (None = its
        default); thinking text is never yielded as TextDelta.

        With ``tools``, the model may yield ToolCall events and end with
        ``Done(stop_reason="tool_use")``."""
        ...

    async def health(self) -> ProviderHealth:
        """Cheap status check: no generation, no model load, no secret values."""
        ...
