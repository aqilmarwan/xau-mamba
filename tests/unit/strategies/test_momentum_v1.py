"""momentum_v1 against a hand-calculated scenario.

Scenario (vol_lookback 5, mom_lookback 3, trend EMA(2) on 1m):
- 15s closes 2000.0, 2000.2, 2000.0, 2000.2, 2000.0, 2000.2, 2000.0, then a burst to 2000.6.
  Bars span close +/- 0.10.
- Deque keeps the last 6 closes: 2000.0, 2000.2, 2000.0, 2000.2, 2000.0, 2000.6.
  diffs 0.2, -0.2, 0.2, -0.2, 0.6 -> sample sd = sqrt(0.448 / 4) = 0.334664.
  z = (2000.6 - 2000.0) / (0.334664 x sqrt(3)) = 1.035 >= entry_z 1.0.
- ATR over the last 5 true ranges: 0.3, 0.3, 0.3, 0.3, 0.7 (the burst bar against the
  previous close 2000.0) -> 0.38.
- Last tick bid 2000.55 / ask 2000.65, spread 0.10 (<= 0.5 x ATR = 0.19).
- SL distance = max(1.5 x 0.38 = 0.57, 4 x 0.10 = 0.40) = 0.57; TP = 0.57 x 3 / 1.5 = 1.14.
- LIMIT: mid 2000.60 - 0.25 x 0.38 = 2000.505 -> 2000.50 (half-even), below the bid.
  SL 1999.93, TP 2001.64.
"""

from __future__ import annotations

from decimal import Decimal as D
from typing import Any

import pytest
from pydantic import ValidationError

from engine.contracts import Bar, OrderType, Side, Signal, Strategy, Tick
from engine.strategies.momentum_v1 import MomentumV1, MomentumV1Params

S = 1_000_000_000
T0 = 1_767_571_200 * S

BASE: dict[str, Any] = {
    "signal_tf": "15s",
    "trend_tf": "1m",
    "mom_lookback": 3,
    "vol_lookback": 5,
    "trend_ema": 2,
    "entry_z": 1.0,
    "market_z": 3.0,
    "limit_offset_atr": "0.25",
    "sl_atr": "1.5",
    "tp_atr": "3",
    "min_sl_spreads": "4",
    "max_spread_atr": "0.5",
    "ttl_ms": 30_000,
    "cooldown_bars": 0,
    "max_gap_s": 120,
}
UP = [2000.0, 2000.2, 2000.0, 2000.2, 2000.0, 2000.2, 2000.0, 2000.6]


def mk(**kw: Any) -> MomentumV1:
    return MomentumV1.from_config({**BASE, **kw}, digits=2)


def bar(tf: str, open_ns: int, c: float) -> Bar:
    cd = D(str(c))
    return Bar(
        tf=tf,
        open_ts_ns=open_ns,
        o=cd,
        h=cd + D("0.1"),
        l=cd - D("0.1"),
        c=cd,
        n_ticks=10,
        spread_avg=D("0.1"),
        closed=True,
    )


def run(
    s: MomentumV1,
    closes: list[float],
    trend: tuple[float, float] = (2000.0, 2000.3),
    quote: tuple[str, str] = ("2000.55", "2000.65"),
    start_ns: int = T0,
) -> list[Signal | None]:
    s.on_bar(bar("1m", start_ns - 120 * S, trend[0]))
    s.on_bar(bar("1m", start_ns - 60 * S, trend[1]))
    out: list[Signal | None] = []
    for i, c in enumerate(closes):
        t = start_ns + i * 15 * S
        if i == len(closes) - 1:
            s.on_tick(Tick(ts_ns=t, recv_ts_ns=t, bid=D(quote[0]), ask=D(quote[1])))
        out.append(s.on_bar(bar("15s", t, c)))
    return out


def test_is_a_strategy() -> None:
    s = mk()
    assert isinstance(s, Strategy)
    assert s.strategy_id == "momentum_v1"


def test_limit_buy_hand_calculated() -> None:
    sigs = run(mk(), UP)
    assert sigs[:-1] == [None] * 7  # warming up / no momentum
    sig = sigs[-1]
    assert sig is not None
    assert sig.side is Side.BUY
    assert sig.order_type is OrderType.LIMIT
    assert sig.limit_price == D("2000.50")
    assert (sig.sl, sig.tp) == (D("1999.93"), D("2001.64"))
    assert sig.ttl_ms == 30_000
    assert sig.ts_ns == T0 + 8 * 15 * S  # end of the signal bar
    assert 0 < sig.confidence <= 1


def test_market_when_burst_is_strong() -> None:
    sig = run(mk(market_z=1.0), UP)[-1]
    assert sig is not None
    assert sig.order_type is OrderType.MARKET
    assert sig.limit_price is None
    # from the ask 2000.65: SL 2000.65 - 0.57, TP 2000.65 + 1.14
    assert (sig.sl, sig.tp) == (D("2000.08"), D("2001.79"))


def test_sell_mirror() -> None:
    down = [4000 - c for c in UP]  # 2000.0, 1999.8, ..., burst to 1999.4
    sig = run(mk(), down, trend=(2000.0, 1999.7), quote=("1999.35", "1999.45"))[-1]
    assert sig is not None
    assert sig.side is Side.SELL
    assert sig.order_type is OrderType.LIMIT
    # mid 1999.40 + 0.095 = 1999.495 -> 1999.50 (half-even), above the ask 1999.45
    assert sig.limit_price == D("1999.50")
    assert (sig.sl, sig.tp) == (D("2000.07"), D("1998.36"))


def test_trend_filter_blocks_counter_trend() -> None:
    assert run(mk(), UP, trend=(2000.3, 2000.0))[-1] is None


def test_spread_filter() -> None:
    # spread 0.20 > 0.5 x ATR 0.38 = 0.19
    assert run(mk(), UP, quote=("2000.50", "2000.70"))[-1] is None


def test_sl_floor_from_spread() -> None:
    # min_sl_spreads 8 x 0.10 = 0.80 > 1.5 x ATR: SL 0.80, TP 1.60 from 2000.50
    sig = run(mk(min_sl_spreads="8"), UP)[-1]
    assert sig is not None
    assert (sig.sl, sig.tp) == (D("1999.70"), D("2002.10"))


def test_cooldown() -> None:
    s = mk(cooldown_bars=3)
    run(s, UP)
    t = T0 + 8 * 15 * S
    # continuing burst on the next bars: blocked for 3 bars after the signal
    assert [s.on_bar(bar("15s", t + i * 15 * S, 2000.9 + 0.3 * i)) for i in range(3)] == [
        None,
        None,
        None,
    ]
    assert s.on_bar(bar("15s", t + 3 * 15 * S, 2002.0)) is not None


def test_gap_resets_history() -> None:
    s = mk()
    run(s, UP[:-1])
    # 10 minutes later (> max_gap_s): history is cleared, so the burst bar alone is not enough
    later = T0 + 7 * 15 * S + 600 * S
    s.on_tick(Tick(ts_ns=later, recv_ts_ns=later, bid=D("2000.55"), ask=D("2000.65")))
    assert s.on_bar(bar("15s", later, 2000.6)) is None


def test_deterministic_and_warmup_equivalent() -> None:
    a, b = mk(), mk()
    assert run(a, UP) == run(b, UP)
    # warmup through the same path leaves the same state as live bars
    w = mk()
    w.warmup([bar("1m", T0 - 120 * S, 2000.0), bar("1m", T0 - 60 * S, 2000.3)])
    w.warmup([bar("15s", T0 + i * 15 * S, c) for i, c in enumerate(UP[:-1])])
    t = T0 + 7 * 15 * S
    w.on_tick(Tick(ts_ns=t, recv_ts_ns=t, bid=D("2000.55"), ask=D("2000.65")))
    assert w.on_bar(bar("15s", t, UP[-1])) == run(mk(), UP)[-1]


def test_ignores_other_timeframes() -> None:
    s = mk()
    assert s.on_bar(bar("5s", T0, 2000.0)) is None


@pytest.mark.parametrize(
    "bad",
    [
        {"market_z": 0.5},  # < entry_z
        {"signal_tf": "7x"},
        {"vol_lookback": 2},
        {"sl_atr": "0"},
        {"unknown": 1},
    ],
)
def test_param_validation(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        MomentumV1Params.model_validate({**BASE, **bad})


def test_all_params_required() -> None:
    for key in BASE:
        with pytest.raises(ValidationError):
            MomentumV1Params.model_validate({k: v for k, v in BASE.items() if k != key})


def test_config_params_validate_and_match_proposal() -> None:
    from engine.config import load_config
    from tests.unit.backtest.test_momentum_backtest import PROPOSED_DEFAULTS

    cfg = load_config()
    raw = cfg.engine.strategies["momentum_v1"].params
    params = MomentumV1Params.model_validate(raw)
    assert params == MomentumV1Params.model_validate(PROPOSED_DEFAULTS)
    # live builds bars only for the configured timeframes: both roles must be among them
    assert {params.signal_tf, params.trend_tf} <= set(cfg.engine.timeframes)
    assert isinstance(MomentumV1.from_config(raw, digits=2), Strategy)


def test_required_timeframes() -> None:
    assert mk().required_timeframes == ("15s", "1m")
    assert mk(trend_tf="15s").required_timeframes == ("15s",)  # de-duplicated, ordered


def test_base_strategy_default_required_timeframes() -> None:
    from engine.strategies.base import BaseStrategy

    assert BaseStrategy.required_timeframes == ()
