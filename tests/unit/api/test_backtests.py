from __future__ import annotations

import asyncio
import json
from decimal import Decimal as D
from pathlib import Path
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq
from fastapi.testclient import TestClient

from engine.api import backtests
from engine.bus import Bus
from engine.config import AppConfig
from engine.contracts import (
    ClosedTrade,
    ExecutionReport,
    LatencySample,
    OrderIntent,
    OrderState,
    OrderType,
    Side,
    Signal,
    Topic,
)
from engine.storage import Database
from tests.unit.api.conftest import publish, wait_for

T0 = 1_765_000_000_000_000_000


def make_run(
    root: Path,
    run_id: str,
    *,
    created: str = "2026-01-01T00:00:00+00:00",
    equity: list[float] | None = None,
    with_files: bool = True,
) -> Path:
    d = root / run_id
    d.mkdir(parents=True)
    (d / "meta.json").write_text(
        json.dumps(
            {
                "strategy_id": "toy",
                "created_utc": created,
                "data_source": "synthetic",
                "data": {"first_ts_ns": T0, "last_ts_ns": T0 + 10**12},
                "settings": {"latency_ms": 200},
            }
        )
    )
    (d / "metrics.json").write_text(
        json.dumps(
            {
                "after_costs": {
                    "n_trades": 9,
                    "net_pnl_usd": "42.80",
                    "total_return_pct": 34.2,
                    "max_drawdown_pct": 40.3,
                    "sharpe_per_trade_gate": 0.26,
                },
                "execution": {"fill_rate": 0.43, "orders_sent": 21, "orders_filled": 9},
                "pre_cost": {"label": "PRE-COST", "net_pnl_usd": "77.52"},
                "risk": {"killed": True},
            }
        )
    )
    if with_files:
        eq = equity or [125.0, 150.0, 90.0, 120.0]
        pq.write_table(
            pa.table(
                {
                    "ts_ns": list(range(T0, T0 + len(eq))),
                    "balance": [str(x) for x in eq],
                    "equity": [str(x) for x in eq],
                }
            ),
            d / "equity.parquet",
        )
        pq.write_table(pa.table({"pnl_net": ["1", "2"]}), d / "trades.parquet")
        pq.write_table(
            pa.table(
                {
                    "state": ["FILLED", "FILLED", "EXPIRED"],
                    "side": ["BUY", "SELL", "BUY"],
                    "limit_price": ["2650.00", "2650.00", "2650.00"],
                    "fill_price": ["2649.90", "2649.70", None],  # BUY better 0.10, SELL worse 0.30
                }
            ),
            d / "orders.parquet",
        )
    return d


def test_listing_summaries_newest_first_and_tolerant(client: TestClient, cfg: AppConfig) -> None:
    root = cfg.engine.storage.runs_dir
    assert client.get("/backtests").json() == []
    make_run(root, "a", created="2026-01-01T00:00:00+00:00")
    make_run(root, "b", created="2026-02-01T00:00:00+00:00", with_files=False)
    (root / "no_metrics").mkdir()
    bare = root / "bare"
    bare.mkdir()
    (bare / "metrics.json").write_text("{}")  # empty/old writer: still lists, all fields None
    runs = client.get("/backtests").json()
    assert [r["run_id"] for r in runs] == ["b", "a", "bare"]
    a = runs[1]
    assert a["net_pnl_usd"] == "42.80"
    assert a["sharpe_per_trade_gate"] == 0.26
    assert a["fill_rate"] == 0.43
    assert a["killed"] is True
    assert runs[2]["n_trades"] is None
    assert runs[2]["killed"] is None


def test_detail_has_equity_with_drawdown(client: TestClient, cfg: AppConfig) -> None:
    make_run(cfg.engine.storage.runs_dir, "r")
    d = client.get("/backtests/r").json()
    assert [p["drawdown_pct"] for p in d["equity"]] == [0.0, 0.0, 40.0, 20.0]
    assert d["equity"][0]["equity"] == "125.0"
    assert d["n_trades_file"] == 2
    assert d["metrics"]["pre_cost"]["label"] == "PRE-COST"
    assert d["meta"]["strategy_id"] == "toy"


def test_equity_downsample_keeps_peak_and_trough(tmp_path: Path) -> None:
    eq = [100.0 + (i % 50) for i in range(10_000)]
    eq[5003] = 1.0  # a single deep trough
    d = make_run(tmp_path, "big", equity=eq)
    pts = backtests.equity_series(d / "equity.parquet", limit=200)
    assert len(pts) <= 201
    assert max(p.drawdown_pct for p in pts) > 98  # the trough survived
    assert pts[-1].ts_ns == T0 + 9999


def test_missing_equity_gives_empty_series(client: TestClient, cfg: AppConfig) -> None:
    make_run(cfg.engine.storage.runs_dir, "n", with_files=False)
    d = client.get("/backtests/n").json()
    assert d["equity"] == []
    assert d["n_trades_file"] == 0


def test_unknown_and_traversal(client: TestClient, cfg: AppConfig, tmp_path: Path) -> None:
    make_run(cfg.engine.storage.runs_dir, "ok")
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "metrics.json").write_text("{}")
    for rid in ("nope", "..", "%2e%2e%2fsecret", "..%2fsecret", ".hidden"):
        assert client.get(f"/backtests/{rid}").status_code == 404, rid
        assert client.get(f"/backtests/{rid}/comparison").status_code == 404, rid


def test_comparison_with_no_live_data_is_graceful(client: TestClient, cfg: AppConfig) -> None:
    make_run(cfg.engine.storage.runs_dir, "r")
    c = client.get("/backtests/r/comparison").json()
    bt, live = c["backtest"], c["live"]
    assert bt["label"] == "backtest"
    assert bt["fill_rate"] == 0.43
    assert bt["orders_sent"] == 3
    assert bt["orders_filled"] == 2
    assert abs(bt["avg_slippage_usd_per_oz"] - 0.10) < 1e-9  # mean(-0.10, +0.30)
    assert bt["latency_p50_ms"] == 200.0
    assert "assumed" in bt["latency_note"]
    assert live["label"] == "demo"
    assert live["n_trades"] == 0
    for k in ("fill_rate", "sharpe_per_trade", "avg_slippage_usd_per_oz", "net_pnl_usd"):
        assert live[k] is None, k
    assert live["latency_p50_ms"] is None
    assert any("No demo trades" in n for n in c["notes"])


def _trade(pid: int, pnl: str) -> ClosedTrade:
    return ClosedTrade(
        position_id=pid,
        strategy_id="toy",
        side=Side.BUY,
        lots=D("0.01"),
        entry=D("2650"),
        exit=D("2651"),
        pnl_gross=D("1"),
        costs=D("0.07"),
        pnl_net=D(pnl),
        opened_ts_ns=T0 + pid,
        closed_ts_ns=T0 + pid + 10,
    )


def test_comparison_with_live_data(client: TestClient, bus: Bus, cfg: AppConfig) -> None:
    make_run(cfg.engine.storage.runs_dir, "r")
    for i, pnl in enumerate(["1.0", "-0.5", "0.8"]):
        publish(client, bus, Topic.TRADE_CLOSED, _trade(i, pnl))
    sig = Signal(
        strategy_id="toy",
        ts_ns=T0,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        limit_price=D("2650.00"),
        sl=D("2648"),
        tp=D("2654"),
        ttl_ms=5000,
        confidence=0.5,
        reason="x",
    )
    ids = [UUID(int=1), UUID(int=2)]
    for i, cid in enumerate(ids):
        publish(
            client,
            bus,
            Topic.ORDER_INTENT,
            OrderIntent(
                client_order_id=cid,
                signal=sig,
                side=Side.BUY,
                order_type=OrderType.LIMIT,
                lots=D("0.01"),
                limit_price=D("2650.00"),
                sl=D("2648"),
                tp=D("2654"),
                ttl_ms=5000,
                label="toy",
            ),
        )
        state = OrderState.FILLED if i == 0 else OrderState.EXPIRED
        publish(
            client,
            bus,
            Topic.ORDER_REPORT,
            ExecutionReport(
                client_order_id=cid,
                broker_order_id=i + 1,
                position_id=None,
                state=state,
                filled_lots=D("0.01") if i == 0 else D(0),
                fill_price=D("2650.20") if i == 0 else None,  # BUY filled 0.20 worse
                ts_ns=T0 + i,
                send_ts_ns=None,
                ack_latency_ms=None,
                error=None,
                exec_id=f"e{i}",
            ),
        )
    for ms in (180.0, 220.0):
        publish(client, bus, Topic.LATENCY, LatencySample(stage="send_to_ack", ms=ms, ts_ns=T0))

    def ready() -> object:
        c = client.get("/backtests/r/comparison").json()
        lv = c["live"]
        ok = lv["n_trades"] == 3 and lv["orders_sent"] == 2 and lv["latency_p50_ms"] == 200.0
        return c if ok else None

    live = wait_for(client, ready)["live"]
    assert live["orders_filled"] == 1
    assert live["fill_rate"] == 0.5
    assert abs(live["avg_slippage_usd_per_oz"] - 0.20) < 1e-9
    assert live["net_pnl_usd"] == "1.3"
    assert live["sharpe_per_trade"] is not None
    assert live["latency_note"] == "measured: send_to_ack"
    assert any(
        "Sharpe is not meaningful" in n
        for n in client.get("/backtests/r/comparison").json()["notes"]
    )


def test_live_sharpe_uses_the_gate_definition() -> None:
    from engine.gate.sharpe_gate import per_trade_return, rolling_sharpe

    trades = [_trade(i, p) for i, p in enumerate(["1.0", "-0.5", "0.8", "0.3"])]
    side = backtests.live_side("demo", trades, [], [], None)
    expected = rolling_sharpe(r for t in trades if (r := per_trade_return(t)) is not None)
    assert expected is not None
    assert side.sharpe_per_trade == float(expected)
    assert side.fill_rate is None  # no orders: no rate, not 0


def test_db_range_queries(db: Database) -> None:
    from tests.unit.storage.helpers import INTENT

    asyncio.run(db.upsert_order(INTENT, "SENT", 100))
    assert len(asyncio.run(db.orders_between(50, 150))) == 1
    assert asyncio.run(db.orders_between(101, 150)) == []
