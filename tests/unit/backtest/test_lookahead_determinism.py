"""No look-ahead and determinism of full backtest runs on synthetic data."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import pytest

from backtest.data import TickArrays
from backtest.engine import run_backtest
from backtest.metrics import compute_metrics
from backtest.output import DataSourceKind, write_run
from backtest.records import BacktestResult
from engine.config import load_risk
from engine.contracts import Bar, OrderState
from engine.market_data.bars import timeframe_ns
from engine.strategies.base import LookAheadError
from tests.unit.backtest.conftest import (
    BREAK,
    BreakoutToy,
    FixedLotRisk,
    S,
    real_risk,
    settings,
    small_synth,
    synth_spec,
)

TFS = ("5s", "15s", "1m")


def _run(ticks: TickArrays, **kw: object) -> tuple[BacktestResult, BreakoutToy]:
    strat = BreakoutToy()
    s = settings(timeframes=TFS, **kw)
    res = run_backtest(ticks.iter_ticks(), strat, FixedLotRisk("0.05"), synth_spec(), s)
    return res, strat


def _perturb_after(ticks: TickArrays, cut_ns: int) -> TickArrays:
    """Same ticks before ``cut_ns``; everything after shifted by +25.00 and re-shaped."""
    i = int(np.searchsorted(ticks.ts_ns, cut_ns, "left"))
    bid = ticks.bid_pts.copy()
    ask = ticks.ask_pts.copy()
    bid[i:] = bid[i:] + 2500 + (np.arange(len(bid) - i) % 7) * 10
    ask[i:] = bid[i:] + (ticks.ask_pts[i:] - ticks.bid_pts[i:]) * 2
    return replace(ticks, bid_pts=bid, ask_pts=ask)


class TestNoLookAhead:
    def test_future_data_cannot_change_past_decisions(self) -> None:
        ticks = small_synth()
        cut = int(ticks.ts_ns[0]) + 90 * 60 * S
        a, sa = _run(ticks)
        b, sb = _run(_perturb_after(ticks, cut))

        def decided_before(res: BacktestResult) -> list[tuple[object, ...]]:
            return [
                (o.decision_ns, o.side, o.order_type, o.limit_price, o.lots, o.arrival_ns)
                for o in res.orders
                if o.decision_ns < cut
            ]

        assert len(decided_before(a)) > 3, "scenario must produce decisions before the cut"
        assert decided_before(a) == decided_before(b)
        # Bars delivered before the cut are identical; a bar is complete before it is seen.
        seen_a = [x for x in sa.seen if x.open_ts_ns + timeframe_ns(x.tf) <= cut]
        seen_b = [x for x in sb.seen if x.open_ts_ns + timeframe_ns(x.tf) <= cut]
        assert seen_a == seen_b
        # Trades fully closed before the cut are identical too.
        closed_a = [t.trade for t in a.trades if t.trade.closed_ts_ns < cut]
        closed_b = [t.trade for t in b.trades if t.trade.closed_ts_ns < cut]
        assert closed_a == closed_b
        # ... and the perturbation really changed what came after.
        assert a.orders != b.orders

    def test_bars_are_closed_and_built_only_from_past_ticks(self) -> None:
        ticks = small_synth()
        _, strat = _run(ticks)
        ts = ticks.ts_ns
        assert strat.seen
        for bar in strat.seen:
            assert bar.closed
            end = bar.open_ts_ns + timeframe_ns(bar.tf)
            lo = int(np.searchsorted(ts, bar.open_ts_ns, "left"))
            hi = int(np.searchsorted(ts, end, "left"))
            assert bar.n_ticks == hi - lo  # exactly the ticks inside the bucket
            inside = ticks.slice(lo, hi)
            mids = [t.mid for t in inside.iter_ticks()]
            spreads = [t.spread for t in inside.iter_ticks()]
            assert (bar.o, bar.h, bar.l, bar.c) == (mids[0], max(mids), min(mids), mids[-1])
            assert bar.spread_avg == sum(spreads, D(0)) / len(spreads)

    def test_fills_never_precede_order_arrival(self) -> None:
        res, _ = _run(small_synth(), latency_jitter_ms=40)
        filled = [o for o in res.orders if o.state is OrderState.FILLED]
        assert filled
        for o in res.orders:
            assert o.arrival_ns >= o.decision_ns + 200_000_000
            if o.fill_ts_ns is not None:
                assert o.fill_ts_ns >= o.arrival_ns
        for t in res.trades:
            assert t.trade.closed_ts_ns > t.trade.opened_ts_ns

    def test_base_strategy_refuses_unclosed_bar(self) -> None:
        bar = Bar(
            tf="15s",
            open_ts_ns=0,
            o=D(1),
            h=D(1),
            l=D(1),
            c=D(1),
            n_ticks=1,
            spread_avg=D("0.1"),
            closed=False,
        )
        with pytest.raises(LookAheadError):
            BreakoutToy().on_bar(bar)


class TestDeterminism:
    def test_same_seed_and_data_give_identical_outputs(self, tmp_path: Path) -> None:
        ticks = small_synth(seed=11)
        outs = []
        for i in range(2):
            s = settings(timeframes=TFS, latency_jitter_ms=30, seed=5, initial_capital=D(125))
            spec = synth_spec(schedule=BREAK)
            res = run_backtest(ticks.iter_ticks(), BreakoutToy(), real_risk(spec), spec, s)
            m = compute_metrics(res, load_risk().gate)
            out = write_run(
                res,
                m,
                settings=s,
                spec=spec,
                data_fingerprint=ticks.fingerprint(),
                runs_dir=tmp_path / str(i),
                data_source_kind=DataSourceKind.SYNTHETIC,
            )
            outs.append((res, out))
        (ra, oa), (rb, ob) = outs
        assert ra.trades
        assert ra == rb
        assert oa.name == ob.name  # deterministic run id
        assert (oa / "metrics.json").read_text() == (ob / "metrics.json").read_text()
        for name in ("trades.parquet", "equity.parquet", "orders.parquet"):
            assert pq.read_table(oa / name).equals(pq.read_table(ob / name))
        meta_a = json.loads((oa / "meta.json").read_text())
        meta_b = json.loads((ob / "meta.json").read_text())
        meta_a.pop("created_utc")
        meta_b.pop("created_utc")
        assert meta_a == meta_b

    def test_different_seed_changes_jittered_latency(self) -> None:
        ticks = small_synth(seed=11)
        a, _ = _run(ticks, latency_jitter_ms=50, seed=1)
        b, _ = _run(ticks, latency_jitter_ms=50, seed=2)
        assert [o.arrival_ns for o in a.orders] != [o.arrival_ns for o in b.orders]
