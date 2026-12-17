"""ClaudeProvider through the real SDK, against a mocked HTTP transport (no network).

The Claude provider is optional and dormant (ADR-0005). These tests skip cleanly unless
the extra is installed: `uv sync --extra claude`.
"""

from __future__ import annotations

import asyncio
import json

import pytest

anthropic = pytest.importorskip("anthropic")
httpx2 = pytest.importorskip("httpx2")

from jarvis.brain.claude import ClaudeProvider, map_exception  # noqa: E402
from jarvis.brain.provider import Done, Error, TextDelta  # noqa: E402


def _sse(events: list[dict]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _stream_events(text_parts: list[str], stop_reason: str = "end_turn") -> list[dict]:
    msg = {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 120,
            "output_tokens": 1,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
    }
    ev: list[dict] = [{"type": "message_start", "message": msg}]
    ev.append(
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        }
    )
    ev.append(
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig123"},
        }
    )
    ev.append({"type": "content_block_stop", "index": 0})
    ev.append(
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}}
    )
    for t in text_parts:
        ev.append(
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": t}}
        )
    ev.append({"type": "content_block_stop", "index": 1})
    ev.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": 42},
        }
    )
    ev.append({"type": "message_stop"})
    return ev


def _provider(handler) -> ClaudeProvider:
    client = anthropic.AsyncAnthropic(
        api_key="sk-ant-test-fake",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        max_retries=0,
    )
    return ClaudeProvider(
        model="claude-opus-5-5",
        effort="medium",
        max_tokens=16000,
        system_prompt="You are JARVIS.",
        client=client,
    )


async def _collect(p: ClaudeProvider, cancel: asyncio.Event | None = None) -> list:
    return [
        ev
        async for ev in p.stream_chat(
            [{"role": "user", "content": "hi"}], cancel=cancel or asyncio.Event()
        )
    ]


async def test_request_shape_and_streaming() -> None:
    seen: dict = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(request.url)
        seen["beta"] = request.headers.get("anthropic-beta", "")
        seen["body"] = json.loads(request.content)
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(_stream_events(["Good ", "evening."])),
        )

    events = await _collect(_provider(handler))

    body = seen["body"]
    assert body["model"] == "claude-opus-5-5"
    assert body["max_tokens"] == 16000
    assert body["stream"] is True
    assert body["output_config"] == {"effort": "medium"}
    assert body["fallbacks"] == "default"
    assert body["thinking"]["type"] == "adaptive"
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "server-side-fallback-2026-07-01" in seen["beta"]
    assert "thinking-binding-controls-2026-08-01" in seen["beta"]

    deltas = [e.text for e in events if isinstance(e, TextDelta)]
    assert deltas == ["Good ", "evening."]
    done = events[-1]
    assert isinstance(done, Done)
    assert done.stop_reason == "end_turn"
    assert done.usage.input_tokens == 120 and done.usage.output_tokens == 42
    # history content keeps the thinking block (with signature) and the text
    assert [b["type"] for b in done.content] == ["thinking", "text"]
    assert done.content[1]["text"] == "Good evening."


async def test_max_tokens_stop_reason_is_reported() -> None:
    def handler(request):
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(_stream_events(["cut"], stop_reason="max_tokens")),
        )

    done = (await _collect(_provider(handler)))[-1]
    assert isinstance(done, Done) and done.stop_reason == "max_tokens"


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "auth_failed"),
        (429, "rate_limited"),
        (529, "overloaded"),
        (400, "bad_request"),
        (500, "api_error"),
    ],
)
async def test_http_errors_map_to_safe_codes(status: int, code: str) -> None:
    def handler(request):
        return httpx2.Response(
            status,
            json={"type": "error", "error": {"type": "x", "message": "boom sk-ant-test-leak"}},
        )

    events = await _collect(_provider(handler))
    assert len(events) == 1 and isinstance(events[0], Error)
    assert events[0].code == code
    assert "sk-ant-test-leak" not in events[0].message


async def test_connection_error_maps() -> None:
    def handler(request):
        raise httpx2.ConnectError("no route")

    events = await _collect(_provider(handler))
    assert isinstance(events[0], Error) and events[0].code == "connection"


async def test_cancel_stops_stream() -> None:
    def handler(request):
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(_stream_events([f"w{i} " for i in range(50)])),
        )

    cancel = asyncio.Event()
    p = _provider(handler)
    got = []
    async for ev in p.stream_chat([{"role": "user", "content": "hi"}], cancel=cancel):
        got.append(ev)
        if len(got) == 3:
            cancel.set()
    assert len(got) == 3
    assert not any(isinstance(e, Done) for e in got)


def test_missing_credential_maps_to_clear_error() -> None:
    err = map_exception(TypeError("Could not resolve authentication method. Expected one of"))
    assert err.code == "no_credential"
    assert "ant auth login" in err.message


async def test_credential_check_and_health_without_network(monkeypatch, tmp_path) -> None:
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path))  # empty: no profile
    p = ClaudeProvider(model="claude-opus-5-5", effort="medium", max_tokens=10, system_prompt="x")
    assert p.credential_present() is False
    h = await p.health()
    assert h.as_dict() == {
        "provider": "claude",
        "model": "claude-opus-5-5",
        "reachable": None,
        "model_present": None,
        "credential_present": False,
    }
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-fake")
    assert p.credential_present() is True
