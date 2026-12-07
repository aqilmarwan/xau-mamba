"""BRIEF §5.2 loss limits and the kill switch."""

from __future__ import annotations

from decimal import Decimal as D

from engine.contracts import RiskActionKind, RiskEventKind, Severity
from engine.risk import limits
from tests.unit.risk.factories import (
    EM_MIN,
    MIN,
    NOW,
    H,
    S,
    account,
    engine,
    fresh,
    market,
    position,
    signal,
    spec,
    tick,
    trade,
    ts,
)


def kinds(actions):  # type: ignore[no-untyped-def]
    return [a.kind for a in actions]


# ------------------------------------------------------------------ daily loss


def test_daily_loss_threshold_is_inclusive() -> None:
    lim = D("0.25")
    assert not limits.daily_loss(account("75.01", day_start_equity=D("100")), lim).breached
    b = limits.daily_loss(account("75", day_start_equity=D("100")), lim)
    assert b.breached
    assert b.message == ("daily loss 25% >= limit 25% (equity 75.00, day start equity 100.00)")


def test_daily_limit_crossing_mid_trade_closes_everything_and_locks() -> None:
    e = engine()
    pos = position(1, unrealized_pnl=D("-32"))
    # still inside the limit with the trade open
    acct = account("100", day_start_equity=D("125"))
    ev, acts = e.check_limits(acct, [], [pos], market(), NOW)
    assert ev == []
    assert acts == []
    # price moves against the open trade: equity 93.75 = -25% of 125
    acct2 = account("93.75", day_start_equity=D("125"), ts_ns=NOW + S)
    ev, acts = e.check_limits(acct2, [], [pos], market(), NOW + S)
    assert [x.kind for x in ev] == [RiskEventKind.DAILY_LIMIT]
    assert ev[0].severity is Severity.CRITICAL
    assert ev[0].message.startswith("daily loss limit: daily loss 25% >= limit 25%")
    assert kinds(acts) == [RiskActionKind.CLOSE_ALL, RiskActionKind.BLOCK_ENTRIES]
    # lock is until the next trading day: the reopen after Wed's 22:00-23:00 break
    assert e.day_lock_until_ns == ts(2026, 12, 9, 23)


def test_daily_lock_persists_after_equity_recovers_and_releases_next_trading_day() -> None:
    e = engine()
    e.check_limits(account("90", day_start_equity=D("125")), [], [], market(), NOW)
    assert e.day_lock_until_ns is not None
    # equity recovers (e.g. a deposit or quote glitch): still locked, no duplicate event
    ok_acct = account("125", ts_ns=NOW + H)
    ev, acts = e.check_limits(ok_acct, [], [], market(last_tick=tick(at=NOW + H)), NOW + H)
    assert ev == []
    assert kinds(acts) == [RiskActionKind.BLOCK_ENTRIES]
    d = e.evaluate(
        signal(), ok_acct, [], spec(), market(last_tick=tick(at=NOW + H)), EM_MIN, NOW + H
    )
    assert not d.approved
    assert d.checks["daily_loss_limit"] is False
    assert any(
        r.startswith("block: daily loss limit hit, no entries until Wed 2026-12-09 23:00 UTC")
        for r in d.reasons
    )
    # next trading day (Thu 00:00 UTC is mid-session: not in a break buffer)
    t = ts(2026, 12, 10, 1)
    acct = account("125", ts_ns=t)
    mkt = market(last_tick=tick(at=t))
    ev, acts = e.check_limits(acct, [], [], mkt, t)
    assert e.day_lock_until_ns is None
    assert acts == []
    assert e.evaluate(signal(), acct, [], spec(), mkt, EM_MIN, t).approved


def test_daily_lock_cancels_working_entry_orders() -> None:
    from tests.unit.risk.factories import working

    e = engine()
    _, acts = e.check_limits(
        account("90", day_start_equity=D("125")), [], [], market(), NOW, working_orders=[working()]
    )
    assert kinds(acts) == [RiskActionKind.CANCEL_ALL, RiskActionKind.BLOCK_ENTRIES]


def test_daily_limit_blocks_evaluate_even_before_check_limits_latches() -> None:
    e = engine()
    fresh(e)
    acct = account("93", day_start_equity=D("125"))
    d = e.evaluate(signal(), acct, [], spec(), market(), EM_MIN, NOW)
    assert d.checks["daily_loss_limit"] is False


# ------------------------------------------------------------------ cooldown


def test_three_consecutive_losses_start_30_minute_cooldown() -> None:
    e = engine()
    trades = [
        trade("-5", NOW - 3 * MIN, 1),
        trade("-5", NOW - 2 * MIN, 2),
        trade("-1", NOW - MIN, 3),
    ]
    ev, acts = e.check_limits(account(), trades, [], market(), NOW)
    assert [x.kind for x in ev] == [RiskEventKind.COOLDOWN]
    assert ev[0].message.startswith(
        "3 consecutive losses: cooldown 30 min until Wed 2026-12-09 12:29 UTC"
    )
    assert kinds(acts) == [RiskActionKind.BLOCK_ENTRIES]
    assert e.cooldown_until_ns == NOW - MIN + 30 * MIN
    d = e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW)
    assert d.checks["cooldown"] is False
    # second call: no duplicate event, still blocking
    ev2, acts2 = e.check_limits(account(), trades, [], market(), NOW + S)
    assert ev2 == []
    assert kinds(acts2) == [RiskActionKind.BLOCK_ENTRIES]
    # after 30 min the cooldown has expired
    t = NOW - MIN + 30 * MIN
    acct = account(ts_ns=t)
    mkt = market(last_tick=tick(at=t))
    _, acts3 = e.check_limits(acct, trades, [], mkt, t)
    assert acts3 == []
    assert e.evaluate(signal(), acct, [], spec(), mkt, EM_MIN, t).approved


def test_two_losses_or_interrupted_streak_do_not_cool_down() -> None:
    e = engine()
    two = [trade("-5", NOW - 2 * MIN, 1), trade("-5", NOW - MIN, 2)]
    assert e.check_limits(account(), two, [], market(), NOW) == ([], [])
    mixed = [
        trade("-5", NOW - 4 * MIN, 1),
        trade("-5", NOW - 3 * MIN, 2),
        trade("2", NOW - 2 * MIN, 3),
        trade("-1", NOW - MIN, 4),
    ]
    assert limits.loss_streak(mixed) == 1
    assert e.check_limits(account(), mixed, [], market(), NOW) == ([], [])


def test_loss_streak_uses_close_order_and_counts_scratch_trades() -> None:
    unordered = [
        trade("-1", NOW - MIN, 3),
        trade("4", NOW - 3 * MIN, 1),
        trade("0", NOW - 2 * MIN, 2),
    ]
    assert limits.loss_streak(unordered) == 2  # pnl_net 0 is not a win


def test_fourth_loss_restarts_cooldown() -> None:
    trades = [trade("-1", NOW - (4 - i) * MIN, i) for i in range(3)]
    first = limits.cooldown_until_ns(trades, 3, 30)
    trades.append(trade("-1", NOW + 40 * MIN, 9))
    assert limits.cooldown_until_ns(trades, 3, 30) == NOW + 70 * MIN
    assert first == NOW - 2 * MIN + 30 * MIN


# ------------------------------------------------------------------ kill switch


def test_trailing_drawdown_40pct_from_peak_triggers_kill() -> None:
    e = engine()
    acct = account("120", peak_equity=D("200"), day_start_equity=D("120"), start_capital=D("125"))
    ev, acts = e.check_limits(acct, [], [position()], market(), NOW)
    assert [x.kind for x in ev] == [RiskEventKind.TRAILING_DD_KILL, RiskEventKind.KILL_SWITCH]
    assert all(x.severity is Severity.CRITICAL for x in ev)
    assert kinds(acts) == [RiskActionKind.KILL]
    assert e.killed
    assert e.kill_reason is not None
    assert e.kill_reason.startswith("trailing drawdown 40% >= limit 40%")


def test_trailing_drawdown_just_inside_limit_does_not_kill() -> None:
    e = engine()
    acct = account("120.01", peak_equity=D("200"), day_start_equity=D("120.01"))
    assert e.check_limits(acct, [], [], market(), NOW) == ([], [])
    assert not e.killed


def test_hard_loss_50pct_from_start_capital_triggers_kill() -> None:
    e = engine()
    acct = account("62.50", day_start_equity=D("70"), peak_equity=D("100"))
    ev, acts = e.check_limits(acct, [], [], market(), NOW)
    assert RiskEventKind.HARD_LOSS_KILL in [x.kind for x in ev]
    assert ev[-1].kind is RiskEventKind.KILL_SWITCH
    assert kinds(acts) == [RiskActionKind.KILL]


def test_kill_latch_survives_recovery_and_blocks_every_entry() -> None:
    e = engine()
    e.check_limits(
        account("60", day_start_equity=D("60"), peak_equity=D("60")), [], [], market(), NOW
    )
    assert e.killed
    ok = account("125", ts_ns=NOW + S)
    ev, acts = e.check_limits(ok, [], [], market(), NOW + S)
    assert ev == []  # edge-triggered: no repeat events
    assert kinds(acts) == [RiskActionKind.KILL]  # level-triggered
    d = e.evaluate(signal(), ok, [], spec(), market(), EM_MIN, NOW + S)
    assert not d.approved
    assert d.checks["kill_switch"] is False


def test_external_kill_and_restore_from_persistent_flag() -> None:
    e = engine()
    e.kill("dashboard button")
    assert e.killed
    assert e.kill_reason == "dashboard button"
    e.kill("second press")  # first reason kept
    assert e.kill_reason == "dashboard button"
    restored = engine(killed=True)
    fresh(restored)
    assert restored.kill_reason == "restored from the persistent kill flag"
    d = restored.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW)
    assert not d.approved


def test_non_positive_reference_fails_closed() -> None:
    b = limits.hard_loss(account(start_capital=D("0")), D("0.5"))
    assert b.breached
    assert b.loss_fraction is None
    assert "fail closed" in b.message
    assert limits.daily_loss(account(day_start_equity=D("0")), D("0.25")).breached


def test_stale_peak_below_equity_uses_equity_as_peak() -> None:
    b = limits.trailing_drawdown(account("150", peak_equity=D("100")), D("0.4"))
    assert not b.breached
    assert b.loss_fraction == 0


def test_loss_streak_carries_over_the_trading_day_boundary() -> None:
    # L, L before Wed's 22:00 break, L after the 23:00 reopen: the new day's
    # closed_trades_today holds only the third loss, but the streak is 3 (BRIEF §5.2).
    e = engine()
    day1 = [trade("-2", ts(2026, 12, 9, 21, 30), 1), trade("-2", ts(2026, 12, 9, 21, 40), 2)]
    t1 = ts(2026, 12, 9, 21, 45)
    ev, _ = e.check_limits(account(ts_ns=t1), day1, [], market(last_tick=tick(at=t1)), t1)
    assert RiskEventKind.COOLDOWN not in [x.kind for x in ev]
    loss3 = trade("-2", ts(2026, 12, 9, 23, 20), 3)
    t2 = ts(2026, 12, 9, 23, 21)
    ev, acts = e.check_limits(account(ts_ns=t2), [loss3], [], market(last_tick=tick(at=t2)), t2)
    assert [x.kind for x in ev] == [RiskEventKind.COOLDOWN]
    assert ev[0].message.startswith("3 consecutive losses")
    assert e.cooldown_until_ns == ts(2026, 12, 9, 23, 50)
    assert kinds(acts) == [RiskActionKind.BLOCK_ENTRIES]


def test_win_on_the_new_day_resets_the_carried_streak() -> None:
    e = engine()
    day1 = [trade("-2", ts(2026, 12, 9, 21, 30), 1), trade("-2", ts(2026, 12, 9, 21, 40), 2)]
    t1 = ts(2026, 12, 9, 21, 45)
    e.check_limits(account(ts_ns=t1), day1, [], market(last_tick=tick(at=t1)), t1)
    day2 = [trade("3", ts(2026, 12, 9, 23, 15), 3), trade("-1", ts(2026, 12, 9, 23, 20), 4)]
    t2 = ts(2026, 12, 9, 23, 21)
    ev, _ = e.check_limits(account(ts_ns=t2), day2, [], market(last_tick=tick(at=t2)), t2)
    assert RiskEventKind.COOLDOWN not in [x.kind for x in ev]
    assert e.cooldown_until_ns is None


def test_streak_history_is_bounded_deduplicated_and_order_safe() -> None:
    a = trade("-1", NOW - 5 * MIN, 1)
    win = trade("2", NOW - 4 * MIN, 2)
    b = trade("-1", NOW - 3 * MIN, 3)
    c = trade("-1", NOW - 2 * MIN, 4)
    h = limits.merge_streak_history((), [a, win, b])
    assert h == (win, b)  # nothing before the latest win is kept
    h = limits.merge_streak_history(h, [b, c])  # b repeated: de-duplicated
    assert h == (win, b, c)
    assert limits.loss_streak(h) == 2
    late_old_loss = trade("-1", NOW - 10 * MIN, 9)  # arrives late, closed before the win
    assert limits.merge_streak_history(h, [late_old_loss]) == (win, b, c)
    assert limits.merge_streak_history((), []) == ()


def test_restart_seeded_with_recent_trades_keeps_the_streak() -> None:
    # Process restarts after L, L on day D; storage seeds them; one more loss on D+1.
    seed = [trade("-2", ts(2026, 12, 9, 21, 30), 1), trade("-2", ts(2026, 12, 9, 21, 40), 2)]
    e = engine(recent_closed_trades=seed)
    loss3 = trade("-2", ts(2026, 12, 9, 23, 20), 3)
    t = ts(2026, 12, 9, 23, 21)
    ev, _ = e.check_limits(account(ts_ns=t), [loss3], [], market(last_tick=tick(at=t)), t)
    assert [x.kind for x in ev] == [RiskEventKind.COOLDOWN]
    # without the seed, the restart forgets the streak
    fresh_engine = engine()
    ev, _ = fresh_engine.check_limits(
        account(ts_ns=t), [loss3], [], market(last_tick=tick(at=t)), t
    )
    assert ev == []


def test_daily_lock_cancels_partially_filled_entry_but_not_a_close_in_flight() -> None:
    """Review R-1: CLOSE ALL must include the unfilled remainder of a partial entry, and
    must not cancel the close order of a position."""
    from engine.contracts import OrderState, OrderType, Side
    from tests.unit.risk.factories import working

    pos = position(1)
    hit = account("90", day_start_equity=D("125"))
    remainder = working(6, position_id=1, state=OrderState.PARTIALLY_FILLED)
    _, acts = engine().check_limits(hit, [], [pos], market(), NOW, working_orders=[remainder])
    assert kinds(acts) == [
        RiskActionKind.CANCEL_ALL,
        RiskActionKind.CLOSE_ALL,
        RiskActionKind.BLOCK_ENTRIES,
    ]
    closing = working(8, Side.SELL, position_id=1, order_type=OrderType.MARKET, price=None)
    _, acts = engine().check_limits(hit, [], [pos], market(), NOW, working_orders=[closing])
    assert kinds(acts) == [RiskActionKind.CLOSE_ALL, RiskActionKind.BLOCK_ENTRIES]


def test_pre_boundary_account_does_not_relatch_the_daily_lock() -> None:
    """Review R-2: at the reopen, a snapshot from before the trading-day boundary still has
    the old day_start_equity; it must not lock the whole new trading day."""
    e = engine()
    e.check_limits(account("90", day_start_equity=D("125")), [], [], market(), NOW)
    assert e.day_lock_until_ns == ts(2026, 12, 9, 23)
    reopen = ts(2026, 12, 9, 23)
    stale = account("90", day_start_equity=D("125"), ts_ns=reopen - 2 * S)
    t = reopen + S
    ev, acts = e.check_limits(stale, [], [], market(last_tick=tick(at=t)), t)
    assert RiskEventKind.DAILY_LIMIT not in [x.kind for x in ev]  # only the post-break block
    assert e.day_lock_until_ns is None
    assert acts[-1].kind is RiskActionKind.BLOCK_ENTRIES
    assert "account state predates the current trading day" in acts[-1].reason
    # the same snapshot is refused by evaluate (fail closed until the portfolio rolls the day)
    d = e.evaluate(signal(), stale, [], spec(), market(last_tick=tick(at=t)), EM_MIN, t)
    assert d.checks["account_fresh"] is False
    assert (
        "block: account state predates the trading day that started Wed 2026-12-09 23:00 UTC"
        in d.reasons
    )
    # a rolled day-D+1 account is approved once outside the post-break buffer
    t2 = reopen + 15 * MIN
    rolled = account(
        "90", day_start_equity=D("90"), start_capital=D("125"), peak_equity=D("125"), ts_ns=t2
    )
    mkt = market(last_tick=tick(at=t2))
    e.check_limits(rolled, [], [], mkt, t2)
    assert e.evaluate(signal(), rolled, [], spec(), mkt, EM_MIN, t2).approved


def test_real_breach_on_the_new_trading_day_still_locks() -> None:
    e = engine()
    t = ts(2026, 12, 10, 2)  # Thu 02:00, day started Wed 23:00
    hit = account("70", day_start_equity=D("95"), peak_equity=D("110"), ts_ns=t)
    ev, _ = e.check_limits(hit, [], [], market(last_tick=tick(at=t)), t)
    assert [x.kind for x in ev] == [RiskEventKind.DAILY_LIMIT]
    assert e.day_lock_until_ns == ts(2026, 12, 10, 23)


def test_streak_history_is_capped_when_there_is_no_win() -> None:
    """Review R-6: no win means no natural bound; the history keeps the newest max_len."""
    losses = [trade("-1", NOW + i * MIN, i) for i in range(250)]
    h = limits.merge_streak_history((), losses, max_len=100)
    assert len(h) == 100
    assert h[-1] == losses[-1]
    assert limits.loss_streak(h) == 100
    assert limits.cooldown_until_ns(h, 3, 30) == losses[-1].closed_ts_ns + 30 * MIN
    import pytest

    with pytest.raises(ValueError, match="max_len"):
        limits.merge_streak_history((), losses, max_len=0)
