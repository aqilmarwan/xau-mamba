from __future__ import annotations

import json
from decimal import Decimal as D
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from fastapi.testclient import TestClient

from engine.api import build_openapi, create_app, resolve_bind
from engine.bus import Bus
from engine.config import AppConfig
from engine.contracts import (
    AccountState,
    ClosedTrade,
    ConnectionState,
    ConnectionStatus,
    GateStatus,
    KillState,
    LatencySample,
    RiskAction,
    RiskActionKind,
    RiskEvent,
    RiskEventKind,
    Severity,
    Side,
    Tick,
    Topic,
)
from engine.storage import Database
from tests.unit.api.conftest import publish, wait_for

T0 = 1_765_000_000_000_000_000


def _account(ts: int = T0, equity: str = "125.35") -> AccountState:
    return AccountState(
        ts_ns=ts,
        balance=D("125"),
        equity=D(equity),
        margin_used=D("5.3"),
        free_margin=D("120.05"),
        margin_level_pct=D("2365.09"),
        start_capital=D("125"),
        day_start_equity=D("125"),
        peak_equity=D("126"),
    )


def test_state_starts_empty_and_not_killed(client: TestClient) -> None:
    r = client.get("/state")
    assert r.status_code == 200
    body = r.json()
    assert body["account"] is None
    assert body["positions"] == []
    assert body["kill"]["killed"] is False
    assert body["market"]["stale"] is True
    assert body["market"]["connected"] is False
    assert body["market"]["spread"] == "0"


def test_state_reflects_bus(client: TestClient, bus: Bus) -> None:
    now = T0
    publish(
        client, bus, Topic.TICK, Tick(ts_ns=now, recv_ts_ns=now, bid=D("2650.10"), ask=D("2650.25"))
    )
    publish(client, bus, Topic.ACCOUNT, _account())
    publish(
        client, bus, Topic.CONNECTION, ConnectionStatus(state=ConnectionState.CONNECTED, ts_ns=now)
    )
    publish(
        client,
        bus,
        Topic.GATE,
        GateStatus(
            strategy_id="momentum_v1",
            enabled=True,
            rolling_sharpe=1.4,
            n_trades=34,
            threshold=1.0,
            min_trades=30,
            rank=1,
            ts_ns=now,
        ),
    )
    body = wait_for(
        client,
        lambda: (
            (b := client.get("/state").json())["account"]
            and b["gate"]
            and b["market"]["last_tick"]
            and b
        ),
    )
    assert body["account"]["equity"] == "125.35"  # Decimals are strings
    assert body["market"]["spread"] == "0.15"
    assert body["market"]["stale"] is False
    assert body["market"]["connected"] is True
    assert body["gate"][0]["rolling_sharpe"] == 1.4


def test_limits_come_from_locked_config(client: TestClient, cfg: AppConfig) -> None:
    body = client.get("/limits").json()
    assert D(body["daily_loss_pct"]) == cfg.risk.limits.daily_loss_pct
    assert D(body["trailing_dd_kill_pct"]) == cfg.risk.limits.trailing_dd_kill_pct
    assert D(body["margin_warn_pct"]) == cfg.risk.margin_guard.block_entries_below_pct
    assert D(body["margin_close_pct"]) == cfg.risk.margin_guard.close_worst_below_pct
    assert body["env"] == "demo"


def test_events_are_persisted_and_served(client: TestClient, bus: Bus) -> None:
    for i in range(3):
        publish(client, bus, Topic.ACCOUNT, _account(T0 + i * 2_000_000_000, f"12{i}"))
    publish(
        client,
        bus,
        Topic.RISK_EVENT,
        RiskEvent(kind=RiskEventKind.MARGIN_WARN, severity=Severity.WARN, ts_ns=T0, message="m"),
    )
    for ms in (100.0, 200.0, 300.0):
        publish(client, bus, Topic.LATENCY, LatencySample(stage="send_to_ack", ms=ms, ts_ns=T0))
    eq = wait_for(client, lambda: (r := client.get("/equity").json()) and len(r) == 3 and r)
    assert [p["equity"] for p in eq] == ["120", "121", "122"]
    assert eq[0].keys() == {"ts_ns", "equity", "balance"}
    ev = wait_for(client, lambda: client.get("/risk-events?limit=5").json())
    assert ev[0]["kind"] == "MARGIN_WARN"
    lat = wait_for(
        client,
        lambda: (
            (s := client.get("/latency/summary").json()["stages"]).get("send_to_ack", {}).get("n")
            == 3
            and s
        ),
    )
    assert lat["send_to_ack"]["p50"] == 200.0
    assert lat["send_to_ack"]["p95"] > lat["send_to_ack"]["p50"]


def test_equity_range_and_downsample(client: TestClient, db: Database) -> None:
    import asyncio

    for i in range(50):
        asyncio.run(db.add_equity_snapshot(_account(T0 + i, "100")))
    assert len(client.get("/equity", params={"from": T0 + 10, "to": T0 + 19}).json()) == 10
    pts = client.get("/equity", params={"max_points": 5}).json()
    assert len(pts) == 5
    assert pts[-1]["ts_ns"] == T0 + 49


def test_trades_endpoint(client: TestClient, db: Database) -> None:
    import asyncio

    for i in range(3):
        asyncio.run(
            db.add_closed_trade(
                ClosedTrade(
                    position_id=i,
                    strategy_id="momentum_v1",
                    side=Side.BUY,
                    lots=D("0.01"),
                    entry=D("2650"),
                    exit=D("2651"),
                    pnl_gross=D("1"),
                    costs=D("0.07"),
                    pnl_net=D("0.93"),
                    opened_ts_ns=T0,
                    closed_ts_ns=T0 + i,
                )
            )
        )
    got = client.get("/trades", params={"from": T0 + 1}).json()
    assert [t["position_id"] for t in got] == [1, 2]
    assert got[0]["pnl_net"] == "0.93"


def test_validation_errors(client: TestClient) -> None:
    assert client.get("/equity?max_points=1").status_code == 422
    assert client.get("/risk-events?limit=0").status_code == 422
    assert client.get("/equity?from=abc").status_code == 422


# ------------------------------------------------------------------------------ kill


def test_kill_requires_exact_confirmation(client: TestClient, bus: Bus) -> None:
    sub = bus.subscribe(Topic.RISK_ACTION)
    for body in (None, {}, {"confirm": "kill"}, {"confirm": "KILL "}, {"confirm": True}):
        r = client.post("/kill", json=body)
        assert r.status_code == 422, body
    assert client.post("/kill", json={"confirm": "KILL", "x": 1}).status_code == 422
    assert sub._queue.empty()
    sub.close()


def test_kill_publishes_kill_action_once(client: TestClient, bus: Bus) -> None:
    sub = bus.subscribe(Topic.RISK_ACTION)
    r = client.post("/kill", json={"confirm": "KILL"})
    assert r.status_code == 202
    assert r.json()["accepted"] is True
    assert r.json()["already_killed"] is False
    assert sub._queue.qsize() == 1
    action = sub._queue.get_nowait()[1]
    assert isinstance(action, RiskAction)
    assert action.kind is RiskActionKind.KILL
    assert action.position_id is None
    sub.close()


def test_kill_is_idempotent_once_killed(client: TestClient, bus: Bus) -> None:
    publish(client, bus, Topic.KILL, KillState(killed=True, reason="hard loss", ts_ns=T0))
    wait_for(client, lambda: client.get("/state").json()["kill"]["killed"])
    sub = bus.subscribe(Topic.RISK_ACTION)
    r = client.post("/kill", json={"confirm": "KILL"})
    assert r.status_code == 202
    assert r.json()["already_killed"] is True
    assert r.json()["kill"]["reason"] == "hard loss"
    assert sub._queue.empty()
    sub.close()


def test_kill_state_survives_restart(cfg: AppConfig, db: Database) -> None:
    import asyncio

    asyncio.run(db.set_kill_state(KillState(killed=True, reason="persisted", ts_ns=T0)))
    with TestClient(create_app(cfg, Bus(), db)) as c:
        assert c.get("/state").json()["kill"]["reason"] == "persisted"


def test_there_is_no_reset_endpoint(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert not [p for p in paths if "reset" in p.lower() or "unkill" in p.lower()]
    for method in ("post", "put", "delete", "patch"):
        r = getattr(client, method)("/reset")
        assert r.status_code in (404, 405)
    assert set(paths["/kill"]) == {"post"}


# ------------------------------------------------------------------------- backtests


def _make_run(root: Path, run_id: str, *, with_equity: bool = True) -> None:
    d = root / run_id
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"seed": 1, "git_sha": "abc"}))
    (d / "metrics.json").write_text(json.dumps({"sharpe_after_costs": 1.2, "n_trades": 2}))
    if with_equity:
        pq.write_table(
            pa.table({"ts_ns": [1, 2, 3], "equity": [125.0, 126.5, 124.0]}), d / "equity.parquet"
        )
        pq.write_table(pa.table({"pnl": [1.0, -2.0]}), d / "trades.parquet")


def test_backtests_listing_and_detail(client: TestClient, cfg: AppConfig) -> None:
    root = cfg.engine.storage.runs_dir
    assert client.get("/backtests").json() == []
    _make_run(root, "2026-01-01_a")
    _make_run(root, "2026-02-01_b", with_equity=False)
    (root / "no_metrics").mkdir()
    runs = client.get("/backtests").json()
    assert [r["run_id"] for r in runs] == ["2026-02-01_b", "2026-01-01_a"]
    assert runs[1]["metrics"]["sharpe_after_costs"] == 1.2
    d = client.get("/backtests/2026-01-01_a").json()
    assert [p["equity"] for p in d["equity"]] == ["125.0", "126.5", "124.0"]
    assert d["n_trades"] == 2
    assert client.get("/backtests/2026-02-01_b").json()["equity"] == []


def test_backtest_unknown_and_traversal(client: TestClient, cfg: AppConfig, tmp_path: Path) -> None:
    _make_run(cfg.engine.storage.runs_dir, "ok")
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "metrics.json").write_text("{}")
    for rid in ("nope", "..", "%2e%2e%2fsecret", "..%2fsecret", ".hidden"):
        assert client.get(f"/backtests/{rid}").status_code == 404, rid


# --------------------------------------------------------------------- openapi / bind


def test_openapi_has_ws_schemas_and_string_decimals(client: TestClient) -> None:
    doc = build_openapi(client.app)  # type: ignore[arg-type]
    schemas = doc["components"]["schemas"]
    assert "WsMessage" in schemas
    for name in ("WsTick", "WsAccount", "WsKill", "WsRiskDecision", "WsOrderReport"):
        assert name in schemas, name
    assert schemas["Tick"]["properties"]["bid"]["type"] == "string"
    assert schemas["AccountState"]["properties"]["equity"]["type"] == "string"
    # nullable Decimal stays nullable
    mlp = schemas["AccountState"]["properties"]["margin_level_pct"]
    assert {"type": "null"} in mlp["anyOf"]
    assert schemas["WsTick"]["properties"]["type"]["const"] == "tick"
    assert "/openapi.json" not in doc["paths"]


def test_bind_defaults_to_loopback() -> None:
    assert resolve_bind("127.0.0.1", False) == "127.0.0.1"
    assert resolve_bind("0.0.0.0", False) == "127.0.0.1"
    assert resolve_bind("192.168.1.5", False) == "127.0.0.1"
    assert resolve_bind("127.0.0.1", True) == "0.0.0.0"


def test_app_has_no_cors_headers(client: TestClient) -> None:
    r = client.get("/state", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in r.headers


def test_closed_trade_topic_is_recorded_and_served(client: TestClient, bus: Bus) -> None:
    t = ClosedTrade(
        position_id=9,
        strategy_id="momentum_v1",
        side=Side.SELL,
        lots=D("0.01"),
        entry=D("2650"),
        exit=D("2648"),
        pnl_gross=D("2"),
        costs=D("0.07"),
        pnl_net=D("1.93"),
        opened_ts_ns=T0,
        closed_ts_ns=T0 + 5,
    )
    publish(client, bus, Topic.TRADE_CLOSED, t)
    got = wait_for(client, lambda: client.get("/trades").json())
    assert got[0]["position_id"] == 9
    assert got[0]["pnl_net"] == "1.93"
