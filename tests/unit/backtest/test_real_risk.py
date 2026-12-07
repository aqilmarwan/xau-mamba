"""T1.14: the backtest drives the real DefaultRiskEngine exactly as live will (ADR-011)."""

from __future__ import annotations

from decimal import Decimal as D

from backtest.engine import Backtester, run_backtest
from backtest.fills import ExitReason
from engine.contracts import OrderType, RiskEventKind, Side, Signal, Tick
from engine.risk.filters import next_trading_day_start_ns
from tests.unit.backtest.conftest import (
    BREAK,
    T0,
    BreakoutToy,
    ScriptedStrategy,
    real_risk,
    settings,
    signal,
    small_synth,
    synth_spec,
    tick,
)

H = 3_600_000  # ms
WIRING_CHECKS = {"limits_fresh", "account_fresh", "stale_data", "connected"}


def test_wiring_never_fails_closed_on_synthetic_run() -> None:
    spec = synth_spec(schedule=BREAK)
    s = settings(timeframes=("5s", "15s", "1m"), initial_capital=D(125))
    res = run_backtest(small_synth().iter_ticks(), BreakoutToy(), real_risk(spec), spec, s)
    assert res.decisions.approved > 0
    assert res.trades
    assert not WIRING_CHECKS & set(res.decisions.reject_reasons)
    # full-margin sizing from the real engine: never above the tranche-1 budget at 125
    assert all(o.lots <= D("0.16") for o in res.orders)


def test_daily_limit_locks_until_next_trading_day() -> None:
    """Hand-calculated with the locked risk.yaml and the SYNTHETIC spec (leverage 500,
    commission 3.5/lot/side, break 21:00-22:00 UTC):
    - Sizing at 125: margin/min lot = 2000.20 x 1 / 500 = 4.0004 -> tranche 67.5 -> 0.16 lot;
      max loss 25 / ((10 + 0.20 spread + 0.20 buffer) x 100 + 7) = 0.0238 -> 0.02 lot.
    - Fill 2000.25 (ask + 0.05); SL re-anchored 1990.25; gap -> SL fills at 1980.00 - 0.05.
    - P&L (1979.95 - 2000.25) x 2 = -40.60; commission 2 x 0.07 -> net -40.74; equity 84.26,
      which is 32.6% below the day start (limit 25%) -> DAILY_LIMIT, locked until 22:00."""
    spec = synth_spec(schedule=BREAK)

    def buy(t: Tick) -> Signal:  # SL 10.00 below / TP 20.00 above the signal tick's ask
        return signal(t, Side.BUY, OrderType.MARKET, sl=str(t.ask - 10), tp=str(t.ask + 20))

    ticks = [
        tick(1 * H, "2000.00", "2000.20"),  # signal 1
        tick(1 * H + 300, "2000.00", "2000.20"),  # fill
        tick(1 * H + 1000, "1990.00", "1990.20"),  # SL touched
        tick(1 * H + 2000, "1980.00", "1980.20"),  # SL fill on the next tick; daily limit
        tick(2 * H, "1980.00", "1980.20"),  # signal 2: locked
        tick(23 * H, "1980.00", "1980.20"),  # signal 3: next trading day (opened 22:00)
        tick(23 * H + 300, "1980.00", "1980.20"),  # fill
    ]
    risk = real_risk(spec)
    bt = Backtester(
        ScriptedStrategy({0: buy, 4: buy, 5: buy}), risk, spec, settings(initial_capital=D(125))
    )
    res = bt.run(ticks)

    first, second = res.trades
    assert first.trade.lots == D("0.02")
    assert first.exit_reason is ExitReason.SL
    assert first.trade.exit == D("1979.95")
    assert first.trade.pnl_net == D("-40.74")
    assert [e.kind for e in res.risk_events].count(RiskEventKind.DAILY_LIMIT) == 1
    assert res.decisions.approved == 2
    assert res.decisions.reject_reasons == {"daily_loss_limit": 1}
    assert risk.day_lock_until_ns is None  # released on the next trading day
    assert next_trading_day_start_ns(BREAK, ticks[3].recv_ts_ns) == T0 + 22 * H * 1_000_000
    # day records: day 1 ends at 84.26; day 2 starts there
    d1, d2 = res.days
    assert d1.end_equity == D("84.26")
    assert d2.start_equity == D("84.26")
    assert second.exit_reason is ExitReason.END_OF_DATA
    # sizing on day 2 from equity 84.26: 0.2 x 84.26 / 1047 = 0.016 -> 0.01 lot
    assert second.trade.lots == D("0.01")


def test_cached_day_boundaries_match_direct_computation() -> None:
    from backtest.synthetic import SYNTHETIC_REGIMES, Regime, SyntheticConfig, generate_ticks
    from engine.risk.filters import trading_day_start_ns

    slow = tuple(Regime(r.name, 0.0, r.vol_per_sqrt_s, 0.05, 1.0) for r in SYNTHETIC_REGIMES)
    ticks = generate_ticks(
        SyntheticConfig(start_ns=T0, days=3, seed=1, regimes=slow, schedule=BREAK)
    )
    res = run_backtest(
        ticks.iter_ticks(),
        ScriptedStrategy({}),
        real_risk(synth_spec(schedule=BREAK)),
        synth_spec(schedule=BREAK),
        settings(),
    )
    expected = sorted({trading_day_start_ns(BREAK, int(t)) for t in ticks.recv_ts_ns})
    assert [d.day_ns for d in res.days] == expected
    assert len(expected) == 4  # Mon..Wed UTC spans 4 trading days (each opens 22:00 the day before)
