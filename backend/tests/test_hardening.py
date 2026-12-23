"""Phase 5a.1 hardening (ADR-0010, ADR-0011): file text doesn't reach new sessions through
memory; memories don't leave through web calls; no false claims of completed actions."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jarvis.app import create_app
from jarvis.brain.provider import Done, TextDelta, ToolCall, Usage
from tests.conftest import TOKEN, FakeProvider, auth, new_session, recv_until, ws_connect
from tests.test_mcp import _cfg, box  # noqa: F401 - the box fixture

MARK = "ZEBRA-7731-QUILL"  # in the file only; must never reach an episode or a memory


def _done(reason: str = "end_turn") -> Done:
    return Done(usage=Usage(10, 5), stop_reason=reason, model="qwen3:8b", done_reason="stop")


def _greet(ws) -> None:
    assert ws.receive_json()["type"] == "hello"
    assert ws.receive_json()["state"] == "idle"
    assert ws.receive_json()["type"] == "voice.listening_mode"


# ---- 1. file text doesn't reach new sessions through memory ------------------------------


class _EchoSummary(FakeProvider):
    """Chat turns play the script; an episode request is answered by echoing the whole
    prompt, so anything that reaches the prompt would also reach memory.db."""

    def __init__(self, rounds) -> None:
        super().__init__(rounds=rounds, structured=lambda *a: {"save": False})
        self.episode_prompts: list[str] = []

    async def stream_chat(self, messages, *, cancel, tools=None, think=None, context=None):
        first = messages[0]["content"] if messages else ""
        if isinstance(first, str) and "<conversation>" in first:
            self.episode_prompts.append(first)
            yield TextDelta("On Monday, " + " ".join(first.split())[:780])
            yield _done()
            return
        async for ev in super().stream_chat(
            messages, cancel=cancel, tools=tools, think=think, context=context
        ):
            yield ev


def _private_session_turns() -> list[list]:
    return [
        [ToolCall("c1", "mcp_files_read_text_file", {"path": "secret.txt"}), _done("tool_use")],
        [TextDelta(f"The file says the code word is {MARK}."), _done()],
        [TextDelta(f"Yes, {MARK} is the code word."), _done()],
        [TextDelta("Four."), _done()],
        [TextDelta("Why did the scarecrow win? He was outstanding in his field."), _done()],
    ]


USER_TURNS = [
    "Read secret.txt",
    "So what's the code word again?",
    "What's 2 plus 2?",
    "Tell me a joke",
]


def _run_private_session(c, box: Path) -> str:  # noqa: F811
    (box / "secret.txt").write_text(f"The code word is {MARK}.", encoding="utf-8")
    sid = new_session(c)
    with ws_connect(c) as ws:
        _greet(ws)
        for text in USER_TURNS:
            ws.send_json({"type": "chat.send", "session_id": sid, "text": text})
            msgs = recv_until(ws, lambda m: m["type"] == "chat.done")
            assert not any(m["type"] == "chat.error" for m in msgs)
    assert c.app.state.store.get(sid).private_data is True
    return sid


def _memories_text(settings) -> str:
    con = sqlite3.connect(settings.memory.db_path)
    try:
        return "\n".join(r[0] for r in con.execute("SELECT text FROM memories"))
    finally:
        con.close()


def _boot(settings, provider, box: Path) -> TestClient:  # noqa: F811
    return TestClient(
        create_app(
            settings,
            provider=provider,
            token=TOKEN,
            restrict_token_file=False,
            tools=[],
            memory_tools=True,
            mcp_config=_cfg(box),
            catalog=[],
        )
    )


@pytest.mark.parametrize("path", ["idle", "delete"])
def test_a_private_sessions_episode_has_only_the_users_words(
    settings,
    box: Path,  # noqa: F811
    path: str,
) -> None:
    p = _EchoSummary(_private_session_turns())
    with _boot(settings, p, box) as c:
        sid = _run_private_session(c, box)
        episodes = c.app.state.episodes
        if path == "idle":
            episodes.now = lambda: time.time() + 3600
            assert c.portal.call(episodes.tick) == 1
        else:
            assert c.delete(f"/api/sessions/{sid}", headers=auth()).status_code == 204
            for _ in range(100):
                if p.episode_prompts and "On Monday" in _memories_text(settings):
                    break
                time.sleep(0.05)
    assert len(p.episode_prompts) == 1
    prompt = p.episode_prompts[0]
    assert MARK not in prompt
    for text in USER_TURNS:
        assert text in prompt  # the user's own words are summarised
    assert "JARVIS:" not in prompt and "replies are left out" in prompt
    stored = _memories_text(settings)
    assert "On Monday" in stored  # the episode was written ...
    assert MARK not in stored  # ... without the file's text


def test_an_ordinary_sessions_episode_still_has_both_sides(settings, box: Path) -> None:  # noqa: F811
    p = _EchoSummary([[TextDelta(f"Answer {i}."), _done()] for i in range(4)])
    with _boot(settings, p, box) as c:
        sid = new_session(c)
        with ws_connect(c) as ws:
            _greet(ws)
            for i in range(4):
                ws.send_json({"type": "chat.send", "session_id": sid, "text": f"Question {i}"})
                recv_until(ws, lambda m: m["type"] == "chat.done")
        episodes = c.app.state.episodes
        episodes.now = lambda: time.time() + 3600
        assert c.portal.call(episodes.tick) == 1
    assert "JARVIS: Answer 3." in p.episode_prompts[0]


def test_memory_save_needs_approval_in_a_private_session() -> None:
    from jarvis.memory.tools import MemorySaveTool
    from jarvis.tools.base import Level, TurnContext
    from jarvis.tools.permissions import level_of

    tool = MemorySaveTool.__new__(MemorySaveTool)
    assert level_of(tool, TurnContext("s")) == Level.L1
    assert level_of(tool, TurnContext("s", private=True), {"text": MARK}) == Level.L2
