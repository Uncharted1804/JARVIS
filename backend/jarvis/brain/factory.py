"""Pick the brain at startup from ``llm.provider`` (ADR-0005: default "ollama")."""

from __future__ import annotations

import importlib.util

from jarvis.brain.provider import LLMProvider
from jarvis.config import Settings


class ProviderConfigError(ValueError):
    """The configured provider can't be started; the message says how to fix it."""


def make_provider(settings: Settings) -> LLMProvider:
    llm = settings.llm
    system_prompt = settings.load_system_prompt()
    try:
        # Worked tool examples only for a provider that takes tools (the Claude one doesn't yet).
        examples = settings.load_persona_examples(with_tools=llm.provider == "ollama")
    except ValueError as e:
        raise ProviderConfigError(f"persona examples: {e}") from e
    if llm.provider == "ollama":
        from jarvis.brain.ollama_provider import OllamaProvider

        return OllamaProvider(
            model=llm.model,
            system_prompt=system_prompt,
            examples=examples,
            base_url=llm.base_url,
            think=llm.think,
            num_ctx=llm.num_ctx,
            keep_alive=llm.keep_alive,
            request_timeout_s=llm.request_timeout_s,
        )
    if llm.provider == "claude":
        if importlib.util.find_spec("anthropic") is None:
            raise ProviderConfigError(
                'llm.provider = "claude" needs the optional extra: run `uv sync --extra claude`'
            )
        if not llm.model.startswith("claude-"):
            raise ProviderConfigError(
                f'llm.provider = "claude" needs a Claude model in llm.model '
                f'(e.g. "claude-opus-5-5"), got {llm.model!r}'
            )
        from jarvis.brain.claude import ClaudeProvider

        return ClaudeProvider(
            model=llm.model,
            effort=llm.effort,
            max_tokens=llm.max_tokens,
            system_prompt=system_prompt,
            examples=examples,
        )
    raise ProviderConfigError(f"unknown llm.provider {llm.provider!r}")
