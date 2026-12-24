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

    def __init__(
        self,
        *readings: float | None,
        busy: bool = False,
        grace: float = 0,
        sustain: int = 1,
        armed: bool = True,
    ) -> None:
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
            startup_grace_s=grace,
            sustain_checks=sustain,
            clock=lambda: self.now,
        )
        if armed:
            self.readings.insert(0, 50.0)  # arm() logs one reading
            self.guard.arm()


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


async def test_a_one_check_spike_does_not_unload() -> None:
    r = _Rig(97.0, 70.0, 97.0, 97.0, 70.0, sustain=3)
    for _ in range(5):
        assert not await r.guard.tick()
        r.now += 15
    assert r.unloads == 0


async def test_three_checks_in_a_row_unload() -> None:
    r = _Rig(91.0, 92.0, 93.0, 60.0, sustain=3)
    assert not await r.guard.tick()  # 91
    assert not await r.guard.tick()  # 92
    assert await r.guard.tick()  # 93: third in a row
    assert r.unloads == 1 and r.guard.streak == 0


async def test_a_busy_check_keeps_the_count() -> None:
    r = _Rig(91.0, 92.0, 93.0, 94.0, sustain=3, busy=True)
    for _ in range(3):
        assert not await r.guard.tick()
    r.busy = False
    assert await r.guard.tick()  # still above after the reply: unload now


async def test_not_before_the_warm_up_finishes() -> None:
    r = _Rig(98.0, sustain=1, armed=False)
    for _ in range(10):
        assert not await r.guard.tick()
        r.now += 15
    assert r.unloads == 0


async def test_the_grace_period_is_respected() -> None:
    r = _Rig(98.0, grace=120, sustain=3)
    for _ in range(8):  # 0..105 s after the warm-up: all inside the grace period
        assert not await r.guard.tick()
        r.now += 15
    assert r.now - r.guard.armed_at == 120
    assert not await r.guard.tick()  # 120 s: first check that counts
    r.now += 15
    assert not await r.guard.tick()
    r.now += 15
    assert await r.guard.tick()  # third in a row after the grace period
    assert r.unloads == 1


async def test_run_forever_waits_for_the_warm_up(monkeypatch) -> None:
    import asyncio

    r = _Rig(98.0, armed=False)
    r.guard.check_s = 0.01
    gate = asyncio.Event()

    async def warm() -> None:
        await gate.wait()

    w = asyncio.create_task(warm())
    t = asyncio.create_task(r.guard.run_forever([w]))
    await asyncio.sleep(0.05)
    assert r.guard.armed_at is None and r.unloads == 0
    gate.set()
    await asyncio.sleep(0.05)
    t.cancel()
    assert r.guard.armed_at is not None and r.unloads >= 1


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
    assert guard is not None and guard.unload_pct == 90
    assert guard.startup_grace_s == 120 and guard.sustain_checks == 3
    guard.startup_grace_s, guard.sustain_checks = 0, 1
    guard.arm()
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
