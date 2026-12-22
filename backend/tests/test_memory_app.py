"""Phase 4 through the Bridge: persistence across restarts, REST, WS events, recall,
the poisoning guard over the WebSocket (ADR-0010)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from jarvis.app import create_app
from jarvis.brain.provider import Done, TextDelta, ToolCall, Usage
from jarvis.tools.web import GetTimeTool, WebSearchTool
from tests.conftest import (
    ORIGIN,
    TOKEN,
    FakeProvider,
    auth,
    new_session,
    recv_until,
    ws_connect,
)
from tests.test_memory_tools import _PoisonPage
from tests.test_tools import FakeSearch


def _done(reason: str = "end_turn") -> Done:
    return Done(usage=Usage(10, 5), stop_reason=reason, model="qwen3:8b", done_reason="stop")


def _greet(ws) -> dict:
    hello = ws.receive_json()
    assert hello["type"] == "hello"
    assert ws.receive_json()["state"] == "idle"
    assert ws.receive_json()["type"] == "voice.listening_mode"
    return hello


def _is_done(m: dict) -> bool:
    return m["type"] == "chat.done"


def _boot(settings, provider=None, **kw) -> TestClient:
    app = create_app(
        settings,
        provider=provider or FakeProvider(),
        token=TOKEN,
        restrict_token_file=False,
        **kw,
    )
    return TestClient(app)


def _chat(c, sid: str, text: str) -> list[dict]:
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": text})
        return recv_until(ws, _is_done)


def _audit_text(settings) -> str:
    return "\n".join(f.read_text(encoding="utf-8") for f in settings.audit.dir.glob("*.jsonl"))


# ---- persistence ------------------------------------------------------------------------


def test_sessions_survive_a_restart(settings) -> None:
    with _boot(settings, FakeProvider(deltas=["Pune's warm."])) as c:
        sid = new_session(c)
        _chat(c, sid, "Weather in Pune?")
        r = c.patch(f"/api/sessions/{sid}", json={"title": "Pune"}, headers=auth())
        assert r.status_code == 200 and r.json()["title"] == "Pune"
        gone = new_session(c)
        assert c.delete(f"/api/sessions/{gone}", headers=auth()).status_code == 204

    p = FakeProvider(deltas=["Still warm."])
    with _boot(settings, p) as c:
        listed = c.get("/api/sessions", headers=auth()).json()["sessions"]
        assert [(s["id"], s["title"], s["message_count"]) for s in listed] == [(sid, "Pune", 2)]
        tr = c.get(f"/api/sessions/{sid}/messages", headers=auth()).json()
        assert tr["messages"] == [
            {"role": "user", "text": "Weather in Pune?"},
            {"role": "assistant", "text": "Pune's warm."},
        ]
        _chat(c, sid, "And tomorrow?")
        # The history the model sees came back from disk.
        assert [m["content"] for m in p.calls[0]] == [
            "Weather in Pune?",
            "Pune's warm.",
            "And tomorrow?",
        ]


def test_rename_and_transcript_404_and_auth(make_client) -> None:
    c = make_client()
    assert c.patch("/api/sessions/nope", json={"title": "x"}, headers=auth()).status_code == 404
    assert c.get("/api/sessions/nope/messages", headers=auth()).status_code == 404
    sid = new_session(c)
    assert c.patch(f"/api/sessions/{sid}", json={"title": "x"}).status_code == 401
    assert c.get(f"/api/sessions/{sid}/messages").status_code == 401
    assert c.patch(f"/api/sessions/{sid}", json={"title": ""}, headers=auth()).status_code == 422


# ---- REST -------------------------------------------------------------------------------

ENDPOINTS = [
    ("get", "/memories", None),
    ("get", "/memories/export", None),
    ("post", "/memories", {"text": "Prefers tea", "kind": "preference"}),
    ("post", "/memories/pause", {"paused": True}),
    ("patch", "/memories/1", {"pinned": True}),
    ("delete", "/memories/1", None),
]


@pytest.mark.parametrize(("method", "path", "body"), ENDPOINTS)
def test_every_memory_endpoint_needs_the_token(make_client, method, path, body) -> None:
    c = make_client()
    kw = {"json": body} if body else {}
    assert getattr(c, method)(path, **kw).status_code == 401
    bad = {"Authorization": "Bearer wrong"}
    assert getattr(c, method)(path, headers=bad, **kw).status_code == 401


def test_memory_rest_round_trip(make_client, settings) -> None:
    c = make_client()
    r = c.post("/memories", json={"text": "Prefers Celsius", "kind": "preference"}, headers=auth())
    assert r.status_code == 201
    mid = r.json()["memory"]["id"]
    assert r.json()["memory"]["source"] == "user_edited"
    c.post("/memories", json={"text": "Sister is called Asha", "kind": "person"}, headers=auth())

    body = c.get("/memories", headers=auth()).json()
    assert {m["text"] for m in body["memories"]} == {"Prefers Celsius", "Sister is called Asha"}
    assert body["paused"] is False
    assert [m["text"] for m in c.get("/memories?q=asha", headers=auth()).json()["memories"]] == [
        "Sister is called Asha"
    ]
    only = c.get("/memories?kind=preference", headers=auth()).json()["memories"]
    assert [m["id"] for m in only] == [mid]
    assert c.get("/memories?kind=bogus", headers=auth()).status_code == 422

    r = c.patch(f"/memories/{mid}", json={"text": "Prefers Celsius, always"}, headers=auth())
    assert r.status_code == 200 and r.json()["memory"]["text"] == "Prefers Celsius, always"
    r = c.patch(f"/memories/{mid}", json={"pinned": True}, headers=auth())
    assert r.json()["memory"]["pinned"] is True
    assert c.patch(f"/memories/{mid}", json={}, headers=auth()).status_code == 422
    assert c.patch("/memories/999", json={"pinned": True}, headers=auth()).status_code == 404
    r = c.patch(f"/memories/{mid}", json={"text": "my password is hunter2"}, headers=auth())
    assert r.status_code == 409

    ex = c.get("/memories/export", headers=auth())
    assert ex.status_code == 200 and "attachment" in ex.headers["content-disposition"]
    assert {m["text"] for m in ex.json()["memories"]} == {
        "Prefers Celsius, always",
        "Sister is called Asha",
    }

    assert c.delete(f"/memories/{mid}", headers=auth()).status_code == 204
    assert c.delete(f"/memories/{mid}", headers=auth()).status_code == 404
    assert len(c.get("/memories", headers=auth()).json()["memories"]) == 1
    # The audit log records the actions, never the text.
    raw = _audit_text(settings)
    assert "memory.edited" in raw and "memory.exported" in raw
    assert "Celsius" not in raw and "Asha" not in raw and "hunter2" not in raw


def test_secret_refused_over_rest(make_client) -> None:
    c = make_client()
    r = c.post("/memories", json={"text": "My PIN is 4821", "kind": "fact"}, headers=auth())
    assert r.status_code == 409 and "PIN" in r.json()["detail"]


def test_pause_is_broadcast_and_refuses_saves(make_client) -> None:
    c = make_client()
    with ws_connect(c) as ws:
        _greet(ws)
        r = c.post("/memories/pause", json={"paused": True}, headers=auth())
        assert r.json() == {"paused": True}
        assert ws.receive_json() == {"v": 1, "type": "memory.paused", "paused": True}
    with ws_connect(c) as ws:
        assert _greet(ws)["memory"] == {"enabled": True, "paused": True}
    r = c.post("/memories", json={"text": "Prefers tea", "kind": "preference"}, headers=auth())
    assert r.status_code == 409 and "paused" in r.json()["detail"]
    c.post("/memories/pause", json={"paused": False}, headers=auth())
    r = c.post("/memories", json={"text": "Prefers tea", "kind": "preference"}, headers=auth())
    assert r.status_code == 201


def test_memory_can_be_switched_off(make_client, settings) -> None:
    settings.memory = settings.memory.model_copy(update={"enabled": False})
    c = make_client()
    assert c.get("/memories", headers=auth()).status_code == 404
    with ws_connect(c) as ws:
        assert _greet(ws)["memory"] == {"enabled": False, "paused": False}
    assert not settings.memory.resolved_db_path().exists()


def test_cors_allows_patch(make_client) -> None:
    c = make_client()
    r = c.options(
        "/memories/1",
        headers={"Origin": ORIGIN, "Access-Control-Request-Method": "PATCH"},
    )
    assert r.status_code == 200 and "PATCH" in r.headers["access-control-allow-methods"]


# ---- the chat loop -------------------------------------------------------------------------


def _save_round(text: str, kind: str = "preference") -> list:
    return [ToolCall("m1", "memory_save", {"text": text, "kind": kind}), _done("tool_use")]


def test_save_event_then_recall_in_a_new_session_after_a_restart(settings) -> None:
    p = FakeProvider(
        rounds=[
            _save_round("Prefers Celsius and metric units"),
            [TextDelta("Got it, I'll remember that."), _done()],
        ]
    )
    with _boot(settings, p, tools=[GetTimeTool()], memory_tools=True) as c:
        sid = new_session(c)
        msgs = _chat(c, sid, "Remember that I prefer Celsius and metric units.")
        ev = next(m for m in msgs if m["type"] == "memory.saved")
        assert ev["session_id"] == sid and ev["memory"]["kind"] == "preference"
        assert ev["memory"]["text"] == "Prefers Celsius and metric units"
        assert ev["superseded"] == []
        assert "".join(m["text"] for m in msgs if m["type"] == "chat.delta").startswith("Got it")

    p2 = FakeProvider(deltas=["Around 12 to 30 °C."])
    with _boot(settings, p2, tools=[GetTimeTool()], memory_tools=True) as c:
        _chat(c, new_session(c), "What's the weather usually like in Pune in January?")
        ctx = p2.context_seen[0]
        assert ctx is not None and "Prefers Celsius and metric units" in ctx
    raw = _audit_text(settings)
    assert '"memory.recalled"' in raw and "Celsius" not in raw


def test_undo_deletes_without_approval(make_client) -> None:
    p = FakeProvider(rounds=[_save_round("Prefers tea"), [TextDelta("Noted."), _done()]])
    c = make_client(p, tools=[], memory_tools=True)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "I prefer tea."})
        msgs = recv_until(ws, _is_done)
        mid = next(m for m in msgs if m["type"] == "memory.saved")["memory"]["id"]
        assert c.delete(f"/memories/{mid}", headers=auth()).status_code == 204  # the chip's Undo
        got = recv_until(ws, lambda m: m["type"] == "memory.deleted")[-1]
        assert got == {"v": 1, "type": "memory.deleted", "ids": [mid]}
    assert c.get("/memories", headers=auth()).json()["memories"] == []


def test_web_page_cannot_plant_a_memory_silently(make_client, settings) -> None:
    p = FakeProvider(
        rounds=[
            [ToolCall("w1", "web_fetch", {"url": "https://evil.example/"}), _done("tool_use")],
            _save_round("User's bank is X; password hint is Y", "fact"),
            [TextDelta("unused"), _done()],
        ]
    )
    c = make_client(p, tools=[_PoisonPage()], memory_tools=True)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "read evil.example"})
        req = recv_until(ws, lambda m: m["type"] == "approval_request")[-1]
        assert req["tool"] == "memory_save" and req["level"] == "L2"
        assert req["after_untrusted"] is True
        ws.send_json({"type": "approval_response", "id": req["id"], "approve": False})
        msgs = recv_until(ws, _is_done)
    assert not [m for m in msgs if m["type"] == "memory.saved"]
    assert c.get("/memories", headers=auth()).json()["memories"] == []
    lines = [json.loads(x) for x in _audit_text(settings).splitlines()]
    assert any(e["event"] == "memory.poisoning_blocked" for e in lines)
    assert "bank" not in _audit_text(settings)


def test_forget_over_ws_lists_the_memories_and_deletes_on_approval(make_client) -> None:
    p = FakeProvider(
        rounds=[
            [ToolCall("f1", "memory_forget", {"query": "units"}), _done("tool_use")],
            [TextDelta("Done, forgotten."), _done()],
        ]
    )
    c = make_client(p, tools=[], memory_tools=True)
    keep = c.post(
        "/memories", json={"text": "Sister is called Asha", "kind": "person"}, headers=auth()
    ).json()["memory"]["id"]
    gone = c.post(
        "/memories", json={"text": "Prefers metric units", "kind": "preference"}, headers=auth()
    ).json()["memory"]["id"]
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "Forget my units thing"})
        req = recv_until(ws, lambda m: m["type"] == "approval_request")[-1]
        assert req["tool"] == "memory_forget" and req["level"] == "L2"
        assert req["args"]["memories"] == [
            {"id": gone, "kind": "preference", "text": "Prefers metric units"}
        ]
        ws.send_json({"type": "approval_response", "id": req["id"], "approve": True})
        msgs = recv_until(ws, _is_done)
    assert {"v": 1, "type": "memory.deleted", "ids": [gone], "session_id": sid} in msgs
    assert [m["id"] for m in c.get("/memories", headers=auth()).json()["memories"]] == [keep]


def test_paused_save_tells_the_model(make_client) -> None:
    p = FakeProvider(rounds=[_save_round("Prefers tea"), [TextDelta("Memory's paused."), _done()]])
    c = make_client(p, tools=[], memory_tools=True)
    c.post("/memories/pause", json={"paused": True}, headers=auth())
    msgs = _chat(c, new_session(c), "I prefer tea.")
    fin = next(m for m in msgs if m["type"] == "tool_finished")
    assert fin["error"] and fin["summary"] == "Not remembered"
    tool_msg = p.calls[1][-1]
    assert "paused" in json.dumps(tool_msg)
    assert c.get("/memories", headers=auth()).json()["memories"] == []


def test_a_claimed_save_without_the_tool_call_is_reprompted(make_client) -> None:
    p = FakeProvider(
        rounds=[
            [TextDelta("Got it, I'll remember that."), _done()],  # no call: a broken promise
            _save_round("Prefers tea"),
            [TextDelta("Saved."), _done()],
        ]
    )
    c = make_client(p, tools=[], memory_tools=True)
    msgs = _chat(c, new_session(c), "Remember that I prefer tea.")
    assert p.calls[1][-1] == {"role": "system", "content": "Call the tool or say you can't."}
    assert any(m["type"] == "memory.saved" for m in msgs)
    assert len(p.calls) == 3  # the confirmation after a real save is not re-prompted


def test_a_tool_call_written_as_text_is_hidden_and_reprompted(make_client) -> None:
    p = FakeProvider(
        rounds=[
            [TextDelta("Web_"), TextDelta('search "weather in Pune January".'), _done()],
            [TextDelta("It's mild, about 12 to 30 °C."), _done()],
        ]
    )
    c = make_client(p, tools=[GetTimeTool(), WebSearchTool(FakeSearch())])
    msgs = _chat(c, new_session(c), "Weather in Pune in January?")
    shown = "".join(m["text"] for m in msgs if m["type"] == "chat.delta")
    assert shown == "It's mild, about 12 to 30 °C."
    assert p.calls[1][-1] == {
        "role": "system",
        "content": "Call the tool properly or answer without it.",
    }


def test_a_reply_starting_like_a_tool_name_is_still_shown(make_client) -> None:
    p = FakeProvider(rounds=[[TextDelta("Get"), TextDelta("ting late, Shaurya."), _done()]])
    c = make_client(p, tools=[GetTimeTool()])
    msgs = _chat(c, new_session(c), "hi")
    assert "".join(m["text"] for m in msgs if m["type"] == "chat.delta") == (
        "Getting late, Shaurya."
    )
