"""momentum_v1 end to end through the backtester and the real risk engine (synthetic data)."""

from __future__ import annotations

from decimal import Decimal as D
from typing import Any

from backtest.engine import run_backtest
from engine.contracts import OrderType
from engine.strategies.momentum_v1 import MomentumV1
from tests.unit.backtest.conftest import BREAK, real_risk, settings, small_synth, synth_spec

PROPOSED_DEFAULTS: dict[str, Any] = {
    "signal_tf": "15s",
    "trend_tf": "1m",
    "mom_lookback": 8,
    "vol_lookback": 40,
    "trend_ema": 20,
    "entry_z": 2.0,
    "market_z": 3.5,
    "limit_offset_atr": "0.25",
    "sl_atr": "2.0",
    "tp_atr": "3.0",
    "min_sl_spreads": "6",
    "max_spread_atr": "0.75",
    "ttl_ms": 30_000,
    "cooldown_bars": 8,
    "max_gap_s": 120,
}
WIRING_CHECKS = {"limits_fresh", "account_fresh", "stale_data", "connected"}


def _run(seed: int = 5) -> Any:
    spec = synth_spec(schedule=BREAK)
    s = settings(timeframes=("5s", "15s", "1m"), initial_capital=D(125))
    strat = MomentumV1.from_config(PROPOSED_DEFAULTS, digits=spec.digits)
    return run_backtest(small_synth(seed=seed).iter_ticks(), strat, real_risk(spec), spec, s)


def test_runs_with_real_risk_and_always_protected() -> None:
    res = _run()
    assert res.decisions.signals > 0
    assert res.orders, "expected some approved orders on 6 h of synthetic data"
    assert not WIRING_CHECKS & set(res.decisions.reject_reasons)
    for o in res.orders:
        assert o.sl > 0
        assert o.tp > 0
        if o.order_type is OrderType.LIMIT:
            assert o.limit_price is not None
            assert o.expiry_ns == o.decision_ns + 30_000 * 1_000_000


def test_deterministic() -> None:
    a, b = _run(seed=9), _run(seed=9)
    assert a == b
