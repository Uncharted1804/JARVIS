"""OllamaProvider through the real `ollama` library, against a mocked httpx transport.

No Ollama server needed: `ollama.AsyncClient(host, **kwargs)` forwards kwargs to
`httpx.AsyncClient`, so a `MockTransport` sees exactly what the library would send.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json

import httpx
import ollama
import pytest

from jarvis.brain.factory import ProviderConfigError, make_provider
from jarvis.brain.ollama_provider import OllamaProvider, map_exception, tokens_per_second
from jarvis.brain.provider import Done, Error, TextDelta
from jarvis.config import Settings


def _ndjson(chunks: list[dict]) -> bytes:
    return "".join(json.dumps(c) + "\n" for c in chunks).encode()


def _chunks(parts: list[str], *, thinking: list[str] | None = None, done_reason: str = "stop"):
    out = []
    for t in thinking or []:
        out.append(
            {
                "model": "qwen3:8b",
                "message": {"role": "assistant", "content": "", "thinking": t},
                "done": False,
            }
        )
    for p in parts:
        out.append(
            {"model": "qwen3:8b", "message": {"role": "assistant", "content": p}, "done": False}
        )
    out.append(
        {
            "model": "qwen3:8b",
            "message": {"role": "assistant", "content": ""},
            "done": True,
            "done_reason": done_reason,
            "prompt_eval_count": 57,
            "prompt_eval_duration": 20_000_000,
            "eval_count": 120,
            "eval_duration": 2_000_000_000,
            "total_duration": 2_100_000_000,
        }
    )
    return out


def _provider(handler, **kw) -> OllamaProvider:
    client = ollama.AsyncClient(
        host="http://127.0.0.1:11434", transport=httpx.MockTransport(handler)
    )
    return OllamaProvider(
        model=kw.pop("model", "qwen3:8b"),
        system_prompt="You are JARVIS.",
        client=client,
        health_client=client,
        **kw,
    )


def _stream_handler(chunks, seen: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen["path"] = request.url.path
            seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, headers={"content-type": "application/x-ndjson"}, content=_ndjson(chunks)
        )

    return handler


async def _collect(p: OllamaProvider, cancel: asyncio.Event | None = None) -> list:
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "text", "text": "Hello."}]},
        {"role": "user", "content": "again"},
    ]
    return [ev async for ev in p.stream_chat(history, cancel=cancel or asyncio.Event())]


# ---- streaming -------------------------------------------------------------------------


async def test_request_shape_streaming_and_done_metrics() -> None:
    seen: dict = {}
    p = _provider(_stream_handler(_chunks(["Good ", "evening, ", "sir."]), seen))
    events = await _collect(p)

    assert seen["path"] == "/api/chat"
    body = seen["body"]
    assert body["model"] == "qwen3:8b"
    assert body["stream"] is True
    assert body["think"] is False
    assert body["keep_alive"] == "10m"
    assert body["options"] == {"num_ctx": 8192}
    # system prompt first, then today's date; stored block content flattened to text
    clock = body["messages"][1]
    assert clock["role"] == "system" and clock["content"].startswith("Current date and time: ")
    assert body["messages"][:1] + body["messages"][2:] == [
        {"role": "system", "content": "You are JARVIS."},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "Hello."},
        {"role": "user", "content": "again"},
    ]

    assert [e.text for e in events if isinstance(e, TextDelta)] == ["Good ", "evening, ", "sir."]
    done = events[-1]
    assert isinstance(done, Done)
    assert done.usage.input_tokens == 57 and done.usage.output_tokens == 120
    assert done.tokens_per_s == pytest.approx(60.0)  # 120 tokens / 2.0 s
    assert done.done_reason == "stop" and done.stop_reason == "end_turn"
    assert done.model == "qwen3:8b"
    assert done.content == []  # stored as plain text by the Bridge


async def test_length_done_reason_maps_to_max_tokens() -> None:
    p = _provider(_stream_handler(_chunks(["cut"], done_reason="length")))
    done = (await _collect(p))[-1]
    assert done.stop_reason == "max_tokens" and done.done_reason == "length"


async def test_thinking_text_is_never_part_of_the_answer() -> None:
    p = _provider(
        _stream_handler(_chunks(["The answer."], thinking=["secret ", "reasoning"])), think=True
    )
    events = await _collect(p)
    deltas = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert deltas == "The answer."
    assert "reasoning" not in deltas


def test_tokens_per_second_math() -> None:
    assert tokens_per_second(120, 2_000_000_000) == 60.0
    assert tokens_per_second(1, 3_000_000_000) == 0.3
    assert tokens_per_second(0, 1_000) is None
    assert tokens_per_second(10, 0) is None
    assert tokens_per_second(None, None) is None


async def test_cancel_stops_iteration_and_closes_stream() -> None:
    p = _provider(_stream_handler(_chunks([f"w{i} " for i in range(200)])))
    cancel = asyncio.Event()
    got = []
    async for ev in p.stream_chat([{"role": "user", "content": "hi"}], cancel=cancel):
        got.append(ev)
        if len(got) == 3:
            cancel.set()
    assert len(got) == 3
    assert not any(isinstance(e, (Done, Error)) for e in got)


async def test_task_cancellation_propagates_and_closes() -> None:
    gate = asyncio.Event()

    async def slow_body():
        yield _ndjson(_chunks(["first "])[:1])
        await gate.wait()  # never set: a model that keeps "thinking"
        yield b""

    def handler(request):
        return httpx.Response(
            200, headers={"content-type": "application/x-ndjson"}, content=slow_body()
        )

    p = _provider(handler)
    got: list = []

    async def consume():
        async for ev in p.stream_chat([{"role": "user", "content": "hi"}], cancel=asyncio.Event()):
            got.append(ev)

    t = asyncio.create_task(consume())
    for _ in range(100):
        if got:
            break
        await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(t, timeout=2)
    assert [e.text for e in got] == ["first "]


# ---- error mapping ---------------------------------------------------------------------


async def _single_error(handler, **kw) -> Error:
    events = await _collect(_provider(handler, **kw))
    assert len(events) == 1 and isinstance(events[0], Error), events
    return events[0]


async def test_unreachable_maps_to_llm_unavailable() -> None:
    def handler(request):
        raise httpx.ConnectError("connection refused")

    err = await _single_error(handler)
    assert err.code == "llm_unavailable"
    assert err.message == "Ollama isn't running. Start the Ollama app and try again."


async def test_model_not_found_maps_to_model_missing() -> None:
    def handler(request):
        return httpx.Response(404, json={"error": "model 'does-not-exist' not found"})

    err = await _single_error(handler, model="does-not-exist")
    assert err.code == "model_missing"
    assert err.message == "Model does-not-exist isn't downloaded. Run: ollama pull does-not-exist"


async def test_timeout_maps_to_llm_timeout() -> None:
    def handler(request):
        raise httpx.ReadTimeout("slow")

    assert (await _single_error(handler)).code == "llm_timeout"


async def test_server_error_maps_to_llm_error_without_internals() -> None:
    def handler(request):
        return httpx.Response(500, json={"error": "CUDA out of memory sk-testABCDEFGHIJKLMNOP"})

    err = await _single_error(handler)
    assert err.code == "llm_error"
    assert "sk-testABCDEFGHIJKLMNOP" not in err.message
    assert "Traceback" not in err.message


async def test_error_inside_stream_maps_to_llm_error() -> None:
    def handler(request):
        return httpx.Response(
            200,
            headers={"content-type": "application/x-ndjson"},
            content=_ndjson([{"error": "runner crashed"}]),
        )

    assert (await _single_error(handler)).code == "llm_error"


def test_map_exception_builtin_connection_error() -> None:
    assert map_exception(ConnectionError("x"), "qwen3:8b").code == "llm_unavailable"
    assert map_exception(RuntimeError("x"), "qwen3:8b").code == "llm_error"


# ---- health ----------------------------------------------------------------------------


def _tags_handler(names: list[str]):
    def handler(request):
        assert request.url.path == "/api/tags"  # never /api/chat or /api/generate
        return httpx.Response(200, json={"models": [{"name": n, "model": n} for n in names]})

    return handler


async def test_health_model_present() -> None:
    h = await _provider(_tags_handler(["qwen3:8b", "llama3.1:latest"])).health()
    assert h.as_dict() == {
        "provider": "ollama",
        "model": "qwen3:8b",
        "reachable": True,
        "model_present": True,
    }


async def test_health_model_missing_and_latest_tag() -> None:
    assert (await _provider(_tags_handler(["llama3.1:latest"])).health()).model_present is False
    p = _provider(_tags_handler(["llama3.1:latest"]), model="llama3.1")
    assert (await p.health()).model_present is True


async def test_health_unreachable() -> None:
    def handler(request):
        raise httpx.ConnectError("refused")

    h = await _provider(handler).health()
    assert h.reachable is False and h.model_present is None


# ---- factory ---------------------------------------------------------------------------


def test_factory_default_is_ollama() -> None:
    p = make_provider(Settings())
    assert isinstance(p, OllamaProvider)
    assert p.name == "ollama" and p.paid is False and p.model == "qwen3:8b"


def test_factory_claude_requires_claude_model() -> None:
    with pytest.raises(ProviderConfigError):
        make_provider(Settings(llm={"provider": "claude", "model": "qwen3:8b"}))


def test_factory_claude() -> None:
    s = Settings(llm={"provider": "claude", "model": "claude-opus-5-5"})
    if importlib.util.find_spec("anthropic") is None:
        with pytest.raises(ProviderConfigError, match="uv sync --extra claude"):
            make_provider(s)
    else:
        p = make_provider(s)
        assert p.name == "claude" and p.paid is True


# ---- tool calling (Phase 3a) -------------------------------------------------------------

_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web.",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        },
    }
]


async def test_tool_calls_stream_as_events_and_end_with_tool_use() -> None:
    chunks = [
        {
            "model": "qwen3:8b",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"function": {"name": "web_search", "arguments": {"query": "dune 3"}}}
                ],
            },
            "done": False,
        },
        *_chunks([]),
    ]
    seen: dict = {}
    p = _provider(_stream_handler(chunks, seen))
    evs = [
        ev
        async for ev in p.stream_chat(
            [{"role": "user", "content": "any dune 3 leaks?"}], cancel=asyncio.Event(), tools=_TOOLS
        )
    ]
    from jarvis.brain.provider import ToolCall

    calls = [e for e in evs if isinstance(e, ToolCall)]
    assert len(calls) == 1 and calls[0].name == "web_search"
    assert calls[0].arguments == {"query": "dune 3"} and calls[0].id.startswith("call_")
    assert isinstance(evs[-1], Done) and evs[-1].stop_reason == "tool_use"
    assert seen["body"]["tools"] == _TOOLS


async def test_tool_exchange_is_sent_in_ollama_shape() -> None:
    seen: dict = {}
    p = _provider(_stream_handler(_chunks(["Variety says so."]), seen))
    history = [
        {"role": "user", "content": "any dune 3 leaks?"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "name": "web_search", "arguments": {"query": "dune 3"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "web_search", "content": "1. Leak"},
    ]
    evs = [ev async for ev in p.stream_chat(history, cancel=asyncio.Event(), tools=_TOOLS)]
    assert evs[-1].stop_reason == "end_turn"
    msgs = seen["body"]["messages"]
    assert msgs[-2]["tool_calls"] == [
        {"function": {"name": "web_search", "arguments": {"query": "dune 3"}}}
    ]
    assert msgs[-1] == {"role": "tool", "content": "1. Leak", "tool_name": "web_search"}


async def test_no_tools_key_without_tools() -> None:
    seen: dict = {}
    p = _provider(_stream_handler(_chunks(["Hi."]), seen))
    [ev async for ev in p.stream_chat([{"role": "user", "content": "hi"}], cancel=asyncio.Event())]
    assert not seen["body"].get("tools")


async def test_every_request_carries_the_current_date_after_the_fixed_prefix() -> None:
    import datetime as dt

    seen: dict = {}
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30), "IST")
    p = _provider(_stream_handler(_chunks(["ok"]), seen))
    p._now = lambda: dt.datetime(2026, 12, 18, 14, 3, tzinfo=ist)
    await _collect(p)
    assert seen["body"]["messages"][1] == {
        "role": "system",
        "content": "Current date and time: Friday 18 December 2026, 14:03, IST (UTC+05:30).",
    }


async def test_think_override_per_turn_and_thinking_text_is_dropped() -> None:
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        lines = [
            {
                "model": "qwen3:8b",
                "done": False,
                "message": {"role": "assistant", "content": "", "thinking": "secret plan"},
            },
            {
                "model": "qwen3:8b",
                "done": False,
                "message": {"role": "assistant", "content": "Answer."},
            },
            {
                "model": "qwen3:8b",
                "done": True,
                "done_reason": "stop",
                "message": {"role": "assistant", "content": ""},
            },
        ]
        return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines))

    p = _provider(handler)
    events = [
        ev
        async for ev in p.stream_chat(
            [{"role": "user", "content": "q"}], cancel=asyncio.Event(), think=True
        )
    ]
    assert seen["body"]["think"] is True
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["Answer."]


# ---- model-load retry (Phase 3a.1) ---------------------------------------------------------

CUDA = {
    "error": "llama runner process has terminated: CUDA error: shared object initialization failed"
}


class _Audit:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def write(self, event: str, **fields) -> None:
        self.events.append((event, fields))


def _sleeps() -> tuple[list[float], object]:
    waits: list[float] = []

    async def sleep(s: float) -> None:
        waits.append(s)

    return waits, sleep


async def test_load_error_is_retried_once_after_2_s_and_then_streams() -> None:
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, json=CUDA)
        return httpx.Response(
            200, headers={"content-type": "application/x-ndjson"}, content=_ndjson(_chunks(["Hi."]))
        )

    waits, sleep = _sleeps()
    audit = _Audit()
    p = _provider(handler, sleep=sleep, audit=audit)
    events = await _collect(p)
    assert calls["n"] == 2 and waits == [2.0]
    assert [e.text for e in events if isinstance(e, TextDelta)] == ["Hi."]
    assert isinstance(events[-1], Done) and p.load_error is None
    assert audit.events == [
        ("brain.load_retry", {"model": "qwen3:8b", "attempts": 2, "ok": True, "wait_ms": 2000})
    ]


async def test_load_error_twice_gives_the_error_and_sets_the_health_banner() -> None:
    calls = {"n": 0}

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:8b", "model": "qwen3:8b"}]})
        calls["n"] += 1
        return httpx.Response(500, json=CUDA)

    waits, sleep = _sleeps()
    audit = _Audit()
    p = _provider(handler, sleep=sleep, audit=audit)
    events = await _collect(p)
    assert calls["n"] == 2 and waits == [2.0]
    assert len(events) == 1 and isinstance(events[0], Error)
    assert events[0] == map_exception(ollama.ResponseError(CUDA["error"], 500), "qwen3:8b")
    assert audit.events[-1][1]["ok"] is False
    h = (await p.health()).as_dict()
    assert h["load_error"].startswith("Ollama couldn't load the model on the GPU")


async def test_no_retry_after_tokens_were_sent() -> None:
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        body = _ndjson(_chunks(["Partial "])[:1]) + (json.dumps(CUDA) + "\n").encode()
        return httpx.Response(200, headers={"content-type": "application/x-ndjson"}, content=body)

    waits, sleep = _sleeps()
    events = await _collect(_provider(handler, sleep=sleep))
    assert calls["n"] == 1 and waits == []
    assert isinstance(events[0], TextDelta) and isinstance(events[-1], Error)


async def test_other_errors_are_not_retried() -> None:
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(500, json={"error": "something else broke"})

    waits, sleep = _sleeps()
    err = await _single_error(handler, sleep=sleep)
    assert calls["n"] == 1 and waits == [] and err.code == "llm_error"


async def test_warmup_retries_a_load_error_once() -> None:
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, json=CUDA)
        return httpx.Response(200, json=_chunks([""])[-1])

    waits, sleep = _sleeps()
    audit = _Audit()
    p = _provider(handler, sleep=sleep, audit=audit)
    await p.warmup()
    assert calls["n"] == 2 and waits == [2.0] and audit.events[-1][1]["ok"] is True
