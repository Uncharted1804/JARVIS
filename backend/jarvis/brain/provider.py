"""The provider interface between the Bridge and a language model."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol

# A message in Messages-API shape: {"role": "user"|"assistant", "content": str | list[dict]}.
Message = dict[str, Any]


@dataclass(frozen=True)
class Usage:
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
class Done:
    usage: Usage
    stop_reason: str | None
    model: str
    # Assistant content to store in history (already safe to send back to the API).
    content: list[dict[str, Any]] = field(default_factory=list)
    # Extra human-readable detail for non-normal stop reasons (e.g. refusal category).
    detail: str | None = None


@dataclass(frozen=True)
class Error:
    code: str
    message: str


BrainEvent = TextDelta | Done | Error


class LLMProvider(Protocol):
    model: str

    def stream_chat(
        self, messages: list[Message], *, cancel: asyncio.Event
    ) -> AsyncIterator[BrainEvent]:
        """Stream one assistant turn. Must stop promptly once ``cancel`` is set."""
        ...

    def credential_present(self) -> bool:
        """Whether a credential can be resolved, without a network call or exposing it."""
        ...
