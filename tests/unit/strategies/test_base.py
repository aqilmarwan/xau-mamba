from __future__ import annotations

from decimal import Decimal as D

import pytest

from engine.contracts import Bar, OrderType, Side, Signal, Strategy
from engine.strategies.base import (
    BaseStrategy,
    LookAheadError,
    build_signal,
    price_step,
    round_price,
)


def bar(c: str, closed: bool = True) -> Bar:
    p = D(c)
    return Bar(
        tf="1m", open_ts_ns=0, o=p, h=p, l=p, c=p, n_ticks=1, spread_avg=D("0.1"), closed=closed
    )


class Counter(BaseStrategy):
    def __init__(self) -> None:
        super().__init__("counter")
        self.n = 0

    def _on_closed_bar(self, bar: Bar) -> Signal | None:
        self.n += 1
        return None


def test_price_helpers() -> None:
    assert price_step(2) == D("0.01")
    assert price_step(0) == D(1)
    assert round_price(D("2000.125"), 2) == D("2000.12")  # half-even
    with pytest.raises(ValueError, match="digits"):
        price_step(-1)


@pytest.mark.parametrize(
    ("side", "sl", "tp"),
    [
        # SL rounded away from entry (never tighter), TP towards entry (never more generous)
        # BUY: 2000.00 - 2.005 = 1997.995 -> 1997.99; 2000.00 + 2.999 = 2002.999 -> 2002.99
        (Side.BUY, "1997.99", "2002.99"),
        # SELL: 2002.005 -> 2002.01; 1997.001 -> 1997.01
        (Side.SELL, "2002.01", "1997.01"),
    ],
)
def test_build_signal_rounding(side: Side, sl: str, tp: str) -> None:
    s = build_signal(
        strategy_id="x",
        ts_ns=1,
        side=side,
        order_type=OrderType.LIMIT,
        reference_price=D("2000.004"),
        sl_distance=D("2.005"),
        tp_distance=D("2.999"),
        digits=2,
        ttl_ms=1000,
        confidence=0.5,
        reason="t",
    )
    assert s.limit_price == D("2000.00")
    assert (s.sl, s.tp) == (D(sl), D(tp))


def test_build_signal_market_has_no_limit() -> None:
    s = build_signal(
        strategy_id="x",
        ts_ns=1,
        side=Side.BUY,
        order_type=OrderType.MARKET,
        reference_price=D("2000.20"),
        sl_distance=D(2),
        tp_distance=D(3),
        digits=2,
        ttl_ms=1000,
        confidence=0.5,
        reason="t",
    )
    assert s.limit_price is None
    assert (s.sl, s.tp) == (D("1998.20"), D("2003.20"))


def test_build_signal_rejects_non_positive_distances() -> None:
    with pytest.raises(ValueError, match="positive"):
        build_signal(
            strategy_id="x",
            ts_ns=1,
            side=Side.BUY,
            order_type=OrderType.MARKET,
            reference_price=D(2000),
            sl_distance=D(0),
            tp_distance=D(3),
            digits=2,
            ttl_ms=1000,
            confidence=0.5,
            reason="t",
        )


def test_base_strategy_protocol_warmup_and_lookahead_guard() -> None:
    s = Counter()
    assert isinstance(s, Strategy)
    s.warmup([bar("1"), bar("2"), bar("3", closed=False)])
    assert s.n == 2  # unclosed bars are skipped during warmup
    assert s.on_tick(None) is None  # type: ignore[arg-type]
    assert s.on_bar(bar("4")) is None
    assert s.n == 3
    with pytest.raises(LookAheadError):
        s.on_bar(bar("5", closed=False))
    with pytest.raises(ValueError, match="strategy_id"):
        BaseStrategy.__init__(s, "")
