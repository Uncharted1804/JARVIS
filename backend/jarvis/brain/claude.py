"""ClaudeProvider: streams one assistant turn through the official ``anthropic`` SDK.

The client is built with no key argument, so the SDK resolves the credential itself
(``ANTHROPIC_API_KEY`` / ``ANTHROPIC_AUTH_TOKEN`` env vars, then an ``ant auth login``
profile). The credential value never passes through JARVIS code.

Optional and dormant (ADR-0005): implemented and tested against a mocked transport, not
verified live, not used by default. ``anthropic`` is an optional extra
(``uv sync --extra claude``) and is imported lazily, so this module imports without it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from jarvis.brain.provider import (
    BrainEvent,
    Done,
    Error,
    Message,
    ProviderHealth,
    TextDelta,
    ToolSpec,
    Usage,
)
from jarvis.redact import redact

if TYPE_CHECKING:
    import anthropic

log = logging.getLogger(__name__)

# server-side-fallback: on a policy refusal the API retries on a server-chosen model.
# thinking-binding-controls: lets us ask the API to drop (not reject) thinking blocks
# whose prefix changed, which happens when we trim old turns from a long session.
BETAS = ["server-side-fallback-2026-07-01", "thinking-binding-controls-2026-08-01"]

_NO_CREDENTIAL_MSG = (
    "No Claude credential found. Run `ant auth login` (or set ANTHROPIC_API_KEY as a "
    "user environment variable), then restart JARVIS."
)

# Model-internal block types that must not be echoed back from before a fallback boundary.
_PRE_FALLBACK_DROP = {"thinking", "redacted_thinking", "tool_use"}


def history_content(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Make a response's content safe to send back as an assistant turn.

    After a mid-output server-side fallback, thinking/tool_use blocks from before the last
    ``fallback`` block are omitted; the ``fallback`` block itself stays in place.
    """
    last_fb = max((i for i, b in enumerate(blocks) if b.get("type") == "fallback"), default=-1)
    out = []
    for i, b in enumerate(blocks):
        if i < last_fb and b.get("type") in _PRE_FALLBACK_DROP:
            continue
        out.append(b)
    return out


def _usage_from(u: Any) -> Usage:
    iterations: list[tuple[str | None, Usage]] = []
    for it in getattr(u, "iterations", None) or []:
        if getattr(it, "type", None) not in ("message", "fallback_message"):
            continue
        iterations.append(
            (
                getattr(it, "model", None),
                Usage(
                    input_tokens=it.input_tokens or 0,
                    output_tokens=it.output_tokens or 0,
                    cache_read_input_tokens=it.cache_read_input_tokens or 0,
                    cache_creation_input_tokens=it.cache_creation_input_tokens or 0,
                ),
            )
        )
    return Usage(
        input_tokens=u.input_tokens or 0,
        output_tokens=u.output_tokens or 0,
        cache_read_input_tokens=u.cache_read_input_tokens or 0,
        cache_creation_input_tokens=u.cache_creation_input_tokens or 0,
        iterations=tuple(iterations),
    )


def map_exception(e: BaseException) -> Error:
    """Map SDK exceptions to safe, user-facing errors (most specific first)."""
    import anthropic

    if isinstance(e, TypeError) and "Could not resolve authentication method" in str(e):
        return Error("no_credential", _NO_CREDENTIAL_MSG)
    if isinstance(e, anthropic.CredentialsError):
        return Error("no_credential", _NO_CREDENTIAL_MSG)
    if isinstance(e, anthropic.AuthenticationError):
        return Error(
            "auth_failed",
            "Claude rejected the credential (401). Sign in again with `ant auth login` or "
            "check ANTHROPIC_API_KEY.",
        )
    if isinstance(e, anthropic.PermissionDeniedError):
        return Error("permission_denied", "This credential is not allowed to use that model.")
    if isinstance(e, anthropic.RateLimitError):
        return Error("rate_limited", "Claude API rate limit reached. Wait a moment and retry.")
    if isinstance(e, anthropic.OverloadedError):
        return Error("overloaded", "Claude is overloaded right now. Try again shortly.")
    if isinstance(e, anthropic.BadRequestError):
        return Error("bad_request", f"Claude API rejected the request: {redact(e.message)[:300]}")
    if isinstance(e, anthropic.APITimeoutError):
        return Error("timeout", "The request to Claude timed out.")
    if isinstance(e, anthropic.APIConnectionError):
        return Error("connection", "Could not reach the Claude API. Check the network.")
    if isinstance(e, anthropic.APIStatusError):
        kind = getattr(e, "type", None) or e.status_code
        return Error("api_error", f"Claude API error ({kind}). Try again.")
    return Error("internal", "Unexpected error while talking to Claude. See the Bridge log.")


class ClaudeProvider:
    name = "claude"
    paid = True

    def __init__(
        self,
        *,
        model: str,
        effort: str,
        max_tokens: int,
        system_prompt: str,
        examples: list[Message] | None = None,
        client: anthropic.AsyncAnthropic | None = None,
    ) -> None:
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.system_prompt = system_prompt
        self.examples = list(examples or [])  # style examples, sent before the conversation
        self._client = client

    def _get_client(self) -> anthropic.AsyncAnthropic:
        if self._client is None:
            import anthropic

            self._client = anthropic.AsyncAnthropic()
        return self._client

    def credential_present(self) -> bool:
        try:
            import anthropic

            c = anthropic.AsyncAnthropic()
        except Exception:
            return False
        return bool(c.api_key or c.auth_token or getattr(c, "credentials", None))

    async def health(self) -> ProviderHealth:
        # No network call: reachability and model access are only known on a real request.
        return ProviderHealth(
            self.name,
            self.model,
            reachable=None,
            model_present=None,
            credential_present=self.credential_present(),
        )

    def _request(self, messages: list[Message], context: str | None = None) -> dict[str, Any]:
        # The per-turn memory block follows the cached prefix (it changes every turn).
        extra = [{"type": "text", "text": context}] if context else []
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            # Stable prefix with a cache breakpoint. (Prompts under the model's minimum
            # cacheable length simply don't cache; that is harmless.)
            "system": [
                {
                    "type": "text",
                    "text": self.system_prompt,
                    "cache_control": {"type": "ephemeral"},
                },
                *extra,
            ],
            "messages": [*self.examples, *messages],
            "output_config": {"effort": self.effort},
            "thinking": {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            },
            "betas": BETAS,
            "fallbacks": "default",
        }

    _warned_tools = False

    async def stream_chat(
        self,
        messages: list[Message],
        *,
        cancel: asyncio.Event,
        tools: list[ToolSpec] | None = None,
        think: bool | None = None,  # ignored: the dormant provider uses its own effort setting
        context: str | None = None,
    ) -> AsyncIterator[BrainEvent]:
        if tools and not ClaudeProvider._warned_tools:
            # Dormant provider (ADR-0005): tool mapping is not built; it answers without.
            ClaudeProvider._warned_tools = True
            log.warning("claude provider: tools are not supported yet; answering without")
        try:
            client = self._get_client()
            async with client.beta.messages.stream(**self._request(messages, context)) as stream:
                async for event in stream:
                    if cancel.is_set():
                        return  # leaving the context manager closes the HTTP stream
                    if event.type == "content_block_delta" and event.delta.type == "text_delta":
                        yield TextDelta(event.delta.text)
                if cancel.is_set():
                    return
                final = await stream.get_final_message()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # mapped to a safe message; details only in the local log
            err = map_exception(e)
            log.warning("claude request failed: %s (%s)", err.code, type(e).__name__)
            yield err
            return

        detail = None
        if final.stop_reason == "refusal":
            sd = getattr(final, "stop_details", None)
            category = getattr(sd, "category", None) if sd else None
            detail = f"Claude declined this request (category: {category or 'unspecified'})."
        content = [
            b.model_dump(mode="json", by_alias=True, exclude_none=True) for b in final.content
        ]
        yield Done(
            usage=_usage_from(final.usage),
            stop_reason=final.stop_reason,
            model=final.model,
            content=history_content(content),
            detail=detail,
        )
