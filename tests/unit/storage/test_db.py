from __future__ import annotations

import asyncio
import sqlite3
from decimal import Decimal as D
from pathlib import Path

import pytest

from engine.contracts import (
    ClosedTrade,
    ExecutionReport,
    KillState,
    LatencySample,
    OrderState,
    PositionsSnapshot,
    RiskEvent,
    RiskEventKind,
    Severity,
    Side,
)
from engine.storage import LATEST_VERSION, Database, migrate
from tests.unit.storage import helpers as S


@pytest.fixture
async def db(tmp_path: Path):
    d = await Database.open(tmp_path / "sub" / "x.sqlite")
    yield d
    await d.close()


def _report(state: OrderState, exec_id: str | None, ts: int = S.T0) -> ExecutionReport:
    return ExecutionReport(
        client_order_id=S.CID,
        broker_order_id=7,
        position_id=101,
        state=state,
        filled_lots=D("0.01"),
        fill_price=D("2650.10"),
        ts_ns=ts,
        send_ts_ns=ts - 1,
        ack_latency_ms=190.0,
        error=None,
        exec_id=exec_id,
    )


async def test_schema_wal_and_tables(db: Database) -> None:
    assert await db.schema_version() == LATEST_VERSION
    names = set(await db.table_names())
    assert {
        "orders",
        "executions",
        "positions",
        "closed_trades",
        "equity_snapshots",
        "risk_events",
        "latency_samples",
        "kill_state",
        "schema_version",
    } <= names
    mode = await db._read(lambda c: c.execute("PRAGMA journal_mode").fetchone()[0])
    assert mode == "wal"


def test_migrate_is_idempotent() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    assert migrate(conn) == LATEST_VERSION
    assert migrate(conn) == LATEST_VERSION
    n = conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0]
    assert n == LATEST_VERSION


def test_migrate_rejects_newer_db() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn)
    conn.execute("INSERT INTO schema_version VALUES (999, 'future', 0)")
    with pytest.raises(RuntimeError, match="newer"):
        migrate(conn)


async def test_decimals_stored_as_text(db: Database) -> None:
    await db.add_equity_snapshot(S.ACCOUNT)
    row = await db._read(
        lambda c: c.execute("SELECT typeof(equity) t, equity FROM equity_snapshots").fetchone()
    )
    assert row["t"] == "text"
    assert D(row["equity"]) == S.ACCOUNT.equity
    back = await db.equity_snapshots()
    assert back == [S.ACCOUNT]


async def test_execution_dedup_and_order_state(db: Database) -> None:
    await db.upsert_order(S.INTENT, "SENT", S.T0)
    assert await db.record_execution(_report(OrderState.FILLED, "oa:deal:1")) is True
    assert await db.record_execution(_report(OrderState.FILLED, "oa:deal:1")) is False
    orders = await db.list_orders()
    assert len(orders) == 1
    assert orders[0]["state"] == "FILLED"
    assert len(await db.list_executions(str(S.CID))) == 1


async def test_positions_replace(db: Database) -> None:
    snap = PositionsSnapshot(ts_ns=S.T0, positions=[S.POSITION], working_orders=[S.WORKING])
    await db.replace_positions(snap)
    assert [r["position_id"] for r in await db.list_positions()] == [101]
    await db.replace_positions(PositionsSnapshot(ts_ns=S.T0 + 1, positions=[], working_orders=[]))
    assert await db.list_positions() == []


async def test_closed_trades_range_and_upsert(db: Database) -> None:
    def trade(pid: int, closed: int, net: str) -> ClosedTrade:
        return ClosedTrade(
            position_id=pid,
            strategy_id="momentum_v1",
            side=Side.BUY,
            lots=D("0.01"),
            entry=D("2650.1"),
            exit=D("2651.1"),
            pnl_gross=D("1.0"),
            costs=D("0.07"),
            pnl_net=D(net),
            opened_ts_ns=closed - 10,
            closed_ts_ns=closed,
        )

    for i in range(5):
        await db.add_closed_trade(trade(i, 100 + i, "0.93"))
    await db.add_closed_trade(trade(2, 102, "0.50"))  # same position again: replaced
    got = await db.closed_trades(101, 103)
    assert [t.position_id for t in got] == [1, 2, 3]
    assert got[1].pnl_net == D("0.50")


async def test_risk_events_newest_first_and_kill_state(db: Database) -> None:
    for i in range(5):
        await db.add_risk_event(
            RiskEvent(
                kind=RiskEventKind.MARGIN_WARN,
                severity=Severity.WARN,
                ts_ns=S.T0 + i,
                message=f"m{i}",
            )
        )
    got = await db.risk_events(limit=3)
    assert [e.message for e in got] == ["m4", "m3", "m2"]

    assert await db.get_kill_state() is None
    await db.set_kill_state(KillState(killed=True, reason="manual", ts_ns=5))
    await db.set_kill_state(KillState(killed=True, reason="manual2", ts_ns=6))
    k = await db.get_kill_state()
    assert k is not None
    assert k.killed
    assert k.reason == "manual2"


async def test_latency_samples(db: Database) -> None:
    await db.add_latency_samples(
        LatencySample(stage="send_to_ack", ms=float(i), ts_ns=i) for i in range(10)
    )
    assert await db.latency_stages() == ["send_to_ack"]
    vals = await db.latency_values("send_to_ack", limit=3)
    assert vals == [9.0, 8.0, 7.0]


async def test_writes_do_not_block_event_loop(db: Database) -> None:
    """A burst of writes must leave the loop responsive (ticker keeps ticking)."""
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.001)
            ticks += 1

    t = asyncio.create_task(ticker())
    await asyncio.gather(
        *(db.add_latency_samples([LatencySample(stage="s", ms=1.0, ts_ns=i)]) for i in range(300))
    )
    t.cancel()
    assert ticks > 0
    assert len(await db.latency_values("s", limit=1000)) == 300


async def test_concurrent_reads_during_writes(db: Database) -> None:
    async def writer() -> None:
        for i in range(50):
            await db.add_equity_snapshot(S.ACCOUNT.model_copy(update={"ts_ns": i + 1}))

    async def reader() -> None:
        for _ in range(50):
            await db.equity_snapshots()

    await asyncio.gather(writer(), reader())
    assert len(await db.equity_snapshots()) == 50


def _t(pid: int, closed_s: int, pnl: str, strategy: str = "momentum_v1") -> ClosedTrade:
    day = 86_400 * 1_000_000_000
    return ClosedTrade(
        position_id=pid,
        strategy_id=strategy,
        side=Side.BUY,
        lots=D("0.01"),
        entry=D("2650"),
        exit=D("2651"),
        pnl_gross=D(pnl),
        costs=D("0"),
        pnl_net=D(pnl),
        opened_ts_ns=S.T0 + closed_s * day - 1,
        closed_ts_ns=S.T0 + closed_s * day,
    )


async def test_closed_trades_limit_keeps_newest_in_chronological_order(db: Database) -> None:
    for i in range(10):
        await db.add_closed_trade(_t(i, i, "1"))
    got = await db.closed_trades(limit=3)
    assert [t.position_id for t in got] == [7, 8, 9]


async def test_since_last_win_no_trades(db: Database) -> None:
    assert await db.closed_trades_since_last_win() == []


async def test_since_last_win_never_won_returns_all_in_order(db: Database) -> None:
    for i, pnl in enumerate(["-1", "0", "-2"]):  # a break-even trade is not a win
        await db.add_closed_trade(_t(i, i, pnl))
    got = await db.closed_trades_since_last_win()
    assert [t.position_id for t in got] == [0, 1, 2]


async def test_since_last_win_win_then_losses(db: Database) -> None:
    for i, pnl in enumerate(["-1", "2", "-1", "-3", "-0.5"]):
        await db.add_closed_trade(_t(i, i, pnl))
    got = await db.closed_trades_since_last_win()
    assert [t.position_id for t in got] == [2, 3, 4]
    await db.add_closed_trade(_t(5, 5, "0.0000001"))  # tiny win still resets the streak
    assert await db.closed_trades_since_last_win() == []


async def test_since_last_win_losses_span_several_days(db: Database) -> None:
    await db.add_closed_trade(_t(0, 0, "5"))
    for i in range(1, 6):
        await db.add_closed_trade(_t(i, i * 2, "-1"))  # one loss every other day
    got = await db.closed_trades_since_last_win()
    assert [t.position_id for t in got] == [1, 2, 3, 4, 5]
    assert got[-1].closed_ts_ns - got[0].closed_ts_ns == 8 * 86_400 * 1_000_000_000


async def test_since_last_win_per_strategy_and_limit(db: Database) -> None:
    await db.add_closed_trade(_t(0, 0, "-1", "a"))
    await db.add_closed_trade(_t(1, 1, "3", "b"))  # b wins, but a's streak is unaffected
    await db.add_closed_trade(_t(2, 2, "-1", "a"))
    assert [t.position_id for t in await db.closed_trades_since_last_win("a")] == [0, 2]
    assert [t.position_id for t in await db.closed_trades_since_last_win("b")] == []
    assert [t.position_id for t in await db.closed_trades_since_last_win()] == [2]
    assert [t.position_id for t in await db.closed_trades_since_last_win("a", limit=1)] == [2]
