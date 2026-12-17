from __future__ import annotations

import json
import threading
import time

import pytest
from starlette.websockets import WebSocketDisconnect

from jarvis.brain.claude import map_exception
from jarvis.brain.provider import Usage
from tests.conftest import (
    TOKEN,
    FakeProvider,
    auth,
    new_session,
    recv_until,
    ws_connect,
)


def _is_done(m: dict) -> bool:
    return m["type"] == "chat.done"


def _greeting(ws) -> None:
    hello = ws.receive_json()
    assert hello["type"] == "hello" and hello["v"] == 1
    assert ws.receive_json()["state"] == "idle"


# ---- health ---------------------------------------------------------------------------


def test_health_has_no_secrets(make_client, monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-should-never-appear")
    c = make_client()
    r = c.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"status", "version", "uptime_s", "model", "credential_present"}
    assert body["credential_present"] is True
    text = r.text
    assert "sk-ant" not in text
    assert TOKEN not in text


def test_health_reports_missing_credential(make_client) -> None:
    p = FakeProvider()
    p.has_credential = False
    assert make_client(p).get("/health").json()["credential_present"] is False


def test_claude_provider_credential_check_without_network(monkeypatch, tmp_path) -> None:
    from jarvis.brain.claude import ClaudeProvider

    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path))  # empty: no profile
    p = ClaudeProvider(model="m", effort="medium", max_tokens=10, system_prompt="x")
    assert p.credential_present() is False
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-fake")
    assert p.credential_present() is True


# ---- REST auth ------------------------------------------------------------------------


def test_sessions_require_token(make_client) -> None:
    c = make_client()
    assert c.get("/api/sessions").status_code == 401
    assert c.get("/api/sessions", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.post("/api/sessions").status_code == 401
    assert c.get("/api/sessions", headers=auth()).status_code == 200


def test_session_crud(make_client) -> None:
    c = make_client()
    sid = new_session(c)
    listed = c.get("/api/sessions", headers=auth()).json()
    assert [s["id"] for s in listed["sessions"]] == [sid]
    assert listed["model"] == "claude-opus-5-5"
    assert c.delete(f"/api/sessions/{sid}", headers=auth()).status_code == 204
    assert c.delete(f"/api/sessions/{sid}", headers=auth()).status_code == 404


def test_token_file_written(make_client, settings) -> None:
    make_client()
    assert settings.token_file.read_text(encoding="utf-8") == TOKEN


# ---- WebSocket auth -------------------------------------------------------------------


@pytest.mark.parametrize("token", [None, "", "wrong-token"])
def test_ws_rejects_bad_token(make_client, token) -> None:
    c = make_client()
    with ws_connect(c, token=token) as ws, pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_json()
    assert exc.value.code == 4401


@pytest.mark.parametrize("origin", [None, "http://evil.example", "http://localhost:3000"])
def test_ws_rejects_bad_origin(make_client, origin) -> None:
    c = make_client()
    with ws_connect(c, origin=origin) as ws, pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_json()
    assert exc.value.code == 4403


# ---- WebSocket chat -------------------------------------------------------------------


def test_ws_happy_path_streams_deltas_then_done(make_client, settings) -> None:
    p = FakeProvider(usage=Usage(input_tokens=3000, output_tokens=500))
    c = make_client(p)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greeting(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "Good evening, JARVIS"})
        msgs = recv_until(ws, _is_done)
        final_state = ws.receive_json()

    assert all(m["v"] == 1 for m in msgs)
    states = [m["state"] for m in msgs if m["type"] == "state"]
    assert states == ["thinking", "speaking"]
    assert final_state == {"v": 1, "type": "state", "state": "idle", "session_id": sid}
    deltas = [m["text"] for m in msgs if m["type"] == "chat.delta"]
    assert "".join(deltas) == "Good evening, sir."
    done = msgs[-1]
    assert done["stop_reason"] == "end_turn"
    assert done["cost_usd"] == pytest.approx(0.022)
    assert done["today_cost_usd"] == pytest.approx(0.022)
    assert done["usage"]["input_tokens"] == 3000

    # history now holds the exchange and is sent on the next turn
    with ws_connect(c) as ws:
        _greeting(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "again"})
        recv_until(ws, _is_done)
    roles = [m["role"] for m in p.calls[-1]]
    assert roles == ["user", "assistant", "user"]

    # audit log: events recorded, no message content
    text = next(settings.audit.dir.glob("audit-*.jsonl")).read_text(encoding="utf-8")
    events = [json.loads(line)["event"] for line in text.splitlines()]
    assert events.count("chat.request") == 2 and events.count("chat.done") == 2
    assert "Good evening" not in text


def test_ws_cancel_mid_stream(make_client, settings) -> None:
    p = FakeProvider(deltas=[f"word{i} " for i in range(1000)], delay=0.01)
    c = make_client(p)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greeting(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "Explain TCP in detail"})
        recv_until(ws, lambda m: m["type"] == "chat.delta")
        t0 = time.monotonic()
        ws.send_json({"type": "chat.cancel", "session_id": sid})
        msgs = recv_until(ws, _is_done)
        elapsed = time.monotonic() - t0
        assert msgs[-1]["stop_reason"] == "cancelled"
        assert elapsed < 1.0
        assert ws.receive_json()["state"] == "idle"

        # the session is still usable afterwards
        p.deltas, p.delay = ["ok"], 0.0
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "still there?"})
        msgs = recv_until(ws, _is_done)
        assert msgs[-1]["stop_reason"] == "end_turn"

    roles = [m["role"] for m in p.calls[-1]]
    assert roles == ["user", "assistant", "user"]  # partial reply kept, alternation valid
    text = next(settings.audit.dir.glob("audit-*.jsonl")).read_text(encoding="utf-8")
    assert '"chat.cancel"' in text


def test_ws_busy_rejection(make_client) -> None:
    p = FakeProvider(deltas=[f"w{i} " for i in range(300)], delay=0.01)
    c = make_client(p)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greeting(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "first"})
        recv_until(ws, lambda m: m["type"] == "chat.delta")
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "second"})
        msgs = recv_until(ws, lambda m: m["type"] == "chat.error")
        assert msgs[-1]["code"] == "busy"
        ws.send_json({"type": "chat.cancel", "session_id": sid})
        recv_until(ws, _is_done)


def test_ws_daily_cap_rejection(make_client) -> None:
    p = FakeProvider(usage=Usage(input_tokens=1_000_000))  # $4.00 per reply
    c = make_client(p, daily_spend_cap_usd=3.0)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greeting(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "one"})
        done = recv_until(ws, _is_done)[-1]
        assert done["today_cost_usd"] == pytest.approx(4.0)
        ws.receive_json()  # idle
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "two"})
        err = ws.receive_json()
    assert err["type"] == "chat.error" and err["code"] == "daily_cap"
    assert len(p.calls) == 1  # the provider was never called the second time


def test_ws_rejects_too_long_and_malformed(make_client) -> None:
    c = make_client(max_input_chars=10)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greeting(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "x" * 11})
        assert ws.receive_json()["code"] == "too_long"
        ws.send_text("not json")
        assert ws.receive_json()["code"] == "bad_message"
        ws.send_json({"type": "chat.send", "session_id": sid})
        assert ws.receive_json()["code"] == "bad_message"
        ws.send_json({"type": "chat.send", "session_id": "nope", "text": "hi"})
        assert ws.receive_json()["code"] == "not_found"


def test_ws_no_credential_is_a_clear_error(make_client) -> None:
    err = map_exception(TypeError("Could not resolve authentication method. Expected one of"))
    p = FakeProvider(events=[err])
    c = make_client(p)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greeting(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "hello"})
        msgs = recv_until(ws, lambda m: m["type"] == "chat.error")
        assert msgs[-1]["code"] == "no_credential"
        assert "ant auth login" in msgs[-1]["message"]
        assert ws.receive_json()["state"] == "error"
    # failed turn was rolled back
    summary = c.get("/api/sessions", headers=auth()).json()["sessions"][0]
    assert summary["message_count"] == 0


def test_ws_refusal_surfaces_and_is_not_stored(make_client) -> None:
    p = FakeProvider(deltas=["par"], stop_reason="refusal")
    c = make_client(p)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greeting(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "x"})
        done = recv_until(ws, _is_done)[-1]
    assert done["stop_reason"] == "refusal"
    assert c.get("/api/sessions", headers=auth()).json()["sessions"][0]["message_count"] == 0


def test_ws_two_sessions_run_concurrently(make_client) -> None:
    p = FakeProvider(deltas=["a", "b", "c"], delay=0.01)
    c = make_client(p)
    s1, s2 = new_session(c), new_session(c)
    with ws_connect(c) as ws:
        _greeting(ws)
        ws.send_json({"type": "chat.send", "session_id": s1, "text": "one"})
        ws.send_json({"type": "chat.send", "session_id": s2, "text": "two"})
        done_ids: set[str] = set()
        for _ in range(100):
            m = ws.receive_json()
            assert m["type"] != "chat.error"
            if m["type"] == "chat.done":
                done_ids.add(m["session_id"])
            if done_ids == {s1, s2}:
                break
    assert done_ids == {s1, s2}


def test_disconnect_mid_stream_cancels_task(make_client) -> None:
    p = FakeProvider(deltas=[f"w{i}" for i in range(1000)], delay=0.01)
    c = make_client(p)
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greeting(ws)
        ws.send_json({"type": "chat.send", "session_id": sid, "text": "go"})
        recv_until(ws, lambda m: m["type"] == "chat.delta")
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        s = c.get("/api/sessions", headers=auth()).json()["sessions"][0]
        if not s["busy"]:
            break
        threading.Event().wait(0.05)
    assert s["busy"] is False
