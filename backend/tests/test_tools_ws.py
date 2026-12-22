"""Phase 3a over the WebSocket: tool events, sources, approvals, Stop, capabilities."""

from __future__ import annotations

import asyncio
import json
import threading

from jarvis.brain.provider import Done, TextDelta, ToolCall, Usage
from jarvis.config import PermissionsConfig
from jarvis.tools.web import GetTimeTool, OpenUrlTool, WebSearchTool
from tests.conftest import FakeProvider, auth, new_session, recv_until, ws_connect
from tests.test_tools import FakeSearch

MEMORY_TOOLS = ("memory_save", "memory_search", "memory_forget")


def _done(reason: str = "end_turn") -> Done:
    return Done(usage=Usage(10, 5), stop_reason=reason, model="qwen3:8b", done_reason="stop")


def _greet(ws) -> None:
    assert ws.receive_json()["type"] == "hello"
    assert ws.receive_json()["state"] == "idle"
    assert ws.receive_json()["type"] == "voice.listening_mode"


def _is_done(m: dict) -> bool:
    return m["type"] == "chat.done"


def _audit(settings) -> list[dict]:
    return [
        json.loads(line)
        for f in sorted(settings.audit.dir.glob("*.jsonl"))
        for line in f.read_text(encoding="utf-8").splitlines()
    ]


def _open_round(url: str = "https://youtube.com") -> list:
    return [ToolCall("c1", "open_url", {"url": url}), _done("tool_use")]


class _SlowSearch(FakeSearch):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.cancelled = threading.Event()

    async def search(self, query: str, max_results: int):
        self.started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return []


def test_search_turn_streams_tool_events_then_sources(make_client) -> None:
    p = FakeProvider(
        rounds=[
            [ToolCall("c1", "web_search", {"query": "dune 3 leaks"}), _done("tool_use")],
            [TextDelta("Variety's reporting a rumour."), _done()],
        ]
    )
    c = make_client(p, tools=[WebSearchTool(FakeSearch()), GetTimeTool()])
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "any dune 3 leaks?"})
        msgs = recv_until(ws, _is_done)
    types = [m["type"] for m in msgs]
    started = next(m for m in msgs if m["type"] == "tool_started")
    assert started["label"] == "Searching the web: dune 3 leaks" and started["tool"] == "web_search"
    fin = next(m for m in msgs if m["type"] == "tool_finished")
    assert fin["decision"] == "allowed" and fin["summary"] == "Searched: dune 3 leaks"
    assert {"v": 1, "type": "state", "state": "executing", "session_id": sid} in msgs
    src = next(m for m in msgs if m["type"] == "sources")
    assert src["sources"][0] == {"title": "Dune 3 leak", "url": "https://variety.com/dune"}
    assert types.index("tool_started") < types.index("tool_finished") < types.index("chat.delta")
    assert types.index("sources") < types.index("chat.done")
    # Only the final answer is stored; the tool exchange is not.
    s = c.app.state.store.get(sid)
    assert [m["role"] for m in s.messages] == ["user", "assistant"]


def test_no_tool_turn_has_no_tool_events(make_client) -> None:
    p = FakeProvider(rounds=[[TextDelta("391."), _done()]])
    c = make_client(p)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "17 times 23?"})
        msgs = recv_until(ws, _is_done)
    assert not {"tool_started", "sources", "approval_request"} & {m["type"] for m in msgs}
    assert {t["function"]["name"] for t in p.tools_seen[0]} == {
        "web_search",
        "web_fetch",
        "get_time",
        "open_url",
        *MEMORY_TOOLS,
    }


def _approval_turn(make_client, settings, answer):
    opened: list[str] = []
    p = FakeProvider(rounds=[_open_round(), [TextDelta("Opened."), _done()]])
    c = make_client(p, tools=[OpenUrlTool(opener=opened.append)])
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "open youtube.com"})
        req = recv_until(ws, lambda m: m["type"] == "approval_request")[-1]
        answer(ws, req)
        msgs = recv_until(ws, _is_done)
    return req, msgs, opened, p


def test_l2_approved_runs(make_client, settings) -> None:
    req, msgs, opened, _ = _approval_turn(
        make_client,
        settings,
        lambda ws, r: ws.send_json({"type": "approval_response", "id": r["id"], "approve": True}),
    )
    assert req["tool"] == "open_url" and req["level"] == "L2" and req["after_untrusted"] is False
    assert req["args"] == {"url": "https://youtube.com"} and req["timeout_s"] == 60
    assert opened == ["https://youtube.com"]
    assert next(m for m in msgs if m["type"] == "tool_finished")["decision"] == "approved"


def test_l2_denied_does_not_run(make_client, settings) -> None:
    _, msgs, opened, p = _approval_turn(
        make_client,
        settings,
        lambda ws, r: ws.send_json({"type": "approval_response", "id": r["id"], "approve": False}),
    )
    assert opened == []
    assert next(m for m in msgs if m["type"] == "tool_finished")["decision"] == "denied"
    # The turn ends with a fixed line: the model (scripted here to say "Opened.") isn't
    # asked again, so it can't claim the page opened.
    assert len(p.calls) == 1
    assert "".join(m["text"] for m in msgs if m["type"] == "chat.delta") == "Okay, I've left it."


def test_approval_timeout_is_deny(make_client, settings) -> None:
    settings.permissions = PermissionsConfig.model_construct(approval_timeout_s=0.2)
    _, msgs, opened, p = _approval_turn(make_client, settings, lambda ws, r: None)
    assert opened == []
    assert next(m for m in msgs if m["type"] == "tool_finished")["decision"] == "timeout"
    shown = "".join(m["text"] for m in msgs if m["type"] == "chat.delta")
    assert shown == "No answer, so I've left it." and len(p.calls) == 1


def test_unknown_or_foreign_approval_ids_are_ignored_and_audited(make_client, settings) -> None:
    settings.permissions = PermissionsConfig.model_construct(approval_timeout_s=0.5)
    opened: list[str] = []
    p = FakeProvider(rounds=[_open_round(), [TextDelta("Ok."), _done()]])
    c = make_client(p, tools=[OpenUrlTool(opener=opened.append)])
    sid = new_session(c)
    with ws_connect(c) as ws, ws_connect(c) as other:
        _greet(ws)
        _greet(other)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "open youtube.com"})
        req = recv_until(ws, lambda m: m["type"] == "approval_request")[-1]
        # Another Face tries to approve this socket's request; then a made-up id.
        other.send_json({"type": "approval_response", "id": req["id"], "approve": True})
        ws.send_json({"type": "approval_response", "id": "made-up", "approve": True})
        msgs = recv_until(ws, _is_done)
    assert opened == []
    assert next(m for m in msgs if m["type"] == "tool_finished")["decision"] == "timeout"
    ignored = [r for r in _audit(settings) if r["event"] == "tool.approval_ignored"]
    assert len(ignored) == 2


def test_disconnect_during_approval_is_deny(make_client, settings) -> None:
    opened: list[str] = []
    p = FakeProvider(rounds=[_open_round(), [TextDelta("Ok."), _done()]])
    c = make_client(p, tools=[OpenUrlTool(opener=opened.append)])
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "open youtube.com"})
        recv_until(ws, lambda m: m["type"] == "approval_request")
    s = c.app.state.store.get(sid)
    for _ in range(200):
        if not s.busy:
            break
        threading.Event().wait(0.01)
    assert not s.busy and opened == []


def test_stop_during_a_search_cancels_cleanly(make_client, settings) -> None:
    search = _SlowSearch()
    p = FakeProvider(
        rounds=[
            [ToolCall("c1", "web_search", {"query": "x"}), _done("tool_use")],
            [TextDelta("never"), _done()],
        ]
    )
    c = make_client(p, tools=[WebSearchTool(search)])
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "search"})
        recv_until(ws, lambda m: m["type"] == "tool_started")
        assert search.started.wait(2)
        ws.send_json({"type": "chat.cancel", "session_id": sid})
        msgs = recv_until(ws, _is_done)
        assert msgs[-1]["stop_reason"] == "cancelled"
        assert search.cancelled.wait(2)
        # The session is usable again.
        p.rounds = [[TextDelta("Back."), _done()]]
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "hi"})
        assert recv_until(ws, _is_done)[-1]["stop_reason"] == "end_turn"
    assert len(p.calls) == 2  # the cancelled turn never reached its second round
    assert any(r.get("decision") == "cancelled" for r in _audit(settings))


def test_capabilities_needs_token_and_lists_levels(make_client) -> None:
    c = make_client()
    assert c.get("/capabilities").status_code == 401
    body = c.get("/capabilities", headers=auth()).json()
    caps = {t["name"]: t for t in body["tools"]}
    assert set(caps) == {"web_search", "web_fetch", "get_time", "open_url", *MEMORY_TOOLS}
    assert caps["open_url"]["level"] == "L2" and caps["web_search"]["data_sent"].startswith(
        "the search query"
    )
    assert body["max_rounds"] == 4


def test_tools_can_be_switched_off(make_client, settings) -> None:
    settings.tools = settings.tools.model_copy(update={"enabled": ["get_time"]})
    p = FakeProvider(rounds=[[TextDelta("Hi."), _done()]])
    c = make_client(p)
    caps = {t["name"]: t["enabled"] for t in c.get("/capabilities", headers=auth()).json()["tools"]}
    assert caps == {
        "web_search": False,
        "web_fetch": False,
        "get_time": True,
        "open_url": False,
        **dict.fromkeys(MEMORY_TOOLS, False),
    }
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "hi"})
        recv_until(ws, _is_done)
    assert [t["function"]["name"] for t in p.tools_seen[0]] == ["get_time"]


def test_approval_response_validation(make_client) -> None:
    c = make_client()
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "approval_response", "id": "", "approve": True})
        assert ws.receive_json()["code"] == "bad_message"
        ws.send_json({"type": "approval_response", "id": "x", "approve": "yes please"})
        assert ws.receive_json()["code"] == "bad_message"
