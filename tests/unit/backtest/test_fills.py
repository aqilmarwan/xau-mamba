"""Pure fill rules."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from backtest.fills import (
    ExitReason,
    limit_is_marketable,
    limit_trades_through,
    protective_trigger,
    stop_fill_price,
    stop_triggered,
    worse,
)
from engine.contracts import Side

STEP = D("0.01")


def test_worse() -> None:
    assert worse(Side.BUY, D(1), D(3), D(2)) == D(3)
    assert worse(Side.SELL, D(1), D(3), D(2)) == D(1)
    with pytest.raises(ValueError, match="at least one"):
        worse(Side.BUY)


class TestLimit:
    def test_touch_never_fills(self) -> None:
        assert not limit_trades_through(Side.BUY, D("2000.00"), D("2000.00"), STEP)
        assert not limit_trades_through(Side.SELL, D("2000.00"), D("2000.00"), STEP)

    def test_trade_through_fills(self) -> None:
        assert limit_trades_through(Side.BUY, D("2000.00"), D("1999.99"), STEP)
        assert limit_trades_through(Side.SELL, D("2000.00"), D("2000.01"), STEP)

    def test_custom_through_distance(self) -> None:
        through = D("0.10")
        assert not limit_trades_through(Side.BUY, D("2000.00"), D("1999.91"), through)
        assert limit_trades_through(Side.BUY, D("2000.00"), D("1999.90"), through)

    def test_zero_through_is_refused(self) -> None:
        with pytest.raises(ValueError, match="touching"):
            limit_trades_through(Side.BUY, D(1), D(1), D(0))

    def test_marketable(self) -> None:
        assert limit_is_marketable(Side.BUY, D("2000.00"), D("2000.00"))
        assert not limit_is_marketable(Side.BUY, D("2000.00"), D("2000.01"))
        assert limit_is_marketable(Side.SELL, D("2000.00"), D("2000.00"))
        assert not limit_is_marketable(Side.SELL, D("2000.00"), D("1999.99"))


class TestStop:
    def test_triggers_on_touch(self) -> None:
        assert stop_triggered(Side.SELL, D("1998.00"), D("1998.00"))
        assert not stop_triggered(Side.SELL, D("1998.00"), D("1998.01"))
        assert stop_triggered(Side.BUY, D("2002.00"), D("2002.00"))
        assert not stop_triggered(Side.BUY, D("2002.00"), D("2001.99"))

    def test_fill_is_worst_of_level_trigger_and_next(self) -> None:
        # Long SL (SELL) at 1998.00, triggered at 1998.00, next tick 1997.50 -> 1997.50
        assert stop_fill_price(Side.SELL, D("1998.00"), D("1998.00"), D("1997.50")) == D("1997.50")
        # gap through the level: trigger tick 1997.00, recovery to 1998.50 -> 1997.00
        assert stop_fill_price(Side.SELL, D("1998.00"), D("1997.00"), D("1998.50")) == D("1997.00")
        # next tick better than the level -> still the level
        assert stop_fill_price(Side.SELL, D("1998.00"), D("1998.00"), D("1999.00")) == D("1998.00")
        # BUY stop: higher is worse
        assert stop_fill_price(Side.BUY, D("2002.00"), D("2002.10"), D("2002.30")) == D("2002.30")
        # no next tick (end of data)
        assert stop_fill_price(Side.BUY, D("2002.00"), D("2002.10"), None) == D("2002.10")


class TestProtective:
    def test_long(self) -> None:
        sl, tp = D("1998.00"), D("2004.00")
        assert protective_trigger(Side.BUY, sl, tp, D("2000.00"), STEP) is None
        assert protective_trigger(Side.BUY, sl, tp, D("1998.00"), STEP) is ExitReason.SL
        assert protective_trigger(Side.BUY, sl, tp, D("2004.00"), STEP) is None  # TP touch
        assert protective_trigger(Side.BUY, sl, tp, D("2004.01"), STEP) is ExitReason.TP

    def test_short(self) -> None:
        sl, tp = D("2002.00"), D("1996.00")
        assert protective_trigger(Side.SELL, sl, tp, D("2002.00"), STEP) is ExitReason.SL
        assert protective_trigger(Side.SELL, sl, tp, D("1996.00"), STEP) is None
        assert protective_trigger(Side.SELL, sl, tp, D("1995.99"), STEP) is ExitReason.TP
