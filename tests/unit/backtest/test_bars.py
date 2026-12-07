"""Bar semantics the backtest relies on, tested on the live builder (engine.market_data.bars)."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from engine.market_data.bars import BarBuilder, timeframe_ns
from tests.unit.backtest.conftest import T0, tick


def test_timeframe_parsing() -> None:
    assert timeframe_ns("5s") == 5_000_000_000
    assert timeframe_ns("1m") == 60_000_000_000
    assert timeframe_ns("1h") == 3_600_000_000_000
    for bad in ("0s", "5", "1d", "m1", ""):
        with pytest.raises(ValueError, match="timeframe"):
            timeframe_ns(bad)


def test_bar_closes_on_first_tick_at_or_after_boundary() -> None:
    assert T0 % timeframe_ns("5s") == 0
    b = BarBuilder(("5s",))
    assert b.update(tick(0, "2000.00", "2000.20")) == []  # mid 2000.10
    assert b.update(tick(1000, "2001.00", "2001.40")) == []  # mid 2001.20, spread 0.40
    assert b.update(tick(4999, "1999.00", "1999.20")) == []  # mid 1999.10
    (bar,) = b.update(tick(5000, "2005.00", "2005.20"))  # first tick of the next bucket
    assert bar.tf == "5s"
    assert bar.open_ts_ns == T0
    assert bar.closed
    assert (bar.o, bar.h, bar.l, bar.c) == (D("2000.10"), D("2001.20"), D("1999.10"), D("1999.10"))
    assert bar.n_ticks == 3
    assert bar.spread_avg == (D("0.20") + D("0.40") + D("0.20")) / 3


def test_empty_buckets_are_skipped_and_last_bar_never_emitted() -> None:
    b = BarBuilder(("5s",))
    b.update(tick(0, "2000.00", "2000.20"))
    (bar,) = b.update(tick(17_000, "2000.00", "2000.20"))  # buckets 5s and 10s were empty
    assert bar.open_ts_ns == T0
    assert b.update(tick(18_000, "2000.00", "2000.20")) == []  # bucket 15s still open


def test_multiple_timeframes_shortest_first() -> None:
    b = BarBuilder(("1m", "5s"))
    b.update(tick(0, "2000.00", "2000.20"))
    bars = b.update(tick(60_000, "2000.00", "2000.20"))
    assert [x.tf for x in bars] == ["5s", "1m"]


def test_out_of_order_rejected() -> None:
    b = BarBuilder(("5s",))
    b.update(tick(10, "1", "1"))
    with pytest.raises(ValueError, match="order"):
        b.update(tick(5, "1", "1"))
