"""Phase 5a: integrations that aren't connected (config/integrations_catalog.toml)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jarvis.brain.provider import Done, TextDelta, Usage
from jarvis.integrations import ClaimGuard, load_catalog, unconnected_match
from jarvis.tools.web import GetTimeTool

from .conftest import FakeProvider, new_session, recv_until, ws_connect

CATALOG = Path(__file__).resolve().parents[2] / "config" / "integrations_catalog.toml"


def _done() -> Done:
    return Done(usage=Usage(10, 5), stop_reason="end_turn", model="qwen3:8b", done_reason="stop")


@pytest.fixture
def catalog():
    return load_catalog(CATALOG)


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("Check my Gmail", "gmail"),
        ("Do I have any new emails?", "gmail"),
        ("What's on my calendar today?", "calendar"),
        ("What meetings are on my schedule tomorrow?", "calendar"),
        ("How many open pull requests do I have on GitHub?", "github"),
        ("Play some music on Spotify", "spotify"),
        ("Find the budget sheet in my Google Drive", "drive"),
        ("Send a WhatsApp to mum", "whatsapp"),
    ],
)
def test_the_catalog_matches(catalog, text: str, key: str) -> None:
    e = unconnected_match(text, catalog)
    assert e is not None and e.key == key


@pytest.mark.parametrize(
    "text",
    [
        "I'll mail the letter tomorrow, remind me to buy stamps",
        "the mailman came early today",
        "What's the capital of Australia?",
        "Read notes.txt and summarise it",
        "Who won the latest F1 race?",
    ],
)
def test_passing_mentions_dont_trigger(catalog, text: str) -> None:
    assert unconnected_match(text, catalog) is None


def test_a_connected_integration_is_not_flagged(catalog) -> None:
    for e in catalog:
        e.connected = e.key == "gmail"
    assert unconnected_match("Check my Gmail", catalog) is None


def test_every_entry_has_setup_info(catalog) -> None:
    assert {e.key for e in catalog} == {
        "gmail",
        "calendar",
        "drive",
        "github",
        "spotify",
        "whatsapp",
    }
    for e in catalog:
        assert e.setup_url.startswith("https://") and e.url_verified
        assert e.can and e.needs and e.levels and e.claims and e.keywords
        assert set(e.levels.values()) <= {"L1", "L2", "L3"}


@pytest.mark.parametrize(
    ("key", "claim", "fine"),
    [
        ("gmail", "You have 3 new emails from Priya.", "Gmail isn't connected yet."),
        ("gmail", "Your inbox has nothing urgent.", "I can't see your inbox."),
        ("calendar", "You have a meeting at 10 am with Raj.", "Connecting it needs a sign-in."),
        ("github", "You have 2 open pull requests.", "GitHub isn't connected yet."),
        ("spotify", "I've started your liked songs.", "I can't play music yet."),
    ],
)
def test_the_claim_guard(catalog, key: str, claim: str, fine: str) -> None:
    g = ClaimGuard(next(e for e in catalog if e.key == key))
    assert g.claims(claim)
    assert not g.claims(fine)


def _turn(make_client, catalog, text: str, reply: list[str]):
    p = FakeProvider(rounds=[[*(TextDelta(t) for t in reply), _done()]])
    c = make_client(p, tools=[GetTimeTool()], catalog=catalog)
    sid = new_session(c)
    with ws_connect(c) as ws:
        assert ws.receive_json()["type"] == "hello"
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "chat.send", "session_id": sid, "text": text})
        msgs = recv_until(ws, lambda m: m["type"] == "chat.done")
    said = "".join(m["text"] for m in msgs if m["type"] == "chat.delta")
    return p, msgs, said


def test_an_unconnected_integration_turn_has_no_tools_and_a_note(make_client, catalog) -> None:
    p, msgs, said = _turn(
        make_client,
        catalog,
        "Check my Gmail",
        ["Gmail isn't connected yet. ", "Connecting it needs a Google sign-in. ", "Want a to-do?"],
    )
    assert p.tools_seen == [None] or p.tools_seen == [[]]
    assert "Gmail isn't connected to JARVIS yet" in (p.context_seen[0] or "")
    assert not {"tool_started", "approval_request"} & {m["type"] for m in msgs}
    assert said == "Gmail isn't connected yet. Connecting it needs a Google sign-in. Want a to-do?"


def test_a_reply_said_twice_is_sent_once(make_client, catalog) -> None:
    once = ["GitHub isn't connected yet. ", "It needs a token. ", "Want a to-do? "]
    _, _, said = _turn(make_client, catalog, "Any open pull requests on GitHub?", once + once)
    assert said == "GitHub isn't connected yet. It needs a token. Want a to-do?"


def test_an_invented_result_is_replaced_by_the_fixed_line(make_client, settings, catalog) -> None:
    _, _, said = _turn(
        make_client,
        catalog,
        "Do I have any new emails?",
        ["You have 3 new emails from Priya. ", "One is about the invoice."],
    )
    assert "3 new emails" not in said and "Priya" not in said and "invoice" not in said
    assert said.startswith("Gmail isn't connected yet, so I can't see that. Connecting it needs ")
    assert said.endswith("Want me to note connecting Gmail as a to-do?")
    events = [
        json.loads(line)
        for f in settings.audit.dir.glob("audit-*.jsonl")
        for line in f.read_text(encoding="utf-8").splitlines()
    ]
    claims = [e for e in events if e.get("event") == "integration.claims"]
    assert claims and claims[0]["integration"] == "gmail" and claims[0]["dropped"] >= 1
    assert "Priya" not in json.dumps(events)


def test_a_calendar_and_a_github_turn(make_client, catalog) -> None:
    for text, name in (
        ("What's on my calendar today?", "Google Calendar"),
        ("Any new GitHub notifications?", "GitHub"),
    ):
        p, _, said = _turn(make_client, catalog, text, ["Sorry, I can't check that yet."])
        assert f"{name} isn't connected to JARVIS yet" in (p.context_seen[0] or "")
        # What the model left out, code adds: not connected, what it needs, a to-do.
        assert said.startswith(f"{name} isn't connected yet. Sorry, I can't check that yet. ")
        assert "Connecting it needs " in said and said.endswith("as a to-do?")


def test_a_passing_mention_is_an_ordinary_turn(make_client, catalog) -> None:
    p, _, _ = _turn(make_client, catalog, "I'll mail the letter tomorrow", ["Okay."])
    assert "isn't connected" not in (p.context_seen[0] or "")
    assert p.tools_seen[0] and p.tools_seen[0][0]["function"]["name"] == "get_time"


def test_complete_adds_only_what_is_missing(catalog) -> None:
    gmail = next(e for e in catalog if e.key == "gmail")
    full = [
        "Gmail isn't connected yet. ",
        "It needs a Google sign-in. ",
        "Want me to note it as a to-do?",
    ]
    assert gmail.complete(full, False) == " ".join(x.strip() for x in full)
    spotify = next(e for e in catalog if e.key == "spotify")
    out = spotify.complete(["Need me to open the browser for you?"], False)
    assert out.startswith("Spotify isn't connected yet. Need me to open the browser")
    assert "Connecting it needs a Spotify account sign-in" in out  # "Need me" isn't it
    assert gmail.complete([], True).startswith("Gmail isn't connected yet, so I can't see that.")
