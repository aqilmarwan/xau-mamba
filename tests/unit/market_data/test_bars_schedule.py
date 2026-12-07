from __future__ import annotations

import datetime as dt
import random
from decimal import Decimal

import pytest

from engine.contracts import SessionInterval, Tick
from engine.market_data.bars import BarBuilder, timeframe_ns
from engine.market_data.schedule import (
    WEEK_S,
    is_open,
    next_close_ns,
    open_throughout,
    week_seconds,
)

S = 1_000_000_000
SUN = int(dt.datetime(2026, 12, 6, 0, 0, tzinfo=dt.UTC).timestamp()) * S  # a Sunday 00:00 UTC


def tick(ts_s: float, bid: str, ask: str) -> Tick:
    ns = int(ts_s * S)
    return Tick(ts_ns=ns, recv_ts_ns=ns, bid=Decimal(bid), ask=Decimal(ask))


def test_timeframes() -> None:
    assert timeframe_ns("5s") == 5 * S
    assert timeframe_ns("1m") == 60 * S
    assert timeframe_ns("1h") == 3600 * S
    with pytest.raises(ValueError, match="unsupported"):
        timeframe_ns("1d")
    with pytest.raises(ValueError, match="at least one"):
        BarBuilder(())


def test_bar_closes_on_next_bucket_tick_with_mid_ohlc() -> None:
    b = BarBuilder(("5s",))
    assert b.update(tick(100.0, "10.0", "10.2")) == []  # mid 10.1
    assert b.update(tick(101.0, "10.4", "10.6")) == []  # mid 10.5
    assert b.update(tick(102.0, "9.8", "10.0")) == []  # mid 9.9
    forming = b.forming("5s")
    assert forming is not None
    assert not forming.closed
    out = b.update(tick(105.0, "11.0", "11.2"))
    assert len(out) == 1
    bar = out[0]
    assert (bar.o, bar.h, bar.l, bar.c) == (
        Decimal("10.1"),
        Decimal("10.5"),
        Decimal("9.9"),
        Decimal("9.9"),
    )
    assert bar.n_ticks == 3
    assert bar.spread_avg == Decimal("0.2")
    assert bar.open_ts_ns == 100 * S
    assert bar.closed


def test_multiple_timeframes_shortest_first_and_empty_buckets_skipped() -> None:
    b = BarBuilder(["1m", "5s"])
    b.update(tick(0, "1", "1"))
    out = b.update(tick(60, "2", "2"))  # closes 5s [0,5) and 1m [0,60)
    assert [x.tf for x in out] == ["5s", "1m"]
    assert b.timeframes == ["5s", "1m"]


def test_out_of_order_strict_vs_live() -> None:
    strict = BarBuilder(("5s",))
    strict.update(tick(10, "1", "1"))
    with pytest.raises(ValueError, match="non-decreasing"):
        strict.update(tick(9, "1", "1"))
    live = BarBuilder(("5s",), strict=False)
    live.update(tick(10, "1", "1"))
    assert live.update(tick(9, "5", "5")) == []
    assert live.out_of_order == 1
    forming = live.forming("5s")
    assert forming is not None
    assert forming.h == Decimal(1)


def reference_bars(
    ticks: list[Tick], tf: str
) -> list[tuple[int, Decimal, Decimal, Decimal, Decimal, int, Decimal]]:
    """Independent, naive reference: group by epoch-aligned bucket, mid OHLC, mean spread;
    every bucket except the last (still forming) is a closed bar."""
    length = timeframe_ns(tf)
    groups: dict[int, list[Tick]] = {}
    for t in ticks:
        groups.setdefault(t.ts_ns - t.ts_ns % length, []).append(t)
    out = []
    for start in sorted(groups)[:-1]:
        g = groups[start]
        mids = [t.mid for t in g]
        spread = sum((t.spread for t in g), Decimal(0)) / len(g)
        out.append((start, mids[0], max(mids), min(mids), mids[-1], len(g), spread))
    return out


@pytest.mark.parametrize("tf", ["5s", "15s", "1m"])
def test_matches_independent_reference(tf: str) -> None:
    """The shared live/backtest builder (BRIEF §7) against a naive reference on 3000 ticks."""
    rng = random.Random(3)
    t, px = 0.0, Decimal("2650.00")
    ticks = []
    for _ in range(3000):
        t += rng.choice([0.05, 0.3, 1.1, 4.0, 13.0, 75.0])
        px += Decimal(rng.randint(-30, 30)) / 100
        ticks.append(tick(t, str(px), str(px + Decimal(rng.randint(10, 40)) / 100)))
    builder = BarBuilder((tf,))
    bars = [b for tk in ticks for b in builder.update(tk)]
    got = [(b.open_ts_ns, b.o, b.h, b.l, b.c, b.n_ticks, b.spread_avg) for b in bars]
    assert got == reference_bars(ticks, tf)
    assert all(b.closed and b.tf == tf for b in bars)
    assert len(bars) > 50


# ---------------------------------------------------------------------- schedule

WEEKDAYS = [
    SessionInterval(start_s=d * 86_400 + 23 * 3600, end_s=(d + 1) * 86_400 + 22 * 3600)
    for d in range(5)
]


def test_week_seconds_from_sunday() -> None:
    assert week_seconds(SUN) == 0
    assert week_seconds(SUN + 3 * 86_400 * S + 5 * S) == 3 * 86_400 + 5
    assert week_seconds(SUN - S) == WEEK_S - 1


def test_is_open_and_next_close() -> None:
    wed_noon = SUN + (3 * 86_400 + 12 * 3600) * S
    assert is_open(WEEKDAYS, wed_noon)
    assert next_close_ns(WEEKDAYS, wed_noon) == SUN + (3 * 86_400 + 22 * 3600) * S
    sat = SUN + 6 * 86_400 * S
    assert not is_open(WEEKDAYS, sat)
    assert next_close_ns(WEEKDAYS, sat) is None


def test_open_throughout() -> None:
    wed_noon = SUN + (3 * 86_400 + 12 * 3600) * S
    assert open_throughout(WEEKDAYS, wed_noon, wed_noon + 60 * S)
    # spans the 22:00-23:00 daily break
    assert not open_throughout(WEEKDAYS, wed_noon, wed_noon + 11 * 3600 * S)


def test_session_continues_across_week_boundary() -> None:
    sched = [
        SessionInterval(start_s=WEEK_S - 3600, end_s=WEEK_S),
        SessionInterval(start_s=0, end_s=3600),
    ]
    sat_late = SUN + (WEEK_S - 1800) * S - WEEK_S * S  # Saturday 23:30 of the previous week
    assert next_close_ns(sched, sat_late) == SUN + 3600 * S
    assert open_throughout(sched, sat_late, SUN + 1800 * S)
