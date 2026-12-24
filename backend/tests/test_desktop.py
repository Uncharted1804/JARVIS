"""Phase 5c (ADR-0012): the desktop app's origin, and the low-memory guard."""

from __future__ import annotations

import json

import pytest
from starlette.websockets import WebSocketDisconnect

from jarvis.memory_guard import NOTICE, MemoryGuard, committed_pct
from tests.conftest import FakeProvider, recv_until, ws_connect

TAURI = "http://tauri.localhost"


# ---- origin ---------------------------------------------------------------------------


def test_the_desktop_apps_origin_is_accepted(make_client) -> None:
    c = make_client()
    with ws_connect(c, origin=TAURI) as ws:
        assert ws.receive_json()["type"] == "hello"


@pytest.mark.parametrize(
    "origin",
    [
        "https://tauri.localhost",  # useHttpsScheme true: a different origin
        "http://tauri.localhost:8080",
        "http://tauri.localhost.evil.example",
        "http://evil.tauri.localhost",
        "tauri://localhost",  # macOS / Linux scheme
    ],
)
def test_only_that_exact_origin(make_client, origin: str) -> None:
    c = make_client()
    with ws_connect(c, origin=origin) as ws, pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_json()
    assert exc.value.code == 4403


def test_shipped_config_allows_exactly_the_tauri_origin() -> None:
    from jarvis.config import Settings

    origins = Settings().allowed_origins
    assert TAURI in origins
    assert not any("tauri" in o and o != TAURI for o in origins)


# ---- memory guard ---------------------------------------------------------------------


class _Audit:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def write(self, event: str, **kw) -> None:
        self.events.append({"event": event, **kw})


class _Rig:
    """A guard with a fake memory reader, a fake Ollama unload and a settable clock."""

    def __init__(self, *readings: float | None, busy: bool = False) -> None:
        self.readings = list(readings)
        self.unloads = 0
        self.notices: list[dict] = []
        self.busy = busy
        self.now = 1000.0
        self.fail = False
        self.audit = _Audit()

        def read() -> float | None:
            return self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]

        async def unload() -> None:
            if self.fail:
                raise ConnectionError("ollama down")
            self.unloads += 1

        async def notify(msg: dict) -> None:
            self.notices.append(msg)

        self.guard = MemoryGuard(
            read=read,
            unload=unload,
            busy=lambda: self.busy,
            notify=notify,
            audit=self.audit,
            unload_pct=85,
            cooldown_s=300,
            clock=lambda: self.now,
        )


async def test_below_the_threshold_nothing_happens() -> None:
    r = _Rig(84.9)
    assert not await r.guard.tick()
    assert r.unloads == 0 and not r.notices and not r.audit.events


async def test_above_it_unloads_notifies_and_audits() -> None:
    r = _Rig(91.0, 72.0)
    assert await r.guard.tick()
    assert r.unloads == 1
    assert r.notices == [{"type": "system_notice", "code": "memory_unload", "message": NOTICE}]
    (ev,) = r.audit.events
    assert ev == {
        "event": "system.memory_unload",
        "committed_pct": 91.0,
        "after_pct": 72.0,
        "threshold_pct": 85,
        "count": 1,
    }


async def test_never_mid_reply() -> None:
    r = _Rig(95.0, busy=True)
    assert not await r.guard.tick()
    assert r.unloads == 0
    r.busy = False  # the reply ended: the next check unloads
    assert await r.guard.tick()
    assert r.unloads == 1


async def test_cooldown_of_five_minutes() -> None:
    r = _Rig(95.0)
    assert await r.guard.tick()
    r.now += 299
    assert not await r.guard.tick()
    r.now += 1
    assert await r.guard.tick()
    assert r.unloads == 2


async def test_an_unload_that_fails_isnt_counted_and_retries() -> None:
    r = _Rig(95.0)
    r.fail = True
    assert not await r.guard.tick()
    assert r.unloads == 0 and not r.notices and not r.audit.events
    r.fail = False
    assert await r.guard.tick()  # no cooldown after a failure


async def test_no_reading_does_nothing() -> None:
    r = _Rig(None)
    assert not await r.guard.tick()


def test_committed_pct_reads_windows() -> None:
    import sys

    pct = committed_pct()
    if sys.platform == "win32":
        assert pct is not None and 0 < pct < 100
    else:
        assert pct is None


class _Unloading(FakeProvider):
    name = "ollama"

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.unloaded = 0

    async def unload(self) -> None:
        self.unloaded += 1


def test_the_bridge_sends_the_notice_to_the_face(make_client, settings) -> None:
    p = _Unloading()
    c = make_client(p, memory_reader=lambda: 93.0)
    guard = c.app.state.memory_guard
    assert guard is not None and guard.unload_pct == 85
    with ws_connect(c) as ws:
        recv_until(ws, lambda m: m["type"] == "state")
        assert c.portal.call(guard.tick)
        notice = recv_until(ws, lambda m: m["type"] == "system_notice")[-1]
    assert notice["message"] == NOTICE
    assert p.unloaded == 1
    lines = [
        json.loads(x)
        for f in settings.audit.dir.glob("audit-*.jsonl")
        for x in f.read_text(encoding="utf-8").splitlines()
    ]
    ev = [e for e in lines if e.get("event") == "system.memory_unload"]
    assert ev and ev[0]["committed_pct"] == 93.0


def test_a_provider_that_cant_unload_has_no_guard(make_client) -> None:
    c = make_client(FakeProvider(), memory_reader=lambda: 99.0)
    assert c.app.state.memory_guard is None
