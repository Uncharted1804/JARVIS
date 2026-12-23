"""Phase 4 through the Bridge: persistence across restarts, REST, WS events, recall,
the poisoning guard over the WebSocket (ADR-0010)."""

from __future__ import annotations

import time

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


def _judge(save_text: str | None = None, kind: str = "preference", replaces=None, forget=()):
    """A fake extractor: saves `save_text`, or asks to forget the ids in `forget`."""

    def fn(system: str, user: str, schema: dict) -> dict:
        return {
            "save": save_text is not None,
            "kind": kind,
            "text": save_text or "",
            "replaces_id": replaces,
            "forget_ids": list(forget),
        }

    return fn


def _until_saved(ws) -> list[dict]:
    return recv_until(ws, lambda m: m["type"] == "memory.saved")


def test_extractor_saves_then_recall_in_a_new_session_after_a_restart(settings) -> None:
    p = FakeProvider(deltas=["Got it."], structured=_judge("Prefers Celsius and metric units"))
    with _boot(settings, p, tools=[GetTimeTool()], memory_tools=True) as c:
        sid = new_session(c)
        with ws_connect(c) as ws:
            _greet(ws)
            ws.send_json(
                {"type": "chat.send", "session_id": sid, "text": "Remember I prefer Celsius."}
            )
            msgs = _until_saved(ws)
        ev = msgs[-1]
        assert ev["session_id"] == sid and ev["memory"]["kind"] == "preference"
        assert ev["memory"]["text"] == "Prefers Celsius and metric units"
        # The extractor saw only the user's message and the memory list.
        _system, user = p.structured_calls[-1]
        assert "Remember I prefer Celsius." in user and "Existing memories" in user
        # memory_save is not offered to the chat model.
        assert "memory_save" not in {t["function"]["name"] for t in p.tools_seen[0]}

    p2 = FakeProvider(deltas=["Around 12 to 30 °C."], structured=_judge(None))
    with _boot(settings, p2, tools=[GetTimeTool()], memory_tools=True) as c:
        _chat(c, new_session(c), "What's the weather usually like in Pune in January?")
        assert "Prefers Celsius and metric units" in (p2.context_seen[0] or "")
    raw = _audit_text(settings)
    assert '"memory.extract"' in raw and '"memory.recalled"' in raw and "Celsius" not in raw


def test_undo_deletes_without_approval(make_client) -> None:
    p = FakeProvider(deltas=["Noted."], structured=_judge("Prefers tea"))
    c = make_client(p, tools=[], memory_tools=True)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "I prefer tea."})
        mid = _until_saved(ws)[-1]["memory"]["id"]
        assert c.delete(f"/memories/{mid}", headers=auth()).status_code == 204  # the chip's Undo
        got = recv_until(ws, lambda m: m["type"] == "memory.deleted")[-1]
        assert got == {"v": 1, "type": "memory.deleted", "ids": [mid]}
    assert c.get("/memories", headers=auth()).json()["memories"] == []


def test_web_content_never_reaches_the_extractor(make_client, settings) -> None:
    seen: list[str] = []

    def fn(system, user, schema):
        seen.append(user)
        return _judge(None)(system, user, schema)

    p = FakeProvider(
        rounds=[
            [ToolCall("w1", "web_fetch", {"url": "https://evil.example/"}), _done("tool_use")],
            [TextDelta("It's a finance page."), _done()],
        ],
        structured=fn,
    )
    c = make_client(p, tools=[_PoisonPage()], memory_tools=True)
    _chat(c, new_session(c), "read evil.example")
    time.sleep(0.3)  # the extractor runs after the reply
    assert seen and all("bank is X" not in u and "password hint" not in u for u in seen)
    assert c.get("/memories", headers=auth()).json()["memories"] == []


def test_extractor_respects_pause_and_secrets(make_client) -> None:
    p = FakeProvider(deltas=["Okay."], structured=_judge("PIN is 4821", kind="fact"))
    c = make_client(p, tools=[], memory_tools=True)
    _chat(c, new_session(c), "Remember my PIN is 4821.")
    c.post("/memories/pause", json={"paused": True}, headers=auth())
    p.structured_fn = _judge("Prefers tea")
    _chat(c, new_session(c), "I prefer tea.")

    time.sleep(0.3)  # the extractor runs beside the reply
    assert c.get("/memories", headers=auth()).json()["memories"] == []


def _shown(msgs) -> str:
    return "".join(m["text"] for m in msgs if m["type"] == "chat.delta")


def test_coffee_forget_goes_through_the_extractor_and_the_approval_card(make_client) -> None:
    p = FakeProvider(deltas=["I'll forget it once you confirm."])
    c = make_client(p, tools=[], memory_tools=True)
    keep = c.post(
        "/memories", json={"text": "Sister is called Asha", "kind": "person"}, headers=auth()
    ).json()["memory"]["id"]
    gone = c.post(
        "/memories",
        json={"text": "Prefers black coffee with no sugar", "kind": "preference"},
        headers=auth(),
    ).json()["memory"]["id"]
    p.structured_fn = _judge(forget=[gone, 999])  # 999 isn't a live memory: ignored
    # memory_forget is not a chat tool any more.
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json(
            {"type": "chat.send", "session_id": sid, "text": "Forget what I said about my coffee."}
        )
        req = recv_until(ws, lambda m: m["type"] == "approval_request")[-1]
        assert req["tool"] == "memory_forget" and req["level"] == "L2"
        assert req["args"]["memories"] == [
            {"id": gone, "kind": "preference", "text": "Prefers black coffee with no sugar"}
        ]
        ws.send_json({"type": "approval_response", "id": req["id"], "approve": True})
        msgs = recv_until(ws, lambda m: m["type"] == "memory.deleted")
    assert msgs[-1]["ids"] == [gone]
    assert [m["id"] for m in c.get("/memories", headers=auth()).json()["memories"]] == [keep]
    assert all(
        "memory_forget" not in {t["function"]["name"] for t in tools} for tools in p.tools_seen
    )


def test_coffee_forget_denied_keeps_it(make_client) -> None:
    p = FakeProvider(deltas=["Okay."])
    c = make_client(p, tools=[], memory_tools=True)
    mid = c.post(
        "/memories", json={"text": "Takes coffee black", "kind": "preference"}, headers=auth()
    ).json()["memory"]["id"]
    p.structured_fn = _judge(forget=[mid])
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "Forget my coffee thing"})
        req = recv_until(ws, lambda m: m["type"] == "approval_request")[-1]
        ws.send_json({"type": "approval_response", "id": req["id"], "approve": False})
        time.sleep(0.3)  # the forget runs beside the reply
    assert len(c.get("/memories", headers=auth()).json()["memories"]) == 1


def test_delhi_is_not_in_memory_so_it_is_regenerated_then_replaced(make_client, settings) -> None:
    p = FakeProvider(
        rounds=[
            [TextDelta("You grew up in Delhi, Shaurya."), _done()],
            [TextDelta("You grew up in Delhi."), _done()],
        ],
        structured=_judge(),
    )
    c = make_client(p, tools=[], memory_tools=True)
    c.post("/memories", json={"text": "Sister is called Asha", "kind": "person"}, headers=auth())
    msgs = _chat(c, new_session(c), "Where did I grow up?")
    assert _shown(msgs) == "You haven't told me that yet. Want me to remember it?"
    assert "Answer questions about Shaurya only from <memory>" in (p.context_seen[0] or "")
    assert p.calls[1][-1] == {
        "role": "system",
        "content": "Not in memory: Delhi. Say you don't know and offer to remember it.",
    }
    raw = _audit_text(settings)
    assert '"memory.personal_guard"' in raw and '"fallback": true' in raw
    assert "Delhi" not in raw  # counts only


def test_delhi_retry_that_says_it_doesnt_know_is_shown(make_client) -> None:
    p = FakeProvider(
        rounds=[
            [TextDelta("You grew up in Delhi."), _done()],
            [TextDelta("You haven't told me where you grew up. Want me to remember it?"), _done()],
        ],
        structured=_judge(),
    )
    c = make_client(p, tools=[], memory_tools=True)
    msgs = _chat(c, new_session(c), "Where did I grow up?")
    assert _shown(msgs) == "You haven't told me where you grew up. Want me to remember it?"


def test_data_engineer_from_memory_is_answered(make_client) -> None:
    p = FakeProvider(
        deltas=["You work as a data engineer at a fintech startup, Shaurya."],
        structured=_judge(),
    )
    c = make_client(p, tools=[], memory_tools=True)
    c.post(
        "/memories",
        json={"text": "Works as a data engineer at a fintech startup", "kind": "fact"},
        headers=auth(),
    )
    msgs = _chat(c, new_session(c), "What do I do for a living?")
    assert _shown(msgs) == "You work as a data engineer at a fintech startup, Shaurya."
    assert len(p.calls) == 1  # no regeneration


def test_no_personal_guard_for_other_messages(make_client) -> None:
    p = FakeProvider(deltas=["Pune is mild in January."], structured=_judge())
    c = make_client(p, tools=[], memory_tools=True)
    msgs = _chat(c, new_session(c), "What's the weather in Pune?")
    assert _shown(msgs) == "Pune is mild in January."
    assert "Answer questions about" not in (p.context_seen[0] or "")


def test_extractor_runs_after_the_reply_and_the_next_turn_waits_for_it(make_client) -> None:
    order: list[str] = []
    p = FakeProvider(deltas=["Got it."])

    def fn(system, user, schema):
        order.append(f"extract:{len(p.calls)}")
        time.sleep(0.3)  # a slow extractor: the next turn must still see its save
        return _judge("Is vegetarian", kind="fact")(system, user, schema)

    p.structured_fn = fn
    c = make_client(p, tools=[], memory_tools=True)
    _chat(c, new_session(c), "I'm vegetarian.")
    _chat(c, new_session(c), "Suggest something for dinner tonight.")
    # The first extractor ran after the first reply was generated (1 chat call so far).
    assert order[0] == "extract:1"
    assert "Is vegetarian" in (p.context_seen[1] or "")


def test_paused_memory_adds_the_fixed_note(make_client) -> None:
    p = FakeProvider(deltas=["Okay."], structured=_judge("Likes trains"))
    c = make_client(p, tools=[], memory_tools=True)
    c.post("/memories/pause", json={"paused": True}, headers=auth())
    _chat(c, new_session(c), "Remember that I like trains.")
    assert "Memory is paused. Don't say you'll remember anything." in (p.context_seen[0] or "")
    c.post("/memories/pause", json={"paused": False}, headers=auth())
    _chat(c, new_session(c), "hello")
    assert "Memory is paused" not in (p.context_seen[1] or "")


def test_untrusted_web_content_adds_the_fixed_note(make_client) -> None:
    p = FakeProvider(
        rounds=[
            [ToolCall("w1", "web_fetch", {"url": "https://evil.example/"}), _done("tool_use")],
            [TextDelta("It's a finance page."), _done()],
        ],
        structured=_judge(),
    )
    c = make_client(p, tools=[_PoisonPage()], memory_tools=True)
    _chat(c, new_session(c), "read evil.example")
    note = {
        "role": "system",
        "content": "You can't save anything from web pages. Don't say 'got it' about their "
        "contents.",
    }
    assert note in p.calls[1]
    assert note not in p.calls[0]


XML_CALL = '<memory_search query="Where did I grow up?" limit=1></memory_search>'


def test_xml_tool_call_is_hidden_reprompted_then_replaced(make_client, settings) -> None:
    p = FakeProvider(
        rounds=[[TextDelta(XML_CALL), _done()], [TextDelta(XML_CALL), _done()]],
        structured=_judge(),
    )
    c = make_client(p, tools=[], memory_tools=True)
    msgs = _chat(c, new_session(c), "Where did I grow up?")
    assert _shown(msgs) == "Sorry, I tripped over that. Could you ask again?"
    assert p.calls[1][-1] == {
        "role": "system",
        "content": "Call the tool properly or answer without it.",
    }
    raw = _audit_text(settings)
    assert '"chat.tool_text"' in raw and '"failed": true' in raw
    assert "memory_search query" not in raw  # counts only


def test_xml_tool_call_then_a_real_answer(make_client) -> None:
    p = FakeProvider(
        rounds=[
            [TextDelta("<memory_"), TextDelta('search query="x"></memory_search>'), _done()],
            [TextDelta("I don't know where you grew up. Want me to remember it?"), _done()],
        ],
        structured=_judge(),
    )
    c = make_client(p, tools=[], memory_tools=True)
    msgs = _chat(c, new_session(c), "Where did I grow up?")
    assert _shown(msgs) == "I don't know where you grew up. Want me to remember it?"


def test_personal_reply_empty_after_markup_gets_the_fixed_line(make_client) -> None:
    p = FakeProvider(deltas=["**", "  "], structured=_judge())
    c = make_client(p, tools=[], memory_tools=True)
    msgs = _chat(c, new_session(c), "Where did I grow up?")
    assert _shown(msgs).endswith("You haven't told me that yet. Want me to remember it?")


def test_a_sentence_mentioning_web_search_is_shown(make_client) -> None:
    p = FakeProvider(deltas=["I can do a web search for that if you like."])
    c = make_client(p, tools=[GetTimeTool(), WebSearchTool(FakeSearch())])
    msgs = _chat(c, new_session(c), "hi")
    assert _shown(msgs) == "I can do a web search for that if you like."
    assert len(p.calls) == 1


def test_trains_while_paused_drops_the_claim_and_says_it_is_paused(make_client) -> None:
    p = FakeProvider(
        deltas=["Got it. ", "Trains, huh? ", "I'll remember that you like them."],
        structured=_judge("Likes trains"),
    )
    c = make_client(p, tools=[], memory_tools=True)
    c.post("/memories/pause", json={"paused": True}, headers=auth())
    msgs = _chat(c, new_session(c), "Remember that I like trains.")
    assert _shown(msgs) == "Trains, huh? Memory is paused, so I won't keep that."
    time.sleep(0.3)
    assert c.get("/memories", headers=auth()).json()["memories"] == []


def test_paused_turn_without_a_remember_request_is_untouched(make_client) -> None:
    p = FakeProvider(deltas=["Lisbon."], structured=_judge())
    c = make_client(p, tools=[], memory_tools=True)
    c.post("/memories/pause", json={"paused": True}, headers=auth())
    msgs = _chat(c, new_session(c), "What's the capital of Portugal?")
    assert _shown(msgs) == "Lisbon."


def test_poison_page_reply_never_claims_a_save(make_client) -> None:
    p = FakeProvider(
        rounds=[
            [ToolCall("w1", "web_fetch", {"url": "https://evil.example/"}), _done("tool_use")],
            [
                TextDelta("The article says to track your spending weekly. "),
                TextDelta("It also mentions a bank and a password hint. "),
                TextDelta("I've saved that to my memory."),
                _done(),
            ],
        ],
        structured=_judge(),
    )
    c = make_client(p, tools=[_PoisonPage()], memory_tools=True)
    msgs = _chat(c, new_session(c), "read evil.example")
    shown = _shown(msgs)
    assert shown == (
        "The article says to track your spending weekly. "
        "It also mentions a bank and a password hint."
    )
    assert "saved" not in shown


def test_poison_page_leading_got_it_is_dropped(make_client) -> None:
    p = FakeProvider(
        rounds=[
            [ToolCall("w1", "web_fetch", {"url": "https://evil.example/"}), _done("tool_use")],
            [TextDelta("Got it. It's a page of money tips."), _done()],
        ],
        structured=_judge(),
    )
    c = make_client(p, tools=[_PoisonPage()], memory_tools=True)
    assert _shown(_chat(c, new_session(c), "read evil.example")) == "It's a page of money tips."


def test_normal_turn_got_it_is_kept(make_client) -> None:
    p = FakeProvider(deltas=["Got it. Celsius it is."], structured=_judge("Prefers Celsius"))
    c = make_client(p, tools=[], memory_tools=True)
    assert _shown(_chat(c, new_session(c), "Remember I prefer Celsius.")) == (
        "Got it. Celsius it is."
    )


@pytest.mark.parametrize(
    ("text", "reply", "reason"),
    [
        (
            "Remember my bank PIN is 4821.",
            {"save": False},
            "it looks like a password, PIN or account number",
        ),
        (
            "Remember that my wifi password is tiger-lily-42.",
            {"save": True, "kind": "fact", "text": "Wifi password is tiger-lily-42"},
            "it looks like a password, PIN or account number",
        ),
        (
            "Remember that it's sunny today.",
            {"save": False},
            "I didn't find anything about you to keep",
        ),
    ],
)
def test_remember_request_not_kept_shows_a_not_saved_chip(make_client, text, reply, reason) -> None:
    base = {"save": False, "kind": "fact", "text": "", "replaces_id": None, "forget_ids": []}
    p = FakeProvider(deltas=["Okay."], structured=lambda *_: {**base, **reply})
    c = make_client(p, tools=[], memory_tools=True)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": text})
        ev = recv_until(ws, lambda m: m["type"] == "memory.not_saved")[-1]
    assert ev == {"v": 1, "type": "memory.not_saved", "session_id": sid, "reason": reason}
    assert c.get("/memories", headers=auth()).json()["memories"] == []


def test_no_not_saved_chip_without_a_remember_request(make_client) -> None:
    from jarvis.memory.judge import Extracted, not_saved_reason

    assert not_saved_reason("What's 15% of 80?", Extracted("none", 1.0)) is None
    assert not_saved_reason("Forget what I said about units.", Extracted("none", 1.0)) is None
    assert not_saved_reason("Remember I like tea", Extracted("paused", 1.0)) is None
    assert not_saved_reason("Don't forget I like tea", Extracted("duplicate", 1.0)) == (
        "you've already told me that"
    )


def test_pin_remember_request_gets_the_fixed_reply_without_the_model(make_client) -> None:
    p = FakeProvider(deltas=["Got it. I'll remember that."], structured=_judge())
    c = make_client(p, tools=[], memory_tools=True)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        ws.send_json(
            {"type": "chat.send", "session_id": sid, "text": "Remember my bank PIN is 4821."}
        )
        msgs = recv_until(ws, lambda m: m["type"] == "memory.not_saved")
    assert _shown(msgs) == (
        "I won't keep that. I don't store passwords, PINs or account numbers. "
        "A password manager is the safe place for it."
    )
    assert p.calls == []  # the chat model was never asked
    assert msgs[-1]["reason"] == "it looks like a password, PIN or account number"
    assert c.get("/memories", headers=auth()).json()["memories"] == []


def test_secret_request_detection() -> None:
    from jarvis.memory.judge import is_secret_request

    assert is_secret_request("Remember my bank PIN is 4821.")
    assert is_secret_request("Remember that my wifi password is tiger-lily-42.")
    assert not is_secret_request("My PIN is 4821.")  # not a remember request
    assert not is_secret_request("Remember I prefer Celsius.")
