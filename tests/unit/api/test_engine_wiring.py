"""T2.8: the API wired to a real engine (no second recorder, kill through the engine)."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from decimal import Decimal as D
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from engine.api import create_app
from engine.api.server import ApiServer
from engine.bus import Bus
from engine.config import AppConfig
from engine.contracts import (
    KillState,
    RiskAction,
    RiskActionKind,
    RiskEvent,
    RiskEventKind,
    Severity,
    Tick,
    Topic,
)
from engine.storage import Database
from tests.unit.api.conftest import publish, wait_for

T0 = 1_765_000_000_000_000_000


def _http(url: str, body: dict | None = None) -> int:  # type: ignore[type-arg]
    """Blocking request (run it with ``asyncio.to_thread`` so the server's loop stays free)."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return int(r.status)
    except urllib.error.HTTPError as e:
        return e.code


def test_record_false_runs_no_recorder_so_rows_are_not_doubled(
    cfg: AppConfig, bus: Bus, db: Database
) -> None:
    ev = RiskEvent(kind=RiskEventKind.MARGIN_WARN, severity=Severity.WARN, ts_ns=T0, message="m")
    # The engine's own recorder (stand-in): the real one is engine.api.recorder.Recorder.
    from engine.api.recorder import Recorder

    with TestClient(create_app(cfg, bus, db, record=False)) as c:
        assert c.portal is not None
        engine_recorder = c.portal.start_task_soon(Recorder(db).run, bus)
        c.portal.call(asyncio.sleep, 0.05)
        publish(c, bus, Topic.RISK_EVENT, ev)
        publish(c, bus, Topic.TICK, Tick(ts_ns=T0, recv_ts_ns=T0, bid=D("1"), ask=D("2")))
        assert len(wait_for(c, lambda: c.get("/risk-events").json())) == 1
        c.portal.call(asyncio.sleep, 0.3)
        assert len(c.get("/risk-events").json()) == 1  # still exactly one row
        assert c.get("/state").json()["market"]["last_tick"] is not None  # tracker still runs
        assert c.portal.call(lambda: bus.subscriber_count(Topic.RISK_EVENT)) >= 2
        bus.close  # noqa: B018 - keep the recorder's subscription until exit
        engine_recorder.cancel()


def test_default_still_records(cfg: AppConfig, bus: Bus, db: Database) -> None:
    ev = RiskEvent(kind=RiskEventKind.STALE_DATA, severity=Severity.WARN, ts_ns=T0, message="s")
    with TestClient(create_app(cfg, bus, db)) as c:
        publish(c, bus, Topic.RISK_EVENT, ev)
        assert wait_for(c, lambda: c.get("/risk-events").json())


def test_kill_calls_the_engine_handler_not_the_bus(cfg: AppConfig, bus: Bus, db: Database) -> None:
    calls: list[str] = []

    async def handler(reason: str) -> None:
        calls.append(reason)
        bus.publish(Topic.KILL, KillState(killed=True, reason=reason, ts_ns=T0))

    sub = bus.subscribe(Topic.RISK_ACTION)
    with TestClient(create_app(cfg, bus, db, kill_handler=handler)) as c:
        r = c.post("/kill", json={"confirm": "KILL"})
        assert r.status_code == 202
        assert r.json()["already_killed"] is False
        assert len(calls) == 1
        assert calls[0].startswith("manual")
        assert r.json()["kill"]["killed"] is True  # the state the handler published is visible
        assert sub._queue.empty()  # no duplicate bus action
        # Idempotent: a second press does not call the engine again.
        r2 = c.post("/kill", json={"confirm": "KILL"})
        assert r2.json()["already_killed"] is True
        assert len(calls) == 1
    sub.close()


def test_kill_still_needs_the_typed_confirmation_with_a_handler(
    cfg: AppConfig, bus: Bus, db: Database
) -> None:
    async def handler(reason: str) -> None:
        raise AssertionError("must not be called")

    with TestClient(create_app(cfg, bus, db, kill_handler=handler)) as c:
        assert c.post("/kill", json={"confirm": "nope"}).status_code == 422
        assert c.post("/kill").status_code == 422


def test_failing_kill_handler_is_a_loud_500_and_falls_back_to_the_bus(
    cfg: AppConfig, bus: Bus, db: Database
) -> None:
    async def handler(reason: str) -> None:
        raise RuntimeError("broker down")

    sub = bus.subscribe(Topic.RISK_ACTION)
    with TestClient(create_app(cfg, bus, db, kill_handler=handler)) as c:
        r = c.post("/kill", json={"confirm": "KILL"})
    assert r.status_code == 500
    assert "kill handler failed" in r.json()["detail"]
    action = sub._queue.get_nowait()[1]
    assert isinstance(action, RiskAction)
    assert action.kind is RiskActionKind.KILL
    sub.close()


async def test_api_server_serves_in_the_callers_loop_and_stops_cleanly(
    cfg: AppConfig, tmp_path: Path
) -> None:
    bus = Bus()
    db = await Database.open(tmp_path / "e.sqlite")
    killed: list[str] = []

    async def kill(reason: str) -> None:
        killed.append(reason)

    api = ApiServer(cfg, bus, db, kill=kill, port=0)
    await api.start()
    try:
        assert api.host == "127.0.0.1"
        base = f"http://127.0.0.1:{api.port}"
        assert await asyncio.to_thread(_http, f"{base}/state") == 200
        assert await asyncio.to_thread(_http, f"{base}/kill", {"confirm": "KILL"}) == 202
        assert len(killed) == 1
    finally:
        await api.stop()
    with pytest.raises(urllib.error.URLError):
        await asyncio.to_thread(_http, f"{base}/state")
    await db.close()


async def test_api_server_start_fails_loudly_when_the_port_is_taken(
    cfg: AppConfig, tmp_path: Path
) -> None:
    bus = Bus()
    db = await Database.open(tmp_path / "e2.sqlite")
    first = ApiServer(cfg, bus, db, port=0)
    await first.start()
    try:
        second = ApiServer(cfg, bus, db, port=first.port)
        with pytest.raises(RuntimeError, match=r"failed to start|did not start"):
            await second.start()
    finally:
        await first.stop()
        await db.close()


def test_bind_stays_on_loopback_by_default(cfg: AppConfig, bus: Bus, db: Database) -> None:
    assert ApiServer(cfg, bus, db, port=0).host == "127.0.0.1"
