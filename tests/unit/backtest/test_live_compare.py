"""Live vs backtest report (T3.3) on fixtures written with the REAL storage writers."""

from __future__ import annotations

import json
from decimal import Decimal as D
from pathlib import Path
from uuid import UUID

import numpy as np
import pytest

from backtest.data import TickArrays, infer_digits
from backtest.fills import ExitReason
from backtest.live_compare import (
    LiveData,
    LiveFill,
    LiveOrder,
    execution_rows,
    latency_summary,
    live_fill_rate,
    load_live,
    match_trades,
    render_markdown,
    spread_stats,
)
from backtest.live_report import main
from engine.contracts import (
    AccountState,
    ClosedTrade,
    ExecutionReport,
    LatencySample,
    OrderIntent,
    OrderState,
    OrderType,
    RiskEvent,
    RiskEventKind,
    Severity,
    Side,
    Signal,
)
from engine.market_data.spec_archive import SpecArchive
from engine.storage.db import Database
from engine.storage.parquet_store import write_ticks
from tests.unit.backtest.conftest import BREAK, MS, T0, S, settings, small_synth, synth_spec
from tests.unit.backtest.test_metrics_montecarlo import trade

DAY = "2026-01-05"  # T0 is Monday 2026-01-05 00:00 UTC


def closed(pid: int, side: Side, opened: int, entry: str, exit_: str, net: str) -> ClosedTrade:
    return ClosedTrade(
        position_id=pid,
        strategy_id="momentum_v1",
        side=side,
        lots=D("0.10"),
        entry=D(entry),
        exit=D(exit_),
        pnl_gross=D(net) + D("0.70"),
        costs=D("0.70"),
        pnl_net=D(net),
        opened_ts_ns=opened,
        closed_ts_ns=opened + 60 * S,
    )


def intent(cid: int, side: Side, ot: OrderType, ts: int, limit: str | None = None) -> OrderIntent:
    sig = Signal(
        strategy_id="momentum_v1",
        ts_ns=ts,
        side=side,
        order_type=ot,
        limit_price=None if limit is None else D(limit),
        sl=D("1990.00") if side is Side.BUY else D("2010.00"),
        tp=D("2010.00") if side is Side.BUY else D("1990.00"),
        ttl_ms=30_000,
        confidence=0.5,
        reason="t",
    )
    return OrderIntent(
        client_order_id=UUID(int=cid),
        signal=sig,
        side=side,
        order_type=ot,
        lots=D("0.10"),
        limit_price=sig.limit_price,
        sl=sig.sl,
        tp=sig.tp,
        ttl_ms=30_000,
        label="momentum_v1",
    )


def fill(cid: int, ts: int, px: str, state: OrderState = OrderState.FILLED) -> ExecutionReport:
    return ExecutionReport(
        client_order_id=UUID(int=cid),
        broker_order_id=cid,
        position_id=cid,
        state=state,
        filled_lots=D("0.10"),
        fill_price=D(px),
        ts_ns=ts,
        send_ts_ns=ts - 200 * MS,
        ack_latency_ms=190.0,
        error=None,
        exec_id=f"oa:deal:{cid}",
    )


async def populate(db_path: Path) -> None:
    db = await Database.open(db_path)
    try:
        await db.add_equity_snapshot(
            AccountState(
                ts_ns=T0 - S,
                balance=D(125),
                equity=D("125.50"),
                margin_used=D(0),
                free_margin=D("125.50"),
                margin_level_pct=None,
                start_capital=D(125),
                day_start_equity=D(125),
                peak_equity=D(130),
            )
        )
        await db.upsert_order(
            intent(1, Side.BUY, OrderType.MARKET, T0 + 10 * S), "FILLED", T0 + 10 * S
        )
        await db.upsert_order(
            intent(2, Side.BUY, OrderType.LIMIT, T0 + 20 * S, "1999.90"), "FILLED", T0 + 20 * S
        )
        await db.upsert_order(
            intent(3, Side.BUY, OrderType.LIMIT, T0 + 30 * S, "1990.00"), "EXPIRED", T0 + 30 * S
        )
        await db.record_execution(fill(1, T0 + 10 * S + 300 * MS, "2000.30"))
        await db.record_execution(fill(2, T0 + 25 * S, "1999.90"))
        await db.add_closed_trade(closed(1, Side.BUY, T0 + 11 * S, "2000.30", "2001.00", "6.30"))
        other = closed(9, Side.SELL, T0 + 12 * S, "2000", "1999", "9.30")
        await db.add_closed_trade(other.model_copy(update={"strategy_id": "other"}))
        await db.add_latency_samples(
            [
                LatencySample(stage="signal_to_send", ms=2.0, ts_ns=T0 + S),
                LatencySample(stage="signal_to_send", ms=4.0, ts_ns=T0 + 2 * S),
                LatencySample(stage="send_to_ack", ms=180.0, ts_ns=T0 + S),
                LatencySample(stage="send_to_ack", ms=200.0, ts_ns=T0 + 2 * S),
                LatencySample(stage="send_to_ack", ms=999.0, ts_ns=T0 - 3600 * S),  # out of range
            ]
        )
        await db.add_risk_event(
            RiskEvent(
                kind=RiskEventKind.SPREAD_BLOCK,
                severity=Severity.WARN,
                ts_ns=T0 + 40 * S,
                message="m",
            )
        )
    finally:
        await db.close()


def fixture_ticks() -> TickArrays:
    """Decision tick (recv T0+10 s): ask 2000.20; fill-time tick (server T0+10.3 s): ask 2000.25."""
    ts = np.array([T0 + 9_905 * MS, T0 + 10_300 * MS, T0 + 20 * S], dtype=np.int64)
    recv = ts + 95 * MS
    bid = np.array([200000, 200005, 199970], dtype=np.int64)
    ask = np.array([200020, 200025, 199990], dtype=np.int64)
    return TickArrays(ts, recv, bid, ask, 2)


async def test_load_live_filters_range_and_strategy(tmp_path: Path) -> None:
    db = tmp_path / "x.sqlite"
    await populate(db)
    live = load_live(db, T0, T0 + 86_400 * S, "momentum_v1")
    assert [t.position_id for t in live.trades] == [1]  # "other" strategy excluded
    assert [o.client_order_id for o in live.orders] == [str(UUID(int=i)) for i in (1, 2, 3)]
    assert len(live.fills) == 2
    assert live.latency == {"send_to_ack": [180.0, 200.0], "signal_to_send": [2.0, 4.0]}
    assert [e.kind for e in live.risk_events] == [RiskEventKind.SPREAD_BLOCK]
    assert live.equity_at_start == D("125.50")
    assert live.notes == []


async def test_execution_slippage_and_fill_rate_hand_calculated(tmp_path: Path) -> None:
    db = tmp_path / "x.sqlite"
    await populate(db)
    live = load_live(db, T0, T0 + 86_400 * S, "momentum_v1")
    rows = {r["order_type"]: r for r in execution_rows(live, fixture_ticks())}
    m = rows["MARKET"]
    # decision quote: tick recv at T0+10 s -> ask 2000.20; fill 2000.30 -> 0.10 against us
    assert m["decision_quote"] == D("2000.20")
    assert m["adverse_vs_decision"] == D("0.10")
    # fill-time quote: server tick at T0+10.3 s -> ask 2000.25 -> pure slippage 0.05
    assert m["fill_time_quote"] == D("2000.25")
    assert m["adverse_vs_fill_quote"] == D("0.05")
    assert rows["LIMIT"]["adverse_vs_limit"] == D("0.00")
    assert live_fill_rate(live)["LIMIT"] == {"sent": 2, "filled": 1, "fill_rate": 0.5}
    assert live_fill_rate(live)["MARKET"]["fill_rate"] == 1.0


def test_latency_estimate_hand_calculated() -> None:
    live = LiveData(latency={"signal_to_send": [2.0, 4.0], "send_to_ack": [180.0, 200.0]})
    lat = latency_summary(live, fixture_ticks(), settings())
    # data lag 95 + signal_to_send p50 3 + send_to_ack p50 190 / 2 = 193 ms
    assert lat["data_lag_ms"]["p50"] == pytest.approx(95.0)
    assert lat["model_comparable_estimate_ms"] == pytest.approx(193.0)
    assert lat["model_latency_ms"] == 200
    assert latency_summary(LiveData(), None, settings())["model_comparable_estimate_ms"] is None


def test_spread_stats() -> None:
    s = spread_stats(fixture_ticks())["usd"]
    assert s["p50"] == pytest.approx(0.20)  # all three spreads are 0.20
    assert spread_stats(None) == {"n_ticks": 0, "usd": None}


def test_match_trades_closest_first_and_explanations() -> None:
    bt = [trade(0, "5", pre="0"), trade(1, "-3", pre="0")]  # BUY, opened T0 and T0+600 s
    live = [
        closed(1, Side.BUY, bt[0].trade.opened_ts_ns + 2 * S, "2000.10", "2000.00", "-1"),
        closed(2, Side.SELL, bt[1].trade.opened_ts_ns, "2000", "2000", "0"),  # wrong side
        closed(3, Side.BUY, bt[0].trade.opened_ts_ns + 4 * S, "2000", "2000", "0"),  # 2nd best
    ]
    matches, live_only, bt_only = match_trades(live, bt, 5 * S)
    assert [(m.live.position_id, m.bt.trade.position_id) for m in matches] == [(1, 0)]
    assert [t.position_id for t in live_only] == [2, 3]
    assert [t.trade.position_id for t in bt_only] == [1]


def test_infer_digits_from_storage_decimal128(tmp_path: Path) -> None:
    ticks = list(fixture_ticks().iter_ticks())
    write_ticks(tmp_path, "XAUUSD", ticks)
    assert infer_digits(tmp_path, "XAUUSD") == 2
    assert infer_digits(tmp_path, "NOPE") is None


def _report(out: Path) -> dict[str, object]:
    return json.loads((out / "report.json").read_text())  # type: ignore[no-any-return]


def test_cli_runs_cleanly_with_nothing(tmp_path: Path) -> None:
    out = main(
        [
            "--from",
            DAY,
            "--to",
            DAY,
            "--db",
            str(tmp_path / "none.sqlite"),
            "--ticks-dir",
            str(tmp_path / "ticks"),
            "--out",
            str(tmp_path / "runs"),
        ]
    )
    r = _report(out)
    assert r["live"]["n_trades"] == 0  # type: ignore[index]
    assert r["backtest"] is None
    notes = " ".join(r["notes"])  # type: ignore[arg-type]
    assert "no database" in notes
    assert "no --spec" in notes
    assert "no recorded ticks" in notes
    assert "Backtest re-run: not available" in (out / "report.md").read_text()


async def test_cli_runs_on_empty_migrated_db(tmp_path: Path) -> None:
    db = await Database.open(tmp_path / "empty.sqlite")
    await db.close()
    out = main(
        [
            "--from",
            DAY,
            "--to",
            DAY,
            "--db",
            str(tmp_path / "empty.sqlite"),
            "--ticks-dir",
            str(tmp_path / "ticks"),
            "--out",
            str(tmp_path / "runs"),
        ]
    )
    assert _report(out)["live"]["n_trades"] == 0  # type: ignore[index]


async def test_cli_end_to_end_rerun_and_match(tmp_path: Path) -> None:
    """Recorded ticks + spec + a live trade placed on top of a model trade -> matched, with
    the entry divergence explained."""
    ticks_dir, runs = tmp_path / "ticks", tmp_path / "runs"
    write_ticks(ticks_dir, "XAUUSD", list(small_synth(seed=5).iter_ticks()))
    # the spec comes from the recorder's archive (as live will write it), not from --spec
    SpecArchive(ticks_dir, "XAUUSD").record(synth_spec(schedule=BREAK), T0 - 3600 * S)
    base = [
        "--from",
        DAY,
        "--to",
        DAY,
        "--ticks-dir",
        str(ticks_dir),
        "--out",
        str(runs),
        "--capital",
        "125",
        "--symbol",
        "XAUUSD",
    ]

    first = _report(main([*base, "--db", str(tmp_path / "none.sqlite")]))
    assert "spec from the recorder's archive" in first["notes"]  # type: ignore[operator]
    model_trades = first["trades"]["backtest_only"]  # type: ignore[index]
    assert model_trades, "the re-run must produce model trades on 3 h of synthetic ticks"
    assert first["spread"]["usd"]["p50"] > 0  # type: ignore[index]
    target = model_trades[0]

    # A live trade opened 1 s after the model's, same side, entry 0.10 worse.
    db = await Database.open(tmp_path / "live.sqlite")
    side = Side(target["side"])
    await db.add_closed_trade(closed(77, side, target["opened_ts_ns"] + S, "1", "1", "0"))
    await db.close()
    second = _report(main([*base, "--db", str(tmp_path / "live.sqlite")]))
    tr = second["trades"]  # type: ignore[index]
    assert len(tr["matched"]) == 1
    m = tr["matched"][0]
    assert m["open_time_diff_ms"] == pytest.approx(1000.0)
    assert m["exit_reason_live_inferred"] == "UNKNOWN"  # no live order recorded
    assert "entry" in m["explanation"]
    assert len(tr["backtest_only"]) == len(model_trades) - 1
    assert tr["match_rate_live"] == 1.0
    md = render_markdown(second)  # type: ignore[arg-type]
    assert "Matched 1" in md


def test_live_order_dataclass_exit_inference() -> None:
    from backtest.live_compare import infer_live_exit

    o = LiveOrder(
        "c", Side.BUY, OrderType.LIMIT, D("0.1"), D(2000), D(1990), D(2010), "FILLED", 0, 0
    )
    assert infer_live_exit(closed(1, Side.BUY, 0, "2000", "1990.05", "0"), o) == ExitReason.SL.value
    assert infer_live_exit(closed(1, Side.BUY, 0, "2000", "2009.90", "0"), o) == ExitReason.TP.value
    assert infer_live_exit(closed(1, Side.BUY, 0, "2000", "2001.00", "0"), o) == "OTHER"
    assert infer_live_exit(closed(1, Side.BUY, 0, "2000", "2001.00", "0"), None) == "UNKNOWN"
    assert LiveFill("c", "FILLED", D(1), None, 0, None).fill_price is None


def test_resolve_spec_from_archive(tmp_path: Path) -> None:
    from backtest.live_report import resolve_spec

    start, end = T0, T0 + 86_400 * S
    spec_a = synth_spec(schedule=BREAK)
    spec_b = synth_spec(commission="7", schedule=BREAK)
    assert resolve_spec(None, tmp_path, "XAUUSD", start, end)[0] is None
    arch = SpecArchive(tmp_path, "XAUUSD")
    arch.record(spec_a, start + 3600 * S)  # only inside the range
    spec, note = resolve_spec(None, tmp_path, "XAUUSD", start, end)
    assert spec == spec_a
    assert "first snapshot in range" in note
    arch.record(spec_b, start - S)  # in force at the start; spec_a later -> changed mid-range
    spec, note = resolve_spec(None, tmp_path, "XAUUSD", start, end)
    assert spec == spec_b
    assert "WARNING: the spec changed within the range" in note
    explicit = tmp_path / "s.json"
    explicit.write_text(spec_a.model_dump_json())
    assert resolve_spec(explicit, tmp_path, "XAUUSD", start, end)[0] == spec_a
