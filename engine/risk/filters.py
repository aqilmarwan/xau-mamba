"""Market-condition filters (BRIEF §5.4). Pure functions of their inputs.

Schedule model: ``SymbolSpec.schedule`` is a list of weekly *open* intervals in seconds from
Sunday 00:00 UTC, already converted to UTC by the transport (which re-derives it when the
broker's timezone changes DST). An interval is ``[start_s, end_s)``; ``start_s > end_s``
wraps over the week boundary. Every gap between open intervals (cyclically) is a closed
period: the daily break(s) and the weekend. Because every computation works on whatever
schedule it is given, a DST shift is just a different schedule.

* Daily break: entries are blocked from ``buffer`` before every closed period until
  ``buffer`` after it (the weekend included), and of course while the market is closed.
  An empty schedule means "never open": always blocked (fail closed).
* Weekend: the longest closed period of the week is the weekend; positions are flattened
  (and entries blocked) from ``friday_flatten_minutes_before_close`` before it starts.
* Trading day: a new trading day starts when the market reopens after a closed period of at
  least ``MIN_DAY_BREAK_S`` (used to release the daily-loss lock). With no such period
  (24/7 schedule), the next 00:00 UTC is used.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from itertools import pairwise

from engine.config import NewsEvent
from engine.contracts import AccountState, MarketState, SessionInterval
from engine.risk._common import NS_PER_DAY, NS_PER_MIN, NS_PER_S, CheckResult, fmt_ts, fmt_week_s

__all__ = [
    "EPOCH_SUNDAY_NS",
    "MIN_DAY_BREAK_S",
    "WEEK_NS",
    "WEEK_S",
    "Gap",
    "check_account_fresh",
    "check_connected",
    "check_daily_break",
    "check_news",
    "check_spread",
    "check_stale",
    "check_weekend",
    "closed_gaps",
    "current_spread",
    "fmt_ts",
    "in_break_flatten_window",
    "in_news_window",
    "in_weekend_flatten_window",
    "news_event_ns",
    "next_trading_day_start_ns",
    "open_intervals",
    "trading_day_start_ns",
    "week_start_ns",
    "weekend_gap",
]

WEEK_S = 7 * 86_400
WEEK_NS = WEEK_S * NS_PER_S
EPOCH_SUNDAY_NS = 3 * NS_PER_DAY  # 1970-01-04 00:00 UTC was a Sunday
MIN_DAY_BREAK_S = 15 * 60

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class Gap:
    """A weekly closed period ``[start_s, end_s)``; ``end_s`` may exceed ``WEEK_S``."""

    start_s: int
    end_s: int

    @property
    def length_s(self) -> int:
        return self.end_s - self.start_s

    def describe(self) -> str:
        return f"{fmt_week_s(self.start_s)}-{fmt_week_s(self.end_s)} UTC"


# --------------------------------------------------------------------------- schedule


def week_start_ns(now_ns: int) -> int:
    """Sunday 00:00 UTC at or before ``now_ns``."""
    return now_ns - (now_ns - EPOCH_SUNDAY_NS) % WEEK_NS


def open_intervals(schedule: Sequence[SessionInterval]) -> list[tuple[int, int]]:
    """Sorted, merged open intervals within ``[0, WEEK_S]``; wrapping intervals are split."""
    raw: list[tuple[int, int]] = []
    for iv in schedule:
        s, e = iv.start_s, iv.end_s
        if s < e:
            raw.append((s, e))
        elif s > e:
            if s < WEEK_S:
                raw.append((s, WEEK_S))
            if e > 0:
                raw.append((0, e))
    raw.sort()
    merged: list[tuple[int, int]] = []
    for s, e in raw:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def closed_gaps(schedule: Sequence[SessionInterval]) -> list[Gap]:
    """Closed periods of the week, cyclic. An empty schedule is one week-long gap."""
    opens = open_intervals(schedule)
    if not opens:
        return [Gap(0, WEEK_S)]
    gaps = [Gap(e1, s2) for (_, e1), (s2, _) in pairwise(opens)]
    last_end, first_start = opens[-1][1], opens[0][0] + WEEK_S
    if first_start > last_end:
        gaps.append(Gap(last_end, first_start))
    return gaps


def weekend_gap(schedule: Sequence[SessionInterval]) -> Gap | None:
    """The longest closed period (earliest on ties); None for a 24/7 schedule."""
    gaps = closed_gaps(schedule)
    if not gaps:
        return None
    return max(gaps, key=lambda g: (g.length_s, -g.start_s))


def _occurrences(
    gaps: Iterable[Gap], now_ns: int, weeks: Iterable[int]
) -> list[tuple[int, int, Gap]]:
    ws = week_start_ns(now_ns)
    out: list[tuple[int, int, Gap]] = []
    for k in weeks:
        base = ws + k * WEEK_NS
        for g in gaps:
            out.append((base + g.start_s * NS_PER_S, base + g.end_s * NS_PER_S, g))
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def next_trading_day_start_ns(schedule: Sequence[SessionInterval], t_ns: int) -> int:
    """First market reopen strictly after ``t_ns`` that follows a closed period of at least
    ``MIN_DAY_BREAK_S``; the next 00:00 UTC when the schedule has no such period."""
    gaps = [g for g in closed_gaps(schedule) if g.length_s >= MIN_DAY_BREAK_S]
    if gaps and not (len(gaps) == 1 and gaps[0].length_s >= WEEK_S):
        ends = [end for _, end, _ in _occurrences(gaps, t_ns, (-1, 0, 1, 2)) if end > t_ns]
        if ends:
            return min(ends)
    return (t_ns // NS_PER_DAY + 1) * NS_PER_DAY


def trading_day_start_ns(schedule: Sequence[SessionInterval], t_ns: int) -> int:
    """Start of the trading day containing ``t_ns``: the latest market reopen at or before
    ``t_ns`` that follows a closed period of at least ``MIN_DAY_BREAK_S``; 00:00 UTC of
    ``t_ns`` when the schedule has no such period. Use it for ``day_start_equity`` and
    ``closed_trades_today`` so they share the boundary that releases the daily-loss lock."""
    gaps = [g for g in closed_gaps(schedule) if g.length_s >= MIN_DAY_BREAK_S]
    if gaps and not (len(gaps) == 1 and gaps[0].length_s >= WEEK_S):
        ends = [end for _, end, _ in _occurrences(gaps, t_ns, (-2, -1, 0, 1)) if end <= t_ns]
        if ends:
            return max(ends)
    return (t_ns // NS_PER_DAY) * NS_PER_DAY


# --------------------------------------------------------------------------- checks


def check_daily_break(
    schedule: Sequence[SessionInterval], now_ns: int, buffer_minutes: int
) -> CheckResult:
    name = "daily_break"
    if not open_intervals(schedule):
        return CheckResult(name, False, "block: empty trading schedule (market never open)")
    buf = buffer_minutes * NS_PER_MIN
    for start, end, g in _occurrences(closed_gaps(schedule), now_ns, (-1, 0, 1)):
        if start <= now_ns < end:
            return CheckResult(name, False, f"block: market closed ({g.describe()})")
        if start - buf <= now_ns < start:
            mins = -(-(start - now_ns) // NS_PER_MIN)
            return CheckResult(
                name,
                False,
                f"block: {mins} min before break {g.describe()} (buffer {buffer_minutes} min)",
            )
        if end <= now_ns < end + buf:
            mins = (now_ns - end) // NS_PER_MIN
            return CheckResult(
                name,
                False,
                f"block: {mins} min after break {g.describe()} (buffer {buffer_minutes} min)",
            )
    return CheckResult(name, True, "market open, outside break buffers")


def in_break_flatten_window(
    schedule: Sequence[SessionInterval], now_ns: int, buffer_minutes: int
) -> Gap | None:
    """The closed period starting within ``buffer`` after ``now`` (flatten-before-break)."""
    buf = buffer_minutes * NS_PER_MIN
    gaps = [
        g for g in closed_gaps(schedule) if g.length_s < WEEK_S
    ]  # "never open": nothing to flatten for
    if buf <= 0 or not gaps:
        return None
    for start, _end, g in _occurrences(gaps, now_ns, (-1, 0, 1)):
        if start - buf <= now_ns < start:
            return g
    return None


def in_weekend_flatten_window(
    schedule: Sequence[SessionInterval], now_ns: int, minutes_before: int
) -> Gap | None:
    """The weekend gap if ``now`` is within ``minutes_before`` of its start. 0 disables."""
    wk = weekend_gap(schedule)
    if wk is None or minutes_before <= 0 or wk.length_s >= WEEK_S:
        return None
    win = minutes_before * NS_PER_MIN
    for start, _end, _g in _occurrences([wk], now_ns, (-1, 0, 1)):
        if start - win <= now_ns < start:
            return wk
    return None


def check_weekend(
    schedule: Sequence[SessionInterval], now_ns: int, minutes_before: int
) -> CheckResult:
    wk = in_weekend_flatten_window(schedule, now_ns, minutes_before)
    if wk is not None:
        return CheckResult(
            "weekend_close",
            False,
            f"block: within {minutes_before} min of weekly close {fmt_week_s(wk.start_s)} UTC",
        )
    return CheckResult("weekend_close", True, "not in the pre-weekend flatten window")


def news_event_ns(event: NewsEvent) -> int:
    """Exact integer nanoseconds for an aware datetime (no float rounding)."""
    d = event.time_utc - _EPOCH
    return (d.days * 86_400 + d.seconds) * NS_PER_S + d.microseconds * 1_000


def in_news_window(
    events: Sequence[tuple[int, str]], now_ns: int, buffer_minutes: int
) -> list[str]:
    """Names of every event whose ``[t - buffer, t + buffer]`` window contains ``now``."""
    buf = buffer_minutes * NS_PER_MIN
    return [name for t, name in events if t - buf <= now_ns <= t + buf]


def check_news(events: Sequence[tuple[int, str]], now_ns: int, buffer_minutes: int) -> CheckResult:
    hits = in_news_window(events, now_ns, buffer_minutes)
    if hits:
        return CheckResult(
            "news_blackout",
            False,
            f"block: news blackout ({', '.join(hits)}) +/- {buffer_minutes} min",
        )
    return CheckResult("news_blackout", True, "no news blackout")


def current_spread(market: MarketState) -> Decimal:
    """The larger of the reported spread and the last tick's spread (conservative)."""
    if market.last_tick is None:
        return market.spread
    return max(market.spread, market.last_tick.spread)


def check_spread(market: MarketState, max_spread: Decimal) -> CheckResult:
    s = current_spread(market)
    if s > max_spread:
        return CheckResult("spread", False, f"block: spread {s} > max {max_spread}")
    return CheckResult("spread", True, f"spread {s} <= max {max_spread}")


def _stale_ns(stale_after_seconds: Decimal) -> int:
    return int(stale_after_seconds * NS_PER_S)


def check_stale(market: MarketState, now_ns: int, stale_after_seconds: Decimal) -> CheckResult:
    if market.stale:
        return CheckResult("stale_data", False, "block: market data flagged stale")
    if market.last_tick is None:
        return CheckResult("stale_data", False, "block: no tick received yet")
    age = now_ns - market.last_tick.recv_ts_ns
    if age > _stale_ns(stale_after_seconds):
        return CheckResult(
            "stale_data",
            False,
            f"block: last tick {age / NS_PER_S:.1f} s old > {stale_after_seconds} s",
        )
    return CheckResult("stale_data", True, f"last tick {max(age, 0) / NS_PER_S:.1f} s old")


def check_account_fresh(
    account: AccountState, now_ns: int, stale_after_seconds: Decimal
) -> CheckResult:
    age = now_ns - account.ts_ns
    if age > _stale_ns(stale_after_seconds):
        return CheckResult(
            "account_fresh",
            False,
            f"block: account state {age / NS_PER_S:.1f} s old > {stale_after_seconds} s",
        )
    return CheckResult("account_fresh", True, f"account state {max(age, 0) / NS_PER_S:.1f} s old")


def check_connected(market: MarketState) -> CheckResult:
    if not market.connected:
        return CheckResult("connected", False, "block: disconnected or reconciliation not complete")
    return CheckResult("connected", True, "connected and reconciled")
