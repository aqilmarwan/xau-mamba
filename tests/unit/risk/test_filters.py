"""BRIEF §5.4 market-condition filters."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from engine.config import NewsCalendar
from engine.contracts import ClosedWindow, RiskActionKind, RiskEventKind, SessionInterval
from engine.risk import filters
from engine.risk.filters import (
    WEEK_S,
    check_daily_break,
    check_news,
    check_spread,
    check_stale,
    check_weekend,
    closed_gaps,
    next_trading_day_start_ns,
    open_intervals,
    week_start_ns,
    weekend_gap,
)
from tests.unit.risk.factories import (
    DAY,
    EM_MIN,
    MIN,
    NOW,
    S,
    account,
    cfg,
    engine,
    fresh,
    market,
    news,
    position,
    signal,
    spec,
    tick,
    ts,
    week_s,
    working,
    xau_schedule,
)

WINTER = xau_schedule(break_hour=22)  # break 22:00-23:00 UTC
SUMMER = xau_schedule(break_hour=21)  # broker on DST: same local break, 1 h earlier in UTC


def blocked(schedule: list[SessionInterval], at: int, buffer: int = 10) -> bool:
    return not check_daily_break(schedule, at, buffer).passed


# ------------------------------------------------------------------ spread


def test_spread_above_max_blocks_entry() -> None:
    assert check_spread(market(last_tick=tick("2650.00", "2650.50")), D("0.50")).passed
    r = check_spread(market(last_tick=tick("2650.00", "2650.51")), D("0.50"))
    assert not r.passed
    assert r.reason == "block: spread 0.51 > max 0.50"


def test_spread_uses_the_larger_of_reported_and_tick_spread() -> None:
    m = market(last_tick=tick("2650.00", "2650.10"), spread=D("0.80"))
    assert not check_spread(m, D("0.50")).passed


# ------------------------------------------------------------------ schedule model


def test_week_start_is_sunday_midnight_utc() -> None:
    assert week_start_ns(NOW) == ts(2026, 12, 6)  # Sunday
    assert week_start_ns(ts(2026, 12, 6)) == ts(2026, 12, 6)
    assert week_start_ns(ts(2026, 12, 6) - 1) == ts(2026, 11, 29)


def test_gaps_of_standard_schedule_are_daily_breaks_and_weekend() -> None:
    gaps = closed_gaps(WINTER)
    assert len(gaps) == 5  # Mon-Thu breaks + weekend
    wk = weekend_gap(WINTER)
    assert wk is not None
    assert wk.describe() == "Fri 22:00-Sun 23:00 UTC"


def test_wrapping_interval_and_split_interval_are_equivalent() -> None:
    wrap = [SessionInterval(start_s=week_s(6, 22), end_s=week_s(0, 2))]
    split = [
        SessionInterval(start_s=week_s(6, 22), end_s=WEEK_S),
        SessionInterval(start_s=0, end_s=week_s(0, 2)),
    ]
    assert open_intervals(wrap) == open_intervals(split)
    assert [(g.start_s, g.end_s) for g in closed_gaps(wrap)] == [(week_s(0, 2), week_s(6, 22))]


def test_empty_and_zero_length_intervals() -> None:
    assert closed_gaps([]) == [filters.Gap(0, WEEK_S)]
    assert open_intervals([SessionInterval(start_s=5, end_s=5)]) == []
    full = [SessionInterval(start_s=0, end_s=WEEK_S)]
    assert closed_gaps(full) == []
    assert weekend_gap(full) is None


# ------------------------------------------------------------------ daily break


def test_daily_break_blocks_from_buffer_before_until_buffer_after() -> None:
    wed = (2026, 12, 9)
    assert not blocked(WINTER, ts(*wed, 21, 49, 59))
    assert blocked(WINTER, ts(*wed, 21, 50))  # 10 min before 22:00
    assert blocked(WINTER, ts(*wed, 22, 30))  # in the break
    assert blocked(WINTER, ts(*wed, 23, 9, 59))  # within 10 min after 23:00
    assert not blocked(WINTER, ts(*wed, 23, 10))


def test_daily_break_reasons_are_readable() -> None:
    wed = (2026, 12, 9)
    assert check_daily_break(WINTER, ts(*wed, 21, 55), 10).reason == (
        "block: 5 min before break Wed 22:00-Wed 23:00 UTC (buffer 10 min)"
    )
    assert check_daily_break(WINTER, ts(*wed, 22, 30), 10).reason == (
        "block: market closed (Wed 22:00-Wed 23:00 UTC)"
    )
    assert check_daily_break(WINTER, ts(*wed, 23, 4), 10).reason == (
        "block: 4 min after break Wed 22:00-Wed 23:00 UTC (buffer 10 min)"
    )


def test_daily_break_follows_dst_shifted_schedule() -> None:
    wed = (2026, 12, 9)
    # 21:30 UTC: inside the summer break, 30 min before the winter one
    assert blocked(SUMMER, ts(*wed, 21, 30))
    assert not blocked(WINTER, ts(*wed, 21, 30))
    # 22:15 UTC: 15 min after the summer reopen (allowed), inside the winter break
    assert not blocked(SUMMER, ts(*wed, 22, 15))
    assert blocked(WINTER, ts(*wed, 22, 15))
    # 22:05 UTC: 5 min after the summer reopen -> buffer
    assert blocked(SUMMER, ts(*wed, 22, 5))


def test_session_crossing_midnight_utc_is_open_across_midnight() -> None:
    # A broker in UTC+3 with a 00:00-01:00 local break: break 21:00-22:00 UTC, session
    # 22:00 -> 21:00 next day crosses 00:00 UTC.
    assert not blocked(SUMMER, ts(2026, 12, 9, 23, 59))
    assert not blocked(SUMMER, ts(2026, 12, 10, 0, 0))
    assert not blocked(SUMMER, ts(2026, 12, 10, 0, 1))


def test_session_crossing_the_week_boundary() -> None:
    # Open Sat 22:00 -> Sun 02:00 (wraps Sunday 00:00 UTC), closed otherwise.
    sched = [SessionInterval(start_s=week_s(6, 22), end_s=week_s(0, 2))]
    sat, sun = (2026, 12, 12), (2026, 12, 13)
    assert not blocked(sched, ts(*sat, 23, 59))
    assert not blocked(sched, ts(*sun, 0, 0))
    assert not blocked(sched, ts(*sun, 1, 49))
    assert blocked(sched, ts(*sun, 1, 50))  # 10 min before the close at 02:00
    assert blocked(sched, ts(*sat, 22, 5))  # 5 min after the open
    assert blocked(sched, ts(2026, 12, 9, 12))  # Wednesday: closed


def test_weekend_market_closed_blocks() -> None:
    r = check_daily_break(WINTER, ts(2026, 12, 12, 12), 10)  # Saturday
    assert r.reason == "block: market closed (Fri 22:00-Sun 23:00 UTC)"


def test_empty_schedule_blocks_fail_closed() -> None:
    r = check_daily_break([], NOW, 10)
    assert not r.passed
    assert r.reason == "block: empty trading schedule (market never open)"


def test_buffer_zero_blocks_only_inside_break() -> None:
    assert not blocked(WINTER, ts(2026, 12, 9, 21, 59), buffer=0)
    assert blocked(WINTER, ts(2026, 12, 9, 22, 0), buffer=0)


# ------------------------------------------------------------------ trading day


def test_next_trading_day_starts_after_the_daily_break() -> None:
    assert next_trading_day_start_ns(WINTER, NOW) == ts(2026, 12, 9, 23)
    assert next_trading_day_start_ns(SUMMER, NOW) == ts(2026, 12, 9, 22)
    # Friday afternoon -> Sunday reopen
    assert next_trading_day_start_ns(WINTER, ts(2026, 12, 11, 15)) == ts(2026, 12, 13, 23)
    # exactly at a reopen -> the following one
    assert next_trading_day_start_ns(WINTER, ts(2026, 12, 9, 23)) == ts(2026, 12, 10, 23)


def test_next_trading_day_ignores_short_technical_gaps() -> None:
    sched = [
        SessionInterval(start_s=week_s(3, 0), end_s=week_s(3, 12)),
        SessionInterval(start_s=week_s(3, 12, 5), end_s=week_s(3, 22)),  # 5-min gap
        SessionInterval(start_s=week_s(3, 23), end_s=week_s(4, 22)),
    ]
    assert next_trading_day_start_ns(sched, ts(2026, 12, 9, 11)) == ts(2026, 12, 9, 23)


def test_next_trading_day_is_utc_midnight_for_24_7_schedule() -> None:
    full = [SessionInterval(start_s=0, end_s=WEEK_S)]
    assert next_trading_day_start_ns(full, NOW) == ts(2026, 12, 10)
    assert next_trading_day_start_ns([], NOW) == ts(2026, 12, 10)


# ------------------------------------------------------------------ weekend


def test_entries_blocked_and_positions_flattened_before_friday_close() -> None:
    fri = (2026, 12, 11)
    assert check_weekend(WINTER, ts(*fri, 21, 29), 30).passed
    r = check_weekend(WINTER, ts(*fri, 21, 30), 30)
    assert not r.passed
    assert r.reason == "block: within 30 min of weekly close Fri 22:00 UTC"
    # Wednesday's break is not the weekend
    assert check_weekend(WINTER, ts(2026, 12, 9, 21, 45), 30).passed

    e = engine()
    t = ts(*fri, 21, 40)
    ev, acts = e.check_limits(
        account(ts_ns=t),
        [],
        [position()],
        market(last_tick=tick(at=t)),
        t,
        working_orders=[working()],
    )
    assert [x.kind for x in ev] == [RiskEventKind.SESSION_BLOCK]
    assert ev[0].message.startswith("weekly close Fri 22:00-Sun 23:00 UTC in <= 30 min")
    assert [a.kind for a in acts] == [
        RiskActionKind.CANCEL_ALL,
        RiskActionKind.CLOSE_ALL,
        RiskActionKind.BLOCK_ENTRIES,
    ]


def test_weekend_flatten_follows_dst_schedule() -> None:
    t = ts(2026, 12, 11, 20, 45)  # 15 min before the summer weekly close at 21:00
    assert not check_weekend(SUMMER, t, 30).passed
    assert check_weekend(WINTER, t, 30).passed


def test_weekend_flatten_disabled_with_zero_minutes() -> None:
    assert check_weekend(WINTER, ts(2026, 12, 11, 21, 59), 0).passed


def test_weekend_flatten_uses_spec_updated_after_dst_change() -> None:
    e = engine(symbol=spec(schedule=WINTER))
    t = ts(2026, 12, 11, 20, 45)
    mkt = market(last_tick=tick(at=t))
    _, acts = e.check_limits(account(ts_ns=t), [], [position()], mkt, t)
    assert RiskActionKind.CLOSE_ALL not in [a.kind for a in acts]
    e.update_spec(spec(schedule=SUMMER))
    _, acts = e.check_limits(account(ts_ns=t), [], [position()], mkt, t)
    assert RiskActionKind.CLOSE_ALL in [a.kind for a in acts]


# ------------------------------------------------------------------ flatten before break


def test_optional_flatten_before_daily_break() -> None:
    t = ts(2026, 12, 9, 21, 55)
    mkt = market(last_tick=tick(at=t))
    off = engine()
    _, acts = off.check_limits(account(ts_ns=t), [], [position()], mkt, t)
    assert [a.kind for a in acts] == [RiskActionKind.BLOCK_ENTRIES]
    on = engine(cfg(filters={"flatten_before_daily_break": True}))
    _, acts = on.check_limits(account(ts_ns=t), [], [position()], mkt, t)
    assert [a.kind for a in acts] == [RiskActionKind.CLOSE_ALL, RiskActionKind.BLOCK_ENTRIES]


# ------------------------------------------------------------------ news


def test_empty_news_calendar_never_blocks() -> None:
    assert check_news([], NOW, 15).passed
    e = engine(calendar=NewsCalendar())
    fresh(e)
    assert e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW).checks[
        "news_blackout"
    ]


def test_news_blackout_window_is_inclusive_plus_minus_buffer() -> None:
    ev = [(NOW, "US CPI")]
    assert check_news(ev, NOW - 15 * MIN - 1, 15).passed
    assert not check_news(ev, NOW - 15 * MIN, 15).passed
    assert not check_news(ev, NOW, 15).passed
    assert not check_news(ev, NOW + 15 * MIN, 15).passed
    assert check_news(ev, NOW + 15 * MIN + 1, 15).passed
    assert check_news(ev, NOW, 15).reason == "block: news blackout (US CPI) +/- 15 min"


def test_overlapping_news_windows_merge() -> None:
    ev = [(NOW, "US CPI"), (NOW + 20 * MIN, "US retail sales")]
    # 10 min after CPI is inside both windows
    r = check_news(ev, NOW + 10 * MIN, 15)
    assert r.reason == "block: news blackout (US CPI, US retail sales) +/- 15 min"
    # continuously blocked from CPI-15 to retail+15
    for m in range(-15, 36):
        assert not check_news(ev, NOW + m * MIN, 15).passed
    assert check_news(ev, NOW + 36 * MIN, 15).passed


def test_news_calendar_times_converted_exactly() -> None:
    cal = news(("NFP", ts(2027, 1, 8, 13, 30)))
    assert filters.news_event_ns(cal.events[0]) == ts(2027, 1, 8, 13, 30)


def test_news_blackout_in_engine_and_optional_flatten() -> None:
    cal = news(("FOMC", NOW + 5 * MIN))
    e = engine(calendar=cal)
    fresh(e)
    d = e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW)
    assert not d.approved
    assert "block: news blackout (FOMC) +/- 15 min" in d.reasons

    ev, acts = engine(calendar=cal).check_limits(account(), [], [position()], market(), NOW)
    assert [x.kind for x in ev] == [RiskEventKind.NEWS_BLOCK]
    assert [a.kind for a in acts] == [RiskActionKind.BLOCK_ENTRIES]
    flat = engine(cfg(filters={"flatten_before_news": True}), calendar=cal)
    _, acts = flat.check_limits(account(), [], [position()], market(), NOW)
    assert [a.kind for a in acts] == [RiskActionKind.CLOSE_ALL, RiskActionKind.BLOCK_ENTRIES]


# ------------------------------------------------------------------ stale / disconnected


def test_stale_data_blocks_new_orders() -> None:
    sa = D("5")
    assert check_stale(market(), NOW, sa).passed
    assert check_stale(market(stale=True), NOW, sa).reason == "block: market data flagged stale"
    assert check_stale(market(last_tick=None), NOW, sa).reason == "block: no tick received yet"
    old = market(last_tick=tick(at=NOW - 6 * S - 250_000_000))  # received 6.3 s ago
    assert check_stale(old, NOW, sa).reason == "block: last tick 6.3 s old > 5 s"


def test_stale_data_alerts_once() -> None:
    e = engine()
    m = market(stale=True)
    ev, acts = e.check_limits(account(), [], [], m, NOW)
    assert [x.kind for x in ev] == [RiskEventKind.STALE_DATA]
    assert [a.kind for a in acts] == [RiskActionKind.BLOCK_ENTRIES]
    ev2, _ = e.check_limits(account(), [], [], m, NOW + S)
    assert ev2 == []
    # recovers, then goes stale again: a new alert
    e.check_limits(account(), [], [], market(), NOW + 2 * S)
    ev3, _ = e.check_limits(account(), [], [], m, NOW + 3 * S)
    assert [x.kind for x in ev3] == [RiskEventKind.STALE_DATA]


def test_disconnected_blocks_until_reconciled() -> None:
    e = engine()
    m = market(connected=False)
    ev, acts = e.check_limits(account(), [], [], m, NOW)
    assert [x.kind for x in ev] == [RiskEventKind.DISCONNECTED]
    assert [a.kind for a in acts] == [RiskActionKind.BLOCK_ENTRIES]
    d = e.evaluate(signal(), account(), [], spec(), m, EM_MIN, NOW)
    assert d.checks["connected"] is False
    assert "block: disconnected or reconciliation not complete" in d.reasons


def test_stale_account_state_blocks_entries() -> None:
    e = engine()
    fresh(e)
    d = e.evaluate(signal(), account(ts_ns=NOW - 10 * S), [], spec(), market(), EM_MIN, NOW)
    assert d.checks["account_fresh"] is False


@pytest.mark.parametrize("days", [0, 1, 2, 3])
def test_mid_session_weekdays_pass_all_filters(days: int) -> None:
    t = ts(2026, 12, 7, 12) + days * DAY  # Mon..Thu noon
    assert not blocked(WINTER, t)
    assert check_weekend(WINTER, t, 30).passed


def test_trading_day_start_is_previous_reopen_after_daily_break() -> None:
    from engine.risk.filters import trading_day_start_ns

    assert trading_day_start_ns(WINTER, NOW) == ts(2026, 12, 8, 23)  # Tue 23:00 reopen
    assert trading_day_start_ns(SUMMER, NOW) == ts(2026, 12, 8, 22)
    assert trading_day_start_ns(WINTER, ts(2026, 12, 9, 23)) == ts(2026, 12, 9, 23)
    # Monday morning belongs to the day that opened Sunday 23:00
    assert trading_day_start_ns(WINTER, ts(2026, 12, 7, 3)) == ts(2026, 12, 6, 23)
    # consistent with the lock release: the next day starts where the current one ends
    assert next_trading_day_start_ns(WINTER, NOW) == trading_day_start_ns(
        WINTER, ts(2026, 12, 9, 23)
    )
    full = [SessionInterval(start_s=0, end_s=WEEK_S)]
    assert trading_day_start_ns(full, NOW) == ts(2026, 12, 9)


# ------------------------------------------------------------------ holidays (ADR-016)


XMAS_EVE = ClosedWindow(
    name="Christmas Eve early close", start_ns=ts(2026, 12, 24, 18), end_ns=ts(2026, 12, 24, 22)
)
XMAS = ClosedWindow(name="Christmas", start_ns=ts(2026, 12, 24, 23), end_ns=ts(2026, 12, 25, 22))
HOLIDAYS = [XMAS, XMAS_EVE]  # unsorted on purpose


def test_holiday_window_is_market_closed_with_buffers() -> None:
    from engine.risk.filters import check_daily_break as cdb

    assert cdb(WINTER, ts(2026, 12, 24, 17, 49), 10, HOLIDAYS).passed
    r = cdb(WINTER, ts(2026, 12, 24, 17, 55), 10, HOLIDAYS)
    assert r.reason == (
        "block: before Christmas Eve early close Thu 2026-12-24 18:00 UTC - "
        "Thu 2026-12-24 22:00 UTC (buffer 10 min)"
    )
    r = cdb(WINTER, ts(2026, 12, 24, 19), 10, HOLIDAYS)
    assert r.reason.startswith("block: market closed (Christmas Eve early close")
    # Christmas Day (weekly schedule alone says open): closed
    r = cdb(WINTER, ts(2026, 12, 25, 12), 10, HOLIDAYS)
    assert r.reason.startswith("block: market closed (Christmas Thu 2026-12-24 23:00 UTC")
    assert cdb(WINTER, ts(2026, 12, 25, 12), 10).passed  # without holidays: open
    # after a holiday that ends mid-session: buffer, then open
    mid = ClosedWindow(name="half day", start_ns=ts(2026, 12, 9, 10), end_ns=ts(2026, 12, 9, 14))
    assert not cdb(WINTER, ts(2026, 12, 9, 14, 9), 10, [mid]).passed
    assert cdb(WINTER, ts(2026, 12, 9, 14, 10), 10, [mid]).passed


def test_holiday_close_flattens_like_the_weekly_close() -> None:
    mid = ClosedWindow(name="half day", start_ns=ts(2026, 12, 9, 14), end_ns=ts(2026, 12, 9, 20))
    assert check_weekend(WINTER, ts(2026, 12, 9, 13, 29), 30, [mid]).passed
    r = check_weekend(WINTER, ts(2026, 12, 9, 13, 30), 30, [mid])
    assert r.reason == (
        "block: within 30 min of holiday close half day Wed 2026-12-09 14:00 UTC - "
        "Wed 2026-12-09 20:00 UTC"
    )
    # 0 = off (ADR-013): no flatten window, but the break buffer still blocks entries
    assert check_weekend(WINTER, ts(2026, 12, 9, 13, 55), 0, [mid]).passed
    assert not check_daily_break(WINTER, ts(2026, 12, 9, 13, 55), 10, [mid]).passed

    s = spec(holidays=[mid])
    e = engine(symbol=s)
    t = ts(2026, 12, 9, 13, 40)
    mkt = market(last_tick=tick(at=t))
    ev, acts = e.check_limits(
        account(ts_ns=t), [], [position()], mkt, t, working_orders=[working()]
    )
    assert [x.kind for x in ev] == [RiskEventKind.SESSION_BLOCK]
    assert ev[0].message.startswith("holiday close half day Wed 2026-12-09 14:00 UTC")
    assert [a.kind for a in acts] == [
        RiskActionKind.CANCEL_ALL,
        RiskActionKind.CLOSE_ALL,
        RiskActionKind.BLOCK_ENTRIES,
    ]
    ev2, _ = e.check_limits(account(ts_ns=t + S), [], [position()], mkt, t + S)
    assert ev2 == []  # edge-triggered
    off = engine(cfg(filters={"friday_flatten_minutes_before_close": 0}), symbol=s)
    _, acts = off.check_limits(account(ts_ns=t), [], [position()], mkt, t)
    assert RiskActionKind.CLOSE_ALL not in [a.kind for a in acts]


def test_overlapping_holiday_windows_block_continuously() -> None:
    a = ClosedWindow(name="A", start_ns=ts(2026, 12, 9, 10), end_ns=ts(2026, 12, 9, 13))
    b = ClosedWindow(name="B", start_ns=ts(2026, 12, 9, 12), end_ns=ts(2026, 12, 9, 15))
    for m in range(9 * 60 + 50, 15 * 60 + 10):
        t = ts(2026, 12, 9) + m * MIN
        assert not check_daily_break(WINTER, t, 10, [b, a]).passed
    assert check_daily_break(WINTER, ts(2026, 12, 9, 15, 10), 10, [a, b]).passed
    # the earliest-starting window is reported
    assert "(A " in check_daily_break(WINTER, ts(2026, 12, 9, 12, 30), 10, [b, a]).reason


def test_evaluate_blocks_entries_on_a_holiday_from_the_spec() -> None:
    s = spec(holidays=HOLIDAYS)
    t = ts(2026, 12, 25, 12)
    e = engine(symbol=s)
    acct = account(ts_ns=t)
    mkt = market(last_tick=tick(at=t))
    fresh(e, acct, now=t, mkt=mkt)
    d = e.evaluate(signal(), acct, [], s, mkt, EM_MIN, t)
    assert not d.approved
    assert d.checks["daily_break"] is False
    plain = engine()
    fresh(plain, acct, now=t, mkt=mkt)
    assert plain.evaluate(signal(), acct, [], spec(), mkt, EM_MIN, t).approved
