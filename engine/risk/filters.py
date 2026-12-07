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

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from itertools import pairwise

from engine.config import NewsEvent
from engine.contracts import AccountState, ClosedWindow, MarketState, SessionInterval
from engine.risk._common import NS_PER_DAY, NS_PER_MIN, NS_PER_S, CheckResult, fmt_ts, fmt_week_s

__all__ = [
    "EPOCH_SUNDAY_NS",
    "MIN_DAY_BREAK_S",
    "WEEK_NS",
    "WEEK_S",
    "CompiledSchedule",
    "Gap",
    "check_account_fresh",
    "check_connected",
    "check_daily_break",
    "check_news",
    "check_spread",
    "check_stale",
    "check_weekend",
    "closed_gaps",
    "compile_schedule",
    "current_spread",
    "describe_window",
    "fmt_ts",
    "holiday_window_at",
    "in_break_flatten_window",
    "in_holiday_flatten_window",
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


@dataclass(frozen=True, slots=True)
class CompiledSchedule:
    """Everything derived from a weekly schedule, computed once per distinct schedule.

    ``gaps`` are sorted by start (the wrap-around gap, if any, is last), so iterating weeks
    in ascending order and gaps in order yields closed periods in time order.
    """

    opens: tuple[tuple[int, int], ...]
    gaps: tuple[Gap, ...]
    day_breaks: tuple[Gap, ...]  # gaps >= MIN_DAY_BREAK_S; empty for 24/7 or never-open
    weekend: Gap | None  # the longest gap; None for 24/7
    never_open: bool


def _merge_open(key: tuple[tuple[int, int], ...]) -> tuple[tuple[int, int], ...]:
    raw: list[tuple[int, int]] = []
    for s, e in key:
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
    return tuple(merged)


@lru_cache(maxsize=64)
def _compile(key: tuple[tuple[int, int], ...]) -> CompiledSchedule:
    opens = _merge_open(key)
    if not opens:
        full = Gap(0, WEEK_S)
        return CompiledSchedule(opens, (full,), (), full, never_open=True)
    gaps = [Gap(e1, s2) for (_, e1), (s2, _) in pairwise(opens)]
    last_end, first_start = opens[-1][1], opens[0][0] + WEEK_S
    if first_start > last_end:
        gaps.append(Gap(last_end, first_start))
    weekend = max(gaps, key=lambda g: (g.length_s, -g.start_s)) if gaps else None
    day_breaks = tuple(g for g in gaps if g.length_s >= MIN_DAY_BREAK_S)
    return CompiledSchedule(opens, tuple(gaps), day_breaks, weekend, never_open=False)


def compile_schedule(schedule: Sequence[SessionInterval]) -> CompiledSchedule:
    """Memoised by the schedule's intervals (pure: same intervals, same result)."""
    return _compile(tuple((iv.start_s, iv.end_s) for iv in schedule))


def open_intervals(schedule: Sequence[SessionInterval]) -> list[tuple[int, int]]:
    """Sorted, merged open intervals within ``[0, WEEK_S]``; wrapping intervals are split."""
    return list(compile_schedule(schedule).opens)


def closed_gaps(schedule: Sequence[SessionInterval]) -> list[Gap]:
    """Closed periods of the week, cyclic. An empty schedule is one week-long gap."""
    return list(compile_schedule(schedule).gaps)


def weekend_gap(schedule: Sequence[SessionInterval]) -> Gap | None:
    """The longest closed period (earliest on ties); None for a 24/7 schedule."""
    return compile_schedule(schedule).weekend


def _windows(
    gaps: Sequence[Gap], now_ns: int, weeks: Iterable[int]
) -> Iterator[tuple[int, int, Gap]]:
    """Absolute ``(start_ns, end_ns, gap)`` for each gap in each week offset, in time order
    (``weeks`` ascending, ``gaps`` sorted by start)."""
    ws = week_start_ns(now_ns)
    for k in weeks:
        base = ws + k * WEEK_NS
        for g in gaps:
            yield base + g.start_s * NS_PER_S, base + g.end_s * NS_PER_S, g


def next_trading_day_start_ns(schedule: Sequence[SessionInterval], t_ns: int) -> int:
    """First market reopen strictly after ``t_ns`` that follows a closed period of at least
    ``MIN_DAY_BREAK_S``; the next 00:00 UTC when the schedule has no such period."""
    breaks = compile_schedule(schedule).day_breaks
    if breaks:
        for _start, end, _g in _windows(breaks, t_ns, (-1, 0, 1, 2)):
            if end > t_ns:
                return end  # windows are in time order, ends ascending
    return (t_ns // NS_PER_DAY + 1) * NS_PER_DAY


def trading_day_start_ns(schedule: Sequence[SessionInterval], t_ns: int) -> int:
    """Start of the trading day containing ``t_ns``: the latest market reopen at or before
    ``t_ns`` that follows a closed period of at least ``MIN_DAY_BREAK_S``; 00:00 UTC of
    ``t_ns`` when the schedule has no such period. Use it for ``day_start_equity`` and
    ``closed_trades_today`` so they share the boundary that releases the daily-loss lock."""
    breaks = compile_schedule(schedule).day_breaks
    if breaks:
        latest: int | None = None
        for _start, end, _g in _windows(breaks, t_ns, (-2, -1, 0, 1)):
            if end > t_ns:
                break
            latest = end
        if latest is not None:
            return latest
    return (t_ns // NS_PER_DAY) * NS_PER_DAY


# --------------------------------------------------------------------------- checks


def check_daily_break(
    schedule: Sequence[SessionInterval],
    now_ns: int,
    buffer_minutes: int,
    holidays: Sequence[ClosedWindow] = (),
) -> CheckResult:
    """Blocked while the market is closed (weekly gaps and ADR-016 holiday windows) and
    within ``buffer_minutes`` before and after every closure."""
    name = "daily_break"
    cs = compile_schedule(schedule)
    if cs.never_open:
        return CheckResult(name, False, "block: empty trading schedule (market never open)")
    buf = buffer_minutes * NS_PER_MIN
    h = holiday_window_at(holidays, now_ns, before_ns=buf, after_ns=buf)
    if h is not None:
        if h.start_ns <= now_ns < h.end_ns:
            return CheckResult(name, False, f"block: market closed ({describe_window(h)})")
        when = "before" if now_ns < h.start_ns else "after"
        return CheckResult(
            name,
            False,
            f"block: {when} {describe_window(h)} (buffer {buffer_minutes} min)",
        )
    for start, end, g in _windows(cs.gaps, now_ns, (-1, 0, 1)):
        if start - buf > now_ns:
            break  # every later window starts later still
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
    cs = compile_schedule(schedule)
    if buf <= 0 or cs.never_open or not cs.gaps:  # never open: nothing to flatten for
        return None
    for start, _end, g in _windows(cs.gaps, now_ns, (-1, 0, 1)):
        if start - buf > now_ns:
            break
        if now_ns < start:
            return g
    return None


def in_weekend_flatten_window(
    schedule: Sequence[SessionInterval], now_ns: int, minutes_before: int
) -> Gap | None:
    """The weekend gap if ``now`` is within ``minutes_before`` of its start. 0 disables."""
    cs = compile_schedule(schedule)
    wk = cs.weekend
    if wk is None or minutes_before <= 0 or cs.never_open:
        return None
    win = minutes_before * NS_PER_MIN
    for start, _end, _g in _windows((wk,), now_ns, (-1, 0, 1)):
        if start - win <= now_ns < start:
            return wk
    return None


def describe_window(w: ClosedWindow) -> str:
    return f"{w.name} {fmt_ts(w.start_ns)} - {fmt_ts(w.end_ns)}"


def holiday_window_at(
    holidays: Sequence[ClosedWindow], now_ns: int, *, before_ns: int = 0, after_ns: int = 0
) -> ClosedWindow | None:
    """The earliest-starting holiday window with ``start - before <= now < end + after``."""
    hits = [h for h in holidays if h.start_ns - before_ns <= now_ns < h.end_ns + after_ns]
    return min(hits, key=lambda h: (h.start_ns, h.end_ns)) if hits else None


def in_holiday_flatten_window(
    holidays: Sequence[ClosedWindow], now_ns: int, minutes_before: int
) -> ClosedWindow | None:
    """A holiday window starting within ``minutes_before`` after ``now`` (ADR-016: like the
    weekly close; ``0`` disables the flatten, ADR-013)."""
    if minutes_before <= 0:
        return None
    win = minutes_before * NS_PER_MIN
    hits = [h for h in holidays if h.start_ns - win <= now_ns < h.start_ns]
    return min(hits, key=lambda h: (h.start_ns, h.end_ns)) if hits else None


def check_weekend(
    schedule: Sequence[SessionInterval],
    now_ns: int,
    minutes_before: int,
    holidays: Sequence[ClosedWindow] = (),
) -> CheckResult:
    """Pre-close flatten window of the weekly close and of every holiday window (ADR-016)."""
    h = in_holiday_flatten_window(holidays, now_ns, minutes_before)
    if h is not None:
        return CheckResult(
            "weekend_close",
            False,
            f"block: within {minutes_before} min of holiday close {describe_window(h)}",
        )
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
    account: AccountState,
    now_ns: int,
    stale_after_seconds: Decimal,
    schedule: Sequence[SessionInterval] | None = None,
) -> CheckResult:
    """Account state no older than ``stale_after_seconds`` and, when a schedule is given,
    taken inside the current trading day. A snapshot from before the boundary still carries
    the previous day's ``day_start_equity`` (review R-2)."""
    if schedule is not None:
        day0 = trading_day_start_ns(schedule, now_ns)
        if account.ts_ns < day0:
            return CheckResult(
                "account_fresh",
                False,
                f"block: account state predates the trading day that started {fmt_ts(day0)}",
            )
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
