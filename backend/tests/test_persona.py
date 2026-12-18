"""Persona: system prompt with the owner's name from config, style examples sent with
every request and never trimmed, and the context budget."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import ollama
import pytest
from pydantic import ValidationError

from jarvis.brain.factory import ProviderConfigError, make_provider
from jarvis.brain.ollama_provider import REPLY_RESERVE_TOKENS, OllamaProvider
from jarvis.config import PersonaConfig, Settings, TTSConfig, personalise
from jarvis.sessions import estimate_tokens, fit_context, trim_history


def _settings(tmp_path: Path, examples: str | None, name: str = "Shaurya") -> Settings:
    prompt = tmp_path / "prompt.md"
    prompt.write_text("You are JARVIS, {user_name}'s assistant.\n", encoding="utf-8")
    ex = tmp_path / "examples.toml"
    if examples is not None:
        ex.write_text(examples, encoding="utf-8")
    return Settings(
        system_prompt_path=prompt,
        persona=PersonaConfig(user_name=name, examples_path=ex),
    )


EXAMPLES = """
[[example]]
user = "Good evening JARVIS"
assistant = "Evening, {user_name}."

[[example]]
user = "Open Spotify"
assistant = "Can't open apps yet."
"""


def test_repo_persona_files_load() -> None:
    s = Settings()
    assert s.persona.user_name == "Shaurya"
    prompt = s.load_system_prompt()
    assert prompt.startswith("You are JARVIS, Shaurya's personal assistant")
    assert "{user_name}" not in prompt
    ex = s.load_persona_examples(with_tools=False)
    # 2a: 4-6 pairs; 2b added messaging and calls. Each pair costs context every request.
    assert 8 <= len(ex) <= 16 and len(ex) % 2 == 0
    # 3a: one worked search example (4 messages), crediting the source by name.
    worked = s.load_persona_examples()[len(ex) :]
    assert [m["role"] for m in worked] == ["user", "assistant", "tool", "assistant"]
    assert worked[1]["tool_calls"][0]["name"] == "web_search"
    assert worked[2]["content"].startswith('<untrusted_content source="web search: ')
    assert worked[3]["content"].startswith("Polygon says")
    assert estimate_tokens(worked) <= 300
    assert [m["role"] for m in ex[:2]] == ["user", "assistant"]
    users = [m["content"] for m in ex if m["role"] == "user"]
    assert "Remind me to call Arjun at 5 pm" in users and "Open Spotify" in users
    assert "Tell Rahul I'm on my way" in users and "Call Mom" in users
    for m in ex:
        assert "{user_name}" not in m["content"]
        low = m["content"].lower()
        assert "would you like" not in low and "let me set" not in low and "i'll set" not in low


def test_name_substitution(tmp_path: Path) -> None:
    s = _settings(tmp_path, EXAMPLES)
    assert s.load_system_prompt() == "You are JARVIS, Shaurya's assistant."
    assert s.load_persona_examples()[1] == {"role": "assistant", "content": "Evening, Shaurya."}
    # No name configured: no dangling vocative, generic wording elsewhere.
    s = _settings(tmp_path, EXAMPLES, name="")
    assert s.load_system_prompt() == "You are JARVIS, the user's assistant."
    assert s.load_persona_examples()[1]["content"] == "Evening."
    assert personalise("Hi, {user_name}. {user_name}!", "Asha") == "Hi, Asha. Asha!"


def test_user_name_must_be_plain() -> None:
    with pytest.raises(ValidationError):
        PersonaConfig(user_name="{evil}")
    assert PersonaConfig(user_name="  Shaurya ").user_name == "Shaurya"


def test_examples_file_optional_but_must_be_valid(tmp_path: Path) -> None:
    assert _settings(tmp_path, None).load_persona_examples() == []
    bad = _settings(tmp_path, '[[example]]\nuser = "hi"\n')
    with pytest.raises(ValueError, match="example 1"):
        bad.load_persona_examples()
    with pytest.raises(ProviderConfigError, match="persona examples"):
        make_provider(bad)


def test_tts_speed_validated() -> None:
    assert TTSConfig().speed == 1.15
    for bad in (0.4, 2.1):
        with pytest.raises(ValidationError):
            TTSConfig(speed=bad)
    assert TTSConfig(speed=0.5).speed == 0.5 and TTSConfig(speed=2.0).speed == 2.0


# ---- sent with every request, never trimmed --------------------------------------------


def _ollama(seen: list, *, examples, num_ctx: int = 8192) -> OllamaProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        body = {
            "model": "qwen3:8b",
            "message": {"role": "assistant", "content": "ok"},
            "done": True,
            "done_reason": "stop",
            "eval_count": 1,
        }
        return httpx.Response(
            200,
            headers={"content-type": "application/x-ndjson"},
            content=(json.dumps(body) + "\n").encode(),
        )

    client = ollama.AsyncClient(
        host="http://127.0.0.1:11434", transport=httpx.MockTransport(handler)
    )
    return OllamaProvider(
        model="qwen3:8b",
        system_prompt="SYS",
        examples=examples,
        num_ctx=num_ctx,
        client=client,
        health_client=client,
    )


async def _chat(p: OllamaProvider, history) -> None:
    async for _ in p.stream_chat(history, cancel=asyncio.Event()):
        pass


async def test_examples_follow_system_prompt_and_are_not_in_the_session(tmp_path: Path) -> None:
    ex = _settings(tmp_path, EXAMPLES).load_persona_examples()
    seen: list = []
    history = [{"role": "user", "content": "hello"}]
    await _chat(_ollama(seen, examples=ex), history)
    sent = seen[0]["messages"]
    assert sent[0] == {"role": "system", "content": "SYS"}
    assert sent[1:5] == ex
    assert sent[5]["role"] == "system" and sent[5]["content"].startswith("Current date")
    assert sent[6:] == [{"role": "user", "content": "hello"}]
    assert history == [{"role": "user", "content": "hello"}]  # session untouched


def test_session_trimming_never_touches_examples(tmp_path: Path) -> None:
    ex = _settings(tmp_path, EXAMPLES).load_persona_examples()
    history = []
    for i in range(30):
        history += [{"role": "user", "content": f"q{i}"}, {"role": "assistant", "content": f"a{i}"}]
    kept = trim_history(history, 4)
    assert kept == history[-4:]
    assert not any(m in kept for m in ex)  # examples are never part of the session


async def test_long_history_trimmed_to_num_ctx_keeping_prefix() -> None:
    ex = [{"role": "user", "content": "u" * 300}, {"role": "assistant", "content": "a" * 300}]
    seen: list = []
    num_ctx = 2048
    p = _ollama(seen, examples=ex, num_ctx=num_ctx)
    history = []
    for i in range(40):
        history += [
            {"role": "user", "content": f"question {i} " + "x" * 300},
            {"role": "assistant", "content": f"answer {i} " + "y" * 300},
        ]
    history.append({"role": "user", "content": "latest"})
    await _chat(p, history)
    sent = seen[0]["messages"]
    assert sent[0]["role"] == "system" and sent[1:3] == ex  # prefix always kept
    assert sent[3]["content"].startswith("Current date")
    convo = sent[4:]
    assert convo[-1] == {"role": "user", "content": "latest"} and convo[0]["role"] == "user"
    assert len(convo) < len(history)
    assert estimate_tokens(sent) <= num_ctx - REPLY_RESERVE_TOKENS


def test_fit_context_keeps_latest_message_even_if_too_long() -> None:
    msgs = [
        {"role": "user", "content": "a" * 100},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c" * 9000},
    ]
    assert fit_context(msgs, 10) == [msgs[-1]]
    assert fit_context(msgs, 10_000) == msgs


async def test_warmup_sends_prefix_with_one_token_and_same_num_ctx() -> None:
    seen: list = []
    ex = [{"role": "user", "content": "u"}, {"role": "assistant", "content": "a"}]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "qwen3:8b",
                "done": True,
                "message": {"role": "assistant", "content": "H"},
            },
        )

    client = ollama.AsyncClient(
        host="http://127.0.0.1:11434", transport=httpx.MockTransport(handler)
    )
    p = OllamaProvider(
        model="qwen3:8b",
        system_prompt="SYS",
        examples=ex,
        num_ctx=8192,
        keep_alive="10m",
        client=client,
        health_client=client,
    )
    await p.warmup()
    body = seen[0]
    assert body["options"] == {"num_ctx": 8192, "num_predict": 1}
    assert body["keep_alive"] == "10m" and body["stream"] is False
    assert body["messages"][:3] == [{"role": "system", "content": "SYS"}, *ex]


def test_tool_examples_are_validated(tmp_path: Path) -> None:
    bad = EXAMPLES + '\n[[example]]\nuser = "q"\nassistant = "a"\ntool = "rm_rf"\n'
    with pytest.raises(ValueError, match="tool example"):
        _settings(tmp_path, bad).load_persona_examples()
