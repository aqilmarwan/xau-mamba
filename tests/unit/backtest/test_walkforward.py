"""Walk-forward building blocks."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal as D

import pytest

from backtest.records import BacktestResult
from backtest.synthetic import SYNTHETIC_REGIMES, Regime, SyntheticConfig
from backtest.walkforward import (
    OPEN_END_NS,
    Fold,
    Job,
    SwitchingStrategy,
    SyntheticSource,
    load_ticks,
    make_folds,
    relaxed_limits,
    run_job,
    run_jobs,
    select,
    trading_days,
    window_score,
)
from engine.config import NewsCalendar, RiskConfig
from engine.contracts import Bar, OrderType, Side, Signal, Tick
from engine.risk.filters import trading_day_start_ns
from tests.unit.backtest.conftest import BREAK, T0, S, settings, synth_spec
from tests.unit.backtest.test_metrics_montecarlo import result, trade
from tests.unit.backtest.test_momentum_backtest import PROPOSED_DEFAULTS

DAY = 86_400 * S


def test_make_folds() -> None:
    days = [i * 10 for i in range(11)]
    # fold k: train days[3k : 3k+5], test days[3k+5 : 3k+8]; the last test runs to the open end
    assert make_folds(days, train_days=5, test_days=3) == [
        Fold(0, 0, 50, 50, 80),
        Fold(1, 30, 80, 80, OPEN_END_NS),
    ]
    assert make_folds(days[:7], 5, 3) == []
    with pytest.raises(ValueError, match="positive"):
        make_folds(days, 0, 3)


def test_select_uses_train_window_only() -> None:
    # trade(i, ..., day=d) closes at T0 + d*DAY + i*600 s + 60 s
    good_in_train = result(
        [trade(0, "10", pre="0"), trade(1, "8", pre="0"), trade(2, "-1", pre="0")], [], []
    )
    great_in_test = result(
        [
            trade(0, "-5", pre="0"),
            trade(1, "1", pre="0"),
            trade(2, "50", pre="0", day=2),
            trade(3, "60", pre="0", day=2),
        ],
        [],
        [],
    )
    fold = Fold(0, T0, T0 + DAY, T0 + DAY, T0 + 3 * DAY)
    assert select([great_in_test, good_in_train], fold, min_trades=2) == (
        1,
        window_score(good_in_train, T0, T0 + DAY, 2),
    )
    # nothing qualifies -> index 0, score None
    assert select([great_in_test], fold, min_trades=5) == (0, None)


class Rec:
    def __init__(self, sid: str, emit: bool) -> None:
        self.strategy_id = sid
        self.emit = emit
        self.bars: list[Bar] = []

    def warmup(self, bars: Sequence[Bar]) -> None:
        self.bars.extend(bars)

    def on_tick(self, tick: Tick) -> Signal | None:
        return None

    def on_bar(self, bar: Bar) -> Signal | None:
        self.bars.append(bar)
        return Signal(
            strategy_id=self.strategy_id,
            ts_ns=bar.open_ts_ns,
            side=Side.BUY,
            order_type=OrderType.MARKET,
            limit_price=None,
            sl=D(1),
            tp=D(3),
            ttl_ms=1,
            confidence=0.5,
            reason="a" if self.emit else "b",
        )


def test_switching_strategy_routes_and_keeps_all_warm() -> None:
    a, b = Rec("m", True), Rec("m", False)
    sw = SwitchingStrategy("m", [(100 * S, 200 * S, a), (200 * S, 300 * S, b)])

    def bar(t: int) -> Bar:
        return Bar(
            tf="1s",
            open_ts_ns=t * S,
            o=D(1),
            h=D(1),
            l=D(1),
            c=D(1),
            n_ticks=1,
            spread_avg=D(0),
            closed=True,
        )

    assert sw.on_bar(bar(50)) is None  # before the first segment
    s1 = sw.on_bar(bar(150))
    s2 = sw.on_bar(bar(250))
    assert s1 is not None
    assert s1.reason == "a"
    assert s2 is not None
    assert s2.reason == "b"
    assert sw.on_bar(bar(300)) is None  # ends at 300 s, bar ends at 301 s
    assert len(a.bars) == len(b.bars) == 4  # both saw every bar
    assert sw.required_timeframes == ()  # candidates declare none
    with pytest.raises(ValueError, match="strategy_id"):
        SwitchingStrategy("m", [(0, 1, Rec("other", True))])


def _slow_source(days: int = 3) -> SyntheticSource:
    regimes = tuple(
        Regime(r.name, r.drift_per_s, r.vol_per_sqrt_s, 0.05, r.spread_mult)
        for r in SYNTHETIC_REGIMES
    )
    return SyntheticSource(
        SyntheticConfig(start_ns=T0, days=days, seed=2, regimes=regimes, schedule=BREAK)
    )


def test_trading_days_match_per_tick_definition() -> None:
    src = _slow_source()
    ticks = load_ticks(src)
    spec = synth_spec(schedule=BREAK)
    expected = sorted({trading_day_start_ns(BREAK, int(t)) for t in ticks.recv_ts_ns})
    assert trading_days(ticks, spec) == expected


def test_relaxed_limits_only_touch_limits(risk_cfg: RiskConfig) -> None:
    r = relaxed_limits(risk_cfg)
    assert r.limits.trailing_dd_kill_pct == 1
    assert r.limits.hard_loss_kill_pct == 1
    assert r.limits.daily_loss_pct == 1
    assert r.limits.consecutive_losses == 1_000_000
    assert r.sizing == risk_cfg.sizing
    assert r.filters == risk_cfg.filters
    assert r.margin_guard == risk_cfg.margin_guard
    assert r.limits.max_orders_per_minute == risk_cfg.limits.max_orders_per_minute


FAST_PARAMS = {
    **PROPOSED_DEFAULTS,
    "mom_lookback": 3,
    "vol_lookback": 5,
    "trend_ema": 2,
    "entry_z": 1.0,
    "cooldown_bars": 1,
}
TWO_HOURS = (T0 + 3600 * S, T0 + 3 * 3600 * S)


def _jobs(risk_cfg: RiskConfig) -> list[Job]:
    """Two small jobs: 2 hours of quarter-rate synthetic ticks, short lookbacks."""
    quarter = tuple(
        Regime(r.name, r.drift_per_s, r.vol_per_sqrt_s, r.tick_rate_hz / 4, r.spread_mult)
        for r in SYNTHETIC_REGIMES
    )
    src = SyntheticSource(
        SyntheticConfig(start_ns=T0, days=1, seed=4, schedule=BREAK, regimes=quarter)
    )
    spec = synth_spec(schedule=BREAK)
    s = settings(timeframes=("15s", "1m"), initial_capital=D(125))
    return [
        Job(
            f"j{i}",
            src,
            spec,
            s,
            relaxed_limits(risk_cfg),
            NewsCalendar(),
            "momentum_v1",
            {**FAST_PARAMS, "entry_z": z},
            window=TWO_HOURS,
        )
        for i, z in enumerate((1.0, 1.5))
    ]


def test_parallel_equals_sequential(risk_cfg: RiskConfig) -> None:
    jobs = _jobs(risk_cfg)
    par = run_jobs(jobs, workers=2)
    seq = [run_job(j) for j in jobs]
    assert par == seq
    assert all(isinstance(r, BacktestResult) for r in par)
    assert par[0].trades
    assert par[0] != par[1]  # the jobs really differ


def test_switching_job_trades_only_inside_segments(risk_cfg: RiskConfig) -> None:
    base = _jobs(risk_cfg)[0]
    seg = (T0 + 2 * 3600 * S, T0 + 3 * 3600 * S, FAST_PARAMS)
    res = run_job(replace(base, switching=(seg,)))
    assert res.orders
    assert all(seg[0] <= o.decision_ns < seg[1] + 15 * S for o in res.orders)
    assert res.first_ts_ns >= TWO_HOURS[0]
