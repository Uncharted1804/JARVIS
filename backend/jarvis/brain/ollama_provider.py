"""OllamaProvider: streams one assistant turn from a local Ollama server (ADR-0005).

Uses the official ``ollama`` library's ``AsyncClient``. Only loopback servers are
allowed (enforced in config). Cancel closes the streaming HTTP response, which makes
Ollama stop generating.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import ollama

from jarvis.brain.provider import (
    BrainEvent,
    Done,
    Error,
    Message,
    ProviderHealth,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
)
from jarvis.clock import format_now, local_now
from jarvis.redact import redact
from jarvis.sessions import estimate_tokens, fit_context

log = logging.getLogger(__name__)

# Context kept free for the reply when trimming old messages to fit num_ctx.
REPLY_RESERVE_TOKENS = 1024

_UNAVAILABLE_MSG = "Ollama isn't running. Start the Ollama app and try again."

# Ollama's done_reason -> the Claude-style stop_reason the Bridge/UI already speak.
_STOP_REASON = {"stop": "end_turn", "length": "max_tokens"}


# Ollama failing to load the model onto the GPU (seen once: "CUDA error: shared object
# initialization failed"). A chat that fails this way before any token is retried once.
_LOAD_ERROR = re.compile(
    r"cuda error|shared object initiali[sz]ation failed|failed to load model|unable to load"
    r"|error loading model|model failed to load|llama runner process (?:has )?(?:terminated|"
    r"exited)|runner process (?:has )?(?:terminated|exited)",
    re.IGNORECASE,
)
LOAD_RETRY_S = 2.0
LOAD_FAILED_BANNER = (
    "Ollama couldn't load the model on the GPU. Try again; if it keeps happening, restart Ollama."
)


def is_load_error(e: BaseException) -> bool:
    return isinstance(e, ollama.ResponseError) and bool(_LOAD_ERROR.search(str(e.error)))


def model_missing_message(model: str) -> str:
    return f"Model {model} isn't downloaded. Run: ollama pull {model}"


def _with_tag(name: str) -> str:
    return name if ":" in name else f"{name}:latest"


def _text_of(content: Any) -> str:
    """Flatten stored content (str or Claude-style blocks) to plain text for Ollama."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return str(content)


def _to_ollama(m: Message) -> dict[str, Any]:
    """A stored or in-turn message in the shape the ollama library sends (verified against
    ollama 0.6.5: Message.tool_calls[].function.{name, arguments}; role "tool" with
    tool_name)."""
    out: dict[str, Any] = {"role": m["role"], "content": _text_of(m.get("content", ""))}
    if m.get("tool_calls"):
        out["tool_calls"] = [
            {"function": {"name": c["name"], "arguments": c.get("arguments") or {}}}
            for c in m["tool_calls"]
        ]
    if m["role"] == "tool":
        out["tool_name"] = m.get("name", "")
    return out


def tokens_per_second(eval_count: int | None, eval_duration_ns: int | None) -> float | None:
    if not eval_count or not eval_duration_ns:
        return None
    return round(eval_count / (eval_duration_ns / 1e9), 1)


def map_exception(e: BaseException, model: str) -> Error:
    """Map library/transport exceptions to safe, actionable user-facing errors."""
    if isinstance(e, ollama.ResponseError):
        text = str(e.error).lower()
        if e.status_code == 404 or ("model" in text and "not found" in text):
            return Error("model_missing", model_missing_message(model))
        return Error("llm_error", f"Ollama returned an error: {redact(str(e.error))[:200]}")
    if isinstance(e, httpx.TimeoutException):
        return Error("llm_timeout", "The local model took too long to respond. Try again.")
    # Non-streaming calls raise the builtin ConnectionError; streaming ones raise httpx's.
    if isinstance(e, (ConnectionError, httpx.ConnectError, httpx.RemoteProtocolError)):
        return Error("llm_unavailable", _UNAVAILABLE_MSG)
    return Error("llm_error", "Unexpected error from the local model. See the Bridge log.")


class OllamaProvider:
    name = "ollama"
    paid = False

    def __init__(
        self,
        *,
        model: str,
        system_prompt: str,
        examples: list[Message] | None = None,
        base_url: str = "http://127.0.0.1:11434",
        think: bool = False,
        num_ctx: int = 8192,
        keep_alive: str = "10m",
        request_timeout_s: float = 120.0,
        client: ollama.AsyncClient | None = None,
        health_client: ollama.AsyncClient | None = None,
        now: Callable[[], dt.datetime] = local_now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        audit: Any = None,
    ) -> None:
        self.model = model
        self.system_prompt = system_prompt
        # Style examples: sent after the system prompt on every request, never trimmed.
        self.examples = list(examples or [])
        self._now = now
        self._sleep = sleep
        self.audit = audit  # brain.load_retry (counts only); the app sets it
        # Set when a chat failed to load the model twice; /health shows it as a banner
        # until a chat works again.
        self.load_error: str | None = None
        self.base_url = base_url
        self.think = think
        self.num_ctx = num_ctx
        self.keep_alive = keep_alive
        # kwargs are passed to httpx.AsyncClient; the read timeout bounds silence between
        # chunks (first-token latency includes loading the model into VRAM).
        self._client = client or ollama.AsyncClient(
            host=base_url, timeout=httpx.Timeout(request_timeout_s, connect=5.0)
        )
        self._health_client = health_client or ollama.AsyncClient(
            host=base_url, timeout=httpx.Timeout(3.0)
        )

    @property
    def _prefix(self) -> list[Message]:
        return [{"role": "system", "content": self.system_prompt}, *self.examples]

    def _clock(self) -> Message:
        """Today's date and time, on every request. It follows the fixed prefix so the
        prefix stays cached in Ollama when the minute changes."""
        return {
            "role": "system",
            "content": f"Current date and time: {format_now(self._now())}.",
        }

    def _turn_prefix(self, context: str | None) -> list[Message]:
        extra: list[Message] = [{"role": "system", "content": context}] if context else []
        return [*self._prefix, self._clock(), *extra]

    def _history_budget(
        self, tools: list[ToolSpec] | None = None, context: str | None = None
    ) -> int:
        """Tokens left for the conversation once the prefix, the memory block, the tool
        definitions and a reply are allowed for."""
        tool_tokens = len(json.dumps(tools)) // 3 if tools else 0
        fixed = estimate_tokens(self._turn_prefix(context))
        return self.num_ctx - fixed - tool_tokens - REPLY_RESERVE_TOKENS

    def _messages(
        self,
        messages: list[Message],
        tools: list[ToolSpec] | None = None,
        context: str | None = None,
    ) -> list[dict[str, Any]]:
        history = fit_context(messages, self._history_budget(tools, context))
        if len(history) < len(messages):
            log.info(
                "context: dropped %d old messages to fit num_ctx", len(messages) - len(history)
            )
        return [_to_ollama(m) for m in (*self._turn_prefix(context), *history)]

    async def warmup(self, tools: list[ToolSpec] | None = None) -> None:
        """Load the model and pre-fill the system prompt + examples (1 output token), so
        the first real request neither loads the model nor re-reads the fixed prefix.
        Uses the same num_ctx (and tool definitions, which are part of the prompt) as
        chats: a different num_ctx would reload the model. A model-load failure is retried
        once after LOAD_RETRY_S, as in stream_chat."""
        for attempt in (1, 2):
            try:
                await self._client.chat(
                    model=self.model,
                    messages=self._messages([{"role": "user", "content": "Hi"}], tools),
                    tools=tools or None,
                    stream=False,
                    think=self.think,
                    keep_alive=self.keep_alive,
                    options={"num_ctx": self.num_ctx, "num_predict": 1},
                )
            except Exception as e:
                if attempt == 2 or not is_load_error(e):
                    if attempt == 2:
                        self.load_error = LOAD_FAILED_BANNER
                        self._audit_retry(ok=False)
                    raise
                log.warning("ollama warm-up: the model failed to load; retrying once")
                await self._sleep(LOAD_RETRY_S)
                continue
            if attempt == 2:
                self._audit_retry(ok=True)
            self.load_error = None
            return

    async def unload(self) -> None:
        """Unload the model now (Ollama's documented way: an empty generate request with
        keep_alive 0). The next request loads it again. Ollama's settings are untouched."""
        await self._client.generate(model=self.model, keep_alive=0)

    async def structured(
        self, system: str, user: str, schema: dict[str, Any], *, num_predict: int = 96
    ) -> dict[str, Any] | None:
        """One focused JSON answer (ADR-0010): `format` = the JSON schema, think off,
        temperature 0, a short num_predict. Same model and num_ctx as chat, so Ollama
        never reloads. None on any failure (callers then do nothing)."""
        try:
            r = await self._client.chat(
                model=self.model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                format=schema,
                stream=False,
                think=False,
                keep_alive=self.keep_alive,
                options={"num_ctx": self.num_ctx, "num_predict": num_predict, "temperature": 0},
            )
            out = json.loads(r.message.content or "")
            return out if isinstance(out, dict) else None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.info("structured call failed: %s", type(e).__name__)
            return None

    async def health(self) -> ProviderHealth:
        """Reachability + whether the model is pulled, via /api/tags (does not load it)."""
        try:
            listing = await self._health_client.list()
        except Exception as e:
            log.info("ollama health: unreachable (%s)", type(e).__name__)
            return ProviderHealth(self.name, self.model, reachable=False, model_present=None)
        names = {_with_tag(m.model or m.name or "") for m in listing.models}
        present = _with_tag(self.model) in names
        return ProviderHealth(
            self.name, self.model, reachable=True, model_present=present, load_error=self.load_error
        )

    def _audit_retry(self, ok: bool) -> None:
        if self.audit is not None:
            self.audit.write(
                "brain.load_retry",
                model=self.model,
                attempts=2,
                ok=ok,
                wait_ms=int(LOAD_RETRY_S * 1000),
            )

    async def stream_chat(
        self,
        messages: list[Message],
        *,
        cancel: asyncio.Event,
        tools: list[ToolSpec] | None = None,
        think: bool | None = None,
        context: str | None = None,
    ) -> AsyncIterator[BrainEvent]:
        final: ollama.ChatResponse | None = None
        calls: list[ToolCall] = []
        retried = False
        while True:
            stream: AsyncIterator[ollama.ChatResponse] | None = None
            sent = False  # a token or tool call went out: never retry after that
            retry = False
            try:
                stream = await self._client.chat(
                    model=self.model,
                    messages=self._messages(messages, tools, context),
                    tools=tools or None,
                    stream=True,
                    think=self.think if think is None else think,
                    keep_alive=self.keep_alive,
                    options={"num_ctx": self.num_ctx},
                )
                async for part in stream:
                    if cancel.is_set():
                        return
                    # Thinking arrives in message.thinking (think=true) and is dropped here:
                    # never shown, spoken or stored.
                    text = part.message.content if part.message else None
                    if text:
                        sent = True
                        yield TextDelta(text)
                    for tc in (part.message.tool_calls if part.message else None) or []:
                        call = ToolCall(
                            id=f"call_{uuid.uuid4().hex[:12]}",
                            name=tc.function.name,
                            arguments=dict(tc.function.arguments or {}),
                        )
                        calls.append(call)
                        sent = True
                        yield call
                    if part.done:
                        final = part
                        break
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if is_load_error(e) and not sent and not retried and not cancel.is_set():
                    retry = True
                    log.warning("ollama: the model failed to load; retrying once")
                else:
                    err = map_exception(e, self.model)
                    log.warning("ollama request failed: %s (%s)", err.code, type(e).__name__)
                    if is_load_error(e) and retried:
                        self.load_error = LOAD_FAILED_BANNER
                        self._audit_retry(ok=False)
                    yield err
                    return
            finally:
                # Close the HTTP response now (not at GC) so Ollama stops generating.
                aclose = getattr(stream, "aclose", None)
                if aclose is not None:
                    try:
                        await aclose()
                    except Exception:
                        log.debug("ollama stream close failed", exc_info=True)
            if not retry:
                break
            retried = True
            await self._sleep(LOAD_RETRY_S)
            if cancel.is_set():
                return
        if retried and final is not None:
            self._audit_retry(ok=True)
        if final is not None:
            self.load_error = None

        if final is None:
            if cancel.is_set():
                return
            yield Error("llm_error", "The local model ended the reply unexpectedly.")
            return
        yield Done(
            usage=Usage(
                input_tokens=final.prompt_eval_count or 0,
                output_tokens=final.eval_count or 0,
            ),
            stop_reason="tool_use"
            if calls
            else _STOP_REASON.get(final.done_reason or "", final.done_reason),
            done_reason=final.done_reason,
            model=final.model or self.model,
            tokens_per_s=tokens_per_second(final.eval_count, final.eval_duration),
        )
