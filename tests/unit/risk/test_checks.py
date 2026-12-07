"""BRIEF §5.1 rules for both modes and §5.2 per-order limits (checks + plan)."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from engine.contracts import OrderState, OrderType, Side
from engine.risk import checks
from engine.risk.checks import (
    check_max_positions,
    check_no_working_entries,
    check_same_direction,
    check_sl_tp,
    check_throttle,
    check_volume,
    commission_per_side,
    entry_price,
    loss_at_sl,
    open_positions_loss_to,
)
from tests.unit.risk.factories import (
    EM_MIN,
    MIN,
    NOW,
    S,
    account,
    cfg,
    engine,
    fresh,
    market,
    position,
    signal,
    spec,
    tick,
    working,
)

# ------------------------------------------------------------------ SL / TP


def test_every_entry_requires_sl_and_tp_on_correct_sides() -> None:
    assert check_sl_tp(signal(), D("2650")).passed
    assert check_sl_tp(signal(Side.SELL), D("2650")).passed
    bad_buy = check_sl_tp(signal(sl=D("2651")), D("2650"))
    assert not bad_buy.passed
    assert bad_buy.reason == "skip: BUY needs SL < entry < TP (SL 2651, entry 2650, TP 2654.00)"
    assert not check_sl_tp(signal(tp=D("2649")), D("2650")).passed
    assert not check_sl_tp(signal(Side.SELL, sl=D("2649")), D("2650")).passed
    assert not check_sl_tp(signal(Side.SELL, tp=D("2651")), D("2650")).passed


@pytest.mark.parametrize(("sl", "tp"), [("0", "2654"), ("2648", "0"), ("-1", "2654")])
def test_non_positive_sl_or_tp_rejected(sl: str, tp: str) -> None:
    r = check_sl_tp(signal(sl=D(sl), tp=D(tp)), D("2650"))
    assert not r.passed
    assert "must be > 0" in r.reason


def test_market_order_entry_uses_ask_for_buy_and_bid_for_sell() -> None:
    t = tick("2650.00", "2650.20")
    buy = signal(order_type=OrderType.MARKET, limit_price=None)
    sell = signal(Side.SELL, order_type=OrderType.MARKET, limit_price=None)
    assert entry_price(buy, t) == D("2650.20")
    assert entry_price(sell, t) == D("2650.00")
    assert entry_price(buy, None) is None
    assert not check_sl_tp(buy, None).passed


def test_engine_never_approves_signal_with_invalid_sl() -> None:
    e = engine()
    fresh(e)
    d = e.evaluate(signal(sl=D("2655")), account(), [], spec(), market(), EM_MIN, NOW)
    assert not d.approved
    assert d.lots == 0
    assert d.checks["sl_tp_valid"] is False
    assert d.checks["sizing"] is False  # not evaluated -> fails closed


# ------------------------------------------------------------------ SL feasibility


def test_loss_at_sl_includes_spread_commission_and_slippage() -> None:
    # (2.00 distance + 0.20 spread + 0.20 slippage) x 100 oz + 2 x 3.50 commission
    loss = loss_at_sl(
        entry=D("2650"), sl=D("2648"), spec=spec(), spread=D("0.20"), slippage_buffer=D("0.20")
    )
    assert loss(D("1")) == D("247.00")
    assert loss(D("0.10")) == D("24.70")
    assert loss(D("0")) == 0


def test_loss_at_sl_ignores_negative_commission_and_spread() -> None:
    loss = loss_at_sl(
        entry=D("2650"),
        sl=D("2648"),
        spec=spec(commission_per_lot_side=D("-1")),
        spread=D("-0.1"),
        slippage_buffer=D("0"),
    )
    assert loss(D("1")) == D("200")


def test_max_loss_per_trade_resizes_volume() -> None:
    e = engine()
    fresh(e)
    d = e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW)
    # sizing gives 0.12 lots (loss 29.64 = 23.7%); 20% of 125 = 25 -> 0.10 lots (24.70)
    assert d.approved
    assert d.lots == D("0.10")
    assert any(r.startswith("resize: 0.12 -> 0.1 lots (max loss per trade)") for r in d.reasons)


def test_min_lot_breaching_max_loss_skips_with_reason() -> None:
    e = engine()
    fresh(e)
    # SL 40 away: 0.01 lot loses (40 + 0.4) x 1 + 0.07 = 40.47 = 32.4% of 125 > 20%
    d = e.evaluate(signal(sl=D("2610")), account(), [], spec(), market(), EM_MIN, NOW)
    assert not d.approved
    assert d.lots == 0
    assert d.checks["max_loss_per_trade"] is False
    assert "skip: min lot loss 32.4% > max 20%" in d.reasons


def test_stop_out_distance_resizes_volume() -> None:
    # Margin already heavy: 100 used of equity 125. A new order whose SL loss pushes the
    # margin level at SL below 70% is cut down.
    acct = account(margin_used=D("100"), free_margin=D("25"), margin_level_pct=D("125"))
    # open loss to 2649: (1.00 + 0.2) x 100 x 0.30 + 3.50 x 0.30 = 37.05 -> equity 87.95
    # (87.95 - 147 x) / (100 + 530 x) >= 0.70  ->  x <= 0.0346: 0.03 lots, sizing says 0.04
    pos = position(1, lots=D("0.30"), unrealized_pnl=D("1"), sl=D("2648.00"))
    cf = cfg(sizing={"margin_usage": D("1.0"), "tranches": [D("0.2"), D("0.8")]})
    e = engine(cf)
    fresh(e, acct, positions=[pos])
    sig = signal(limit_price=D("2650"), sl=D("2649.00"), tp=D("2660"))
    d = e.evaluate(sig, acct, [pos], spec(), market(), EM_MIN, NOW)
    assert d.approved, d.reasons
    # level at SL = equity_at_sl / (100 + margin) must be >= 70%
    loss = loss_at_sl(
        entry=D("2650"), sl=D("2649"), spec=spec(), spread=D("0.2"), slippage_buffer=D("0.2")
    )
    open_loss = open_positions_loss_to(
        [pos],
        target=D("2649"),
        spec=spec(),
        bid=D("2650"),
        ask=D("2650.2"),
        slippage_buffer=D("0.2"),
    )
    level = (D(125) - open_loss - loss(d.lots)) / (D(100) + d.lots / D("0.01") * EM_MIN) * 100
    assert level >= 70
    assert d.lots == D("0.03")
    assert "resize: 0.04 -> 0.03 lots (stop-out distance)" in d.reasons


def test_stop_out_distance_skips_when_even_min_lot_fails() -> None:
    acct = account(margin_used=D("170"), free_margin=D("-45"), margin_level_pct=D("73.5"))
    e = engine(
        cfg(margin_guard={"block_entries_below_pct": D("60"), "close_worst_below_pct": D("50")})
    )
    pos = position(1, lots=D("0.30"), sl=D("2648"))
    fresh(e, acct, positions=[pos])
    d = e.evaluate(signal(sl=D("2645")), acct, [pos], spec(), market(), EM_MIN, NOW)
    assert not d.approved
    assert d.checks["stop_out_distance"] is False
    assert any(
        r.startswith("skip: margin level at SL") and "even for min lot" in r for r in d.reasons
    )


def test_open_positions_loss_capped_by_their_own_sl() -> None:
    p = position(1, lots=D("0.10"), sl=D("2649.00"))
    # mark 2650 (bid), new SL 2645, but p closes at its SL 2649: 1.00 + 0.2 slip per oz
    loss = open_positions_loss_to(
        [p],
        target=D("2645"),
        spec=spec(),
        bid=D("2650"),
        ask=D("2650.2"),
        slippage_buffer=D("0.2"),
    )
    assert loss == (D("1.00") + D("0.2")) * 100 * D("0.10") + D("3.50") * D("0.10")
    # an unprotected position takes the whole move
    loss2 = open_positions_loss_to(
        [position(1, lots=D("0.10"), sl=None)],
        target=D("2645"),
        spec=spec(),
        bid=D("2650"),
        ask=D("2650.2"),
        slippage_buffer=D("0"),
    )
    assert loss2 == D("5") * 100 * D("0.10") + D("0.35")


# ------------------------------------------------------------------ volume rules


def test_volume_rules_min_max_step() -> None:
    s = spec(min_lots=D("0.01"), step_lots=D("0.01"), max_lots=D("5"))
    assert check_volume(D("0.01"), s).passed
    assert check_volume(D("5"), s).passed
    assert check_volume(D("0.005"), s).reason == "skip: volume 0.005 below min 0.01"
    assert check_volume(D("5.01"), s).reason == "skip: volume 5.01 above max 5"
    assert check_volume(D("0.015"), s).reason == "skip: volume 0.015 not a multiple of step 0.01"


def test_volume_rounded_down_to_step_and_capped_at_max() -> None:
    e = engine()
    fresh(e, account("100000"))
    # big account, tight SL: sizing wants more than max_lots=2
    s = spec(max_lots=D("2"))
    d = e.evaluate(
        signal(sl=D("2649.5")),
        account("100000", day_start_equity=D("100000"), peak_equity=D("100000")),
        [],
        s,
        market(),
        EM_MIN,
        NOW,
    )
    assert d.approved, d.reasons
    assert d.lots == D("2")


# ------------------------------------------------------------------ positions


def test_max_positions_blocks_new_entries() -> None:
    ps = [position(i) for i in (1, 2, 3)]
    r = check_max_positions(ps, 3)
    assert not r.passed
    assert r.reason == "block: 3 open positions >= max 3"
    assert check_max_positions(ps[:2], 3).passed


def test_same_direction_only_no_hedging() -> None:
    r = check_same_direction(Side.SELL, [position(1, Side.BUY)], [])
    assert not r.passed
    assert r.reason == "block: SELL signal against open BUY positions 1"
    r2 = check_same_direction(Side.SELL, [], [working(7, Side.BUY)])
    assert r2.reason == "block: SELL signal against open BUY orders 7"
    assert check_same_direction(Side.BUY, [position(1, Side.BUY)], []).passed


def test_same_direction_enforced_by_engine() -> None:
    e = engine()
    pos = position(1, Side.BUY)
    fresh(e, positions=[pos])
    d = e.evaluate(signal(Side.SELL), account(), [pos], spec(), market(), EM_MIN, NOW)
    assert not d.approved
    assert d.checks["same_direction"] is False


def test_working_entry_order_blocks_new_entry() -> None:
    r = check_no_working_entries([working(5)])
    assert not r.passed
    assert r.reason == "block: entry order(s) 5 still working"
    # terminal orders do not count
    assert check_no_working_entries([working(7, state=OrderState.CANCELLED)]).passed


def test_position_linked_order_is_an_entry_unless_it_reduces_exposure() -> None:
    """Review R-1: the Open API links the unfilled remainder of a partially filled entry to
    its position. Same side = still an entry; opposite side = a close in flight."""
    buy = position(1, Side.BUY)
    remainder = working(6, Side.BUY, position_id=1, state=OrderState.PARTIALLY_FILLED)
    closing = working(8, Side.SELL, position_id=1, order_type=OrderType.MARKET, price=None)
    assert checks.working_entry_orders([remainder], [buy]) == [remainder]
    assert checks.working_entry_orders([closing], [buy]) == []
    # linked to a position we don't know about: counted (conservative)
    assert checks.working_entry_orders([closing], []) == [closing]
    r = check_no_working_entries([remainder], [buy])
    assert r.reason == "block: entry order(s) 6 still working"
    assert check_no_working_entries([closing], [buy]).passed


def test_partially_filled_entry_blocks_add_in_engine() -> None:
    e = engine()
    p1 = position(1)
    remainder = working(6, position_id=1, state=OrderState.PARTIALLY_FILLED)
    fresh(e, positions=[p1])
    assert e.evaluate(signal(), account(), [p1], spec(), market(), EM_MIN, NOW).approved
    d = e.evaluate(
        signal(), account(), [p1], spec(), market(), EM_MIN, NOW, working_orders=[remainder]
    )
    assert not d.approved
    assert d.checks["no_working_entry"] is False


def test_tranche_3_blocked_when_positions_1_and_2_not_at_breakeven() -> None:
    e = engine()
    p1 = position(1, lots=D("0.06"), entry_price=D("2645"), sl=D("2646"), unrealized_pnl=D("30"))
    p2 = position(2, lots=D("0.03"), entry_price=D("2648"), sl=D("2647"), unrealized_pnl=D("6"))
    acct = account(margin_used=D("47.7"), margin_level_pct=D("262"))
    fresh(e, acct, positions=[p1, p2])
    d = e.evaluate(signal(), acct, [p1, p2], spec(), market(), EM_MIN, NOW)
    assert not d.approved
    assert d.checks["add_on_rule"] is False
    assert any("position 2 SL 2647 not at breakeven (entry 2648)" in r for r in d.reasons)
    # move p2's SL to breakeven: tranche 3 allowed
    p2_be = p2.model_copy(update={"sl": D("2648")})
    d2 = e.evaluate(signal(), acct, [p1, p2_be], spec(), market(), EM_MIN, NOW)
    assert d2.approved, d2.reasons
    assert d2.tranche_index == 2


def test_add_on_blocked_when_a_position_is_losing() -> None:
    e = engine()
    p1 = position(1, unrealized_pnl=D("-0.50"))
    fresh(e, positions=[p1])
    d = e.evaluate(signal(), account(), [p1], spec(), market(), EM_MIN, NOW)
    assert d.checks["add_on_rule"] is False


def test_unprotected_position_blocks_entries() -> None:
    e = engine()
    p = position(1, tp=None)
    fresh(e, positions=[p])
    d = e.evaluate(signal(), account(), [p], spec(), market(), EM_MIN, NOW)
    assert not d.approved
    assert d.checks["positions_protected"] is False
    assert "block: unprotected position(s) 1 (no SL/TP)" in d.reasons


# ------------------------------------------------------------------ throttle


def test_orders_per_minute_throttle() -> None:
    assert check_throttle([NOW - i * S for i in range(9)], NOW, 10).passed
    r = check_throttle([NOW - i * S for i in range(10)], NOW, 10)
    assert not r.passed
    assert r.reason == "block: 10 orders in the last 60 s >= max 10"
    # orders exactly 60 s old have left the window
    assert check_throttle([NOW - MIN] * 10, NOW, 10).passed


def test_engine_throttles_the_eleventh_approval_within_a_minute() -> None:
    e = engine()
    approvals = []
    for i in range(11):
        now = NOW + i * S
        acct = account(ts_ns=now)
        mkt = market(last_tick=tick(at=now))
        fresh(e, acct, now=now, mkt=mkt)
        d = e.evaluate(signal(), acct, [], spec(), mkt, EM_MIN, now)
        approvals.append(d.approved)
    assert approvals == [True] * 10 + [False]
    later = NOW + 61 * S
    acct = account(ts_ns=later)
    mkt = market(last_tick=tick(at=later))
    fresh(e, acct, now=later, mkt=mkt)
    assert e.evaluate(signal(), acct, [], spec(), mkt, EM_MIN, later).approved


def test_orders_in_window_counts_future_timestamps() -> None:
    assert checks.orders_in_window([NOW + S], NOW, MIN) == 1


# ------------------------------------------------------------------ minimum commission (ADR-014)


def test_commission_per_side_uses_broker_minimum_when_larger() -> None:
    s = spec(commission_per_lot_side=D("3.50"), min_commission_per_side=D("1.00"))
    assert commission_per_side(s, D("0.01")) == D("1.00")  # 0.035 < 1.00 minimum
    assert commission_per_side(s, D("0.28")) == D("1.00")  # 0.98 < 1.00
    assert commission_per_side(s, D("1")) == D("3.50")  # rate dominates
    assert commission_per_side(s, D("0")) == 0
    assert commission_per_side(spec(), D("0.01")) == D("0.035")  # no minimum


def test_minimum_commission_makes_min_lot_breach_max_loss() -> None:
    # 0.01 lot, price loss (23.10 + 0.2 + 0.2) x 1 oz = 23.50.
    # Without a minimum: + 2 x 0.035 = 23.57 <= 25 (20% of 125) -> approved.
    # With a 1.00 minimum per side: + 2.00 = 25.50 > 25 -> skipped.
    sig = signal(sl=D("2626.90"))
    plain = engine()
    fresh(plain)
    d = plain.evaluate(sig, account(), [], spec(), market(), EM_MIN, NOW)
    assert d.approved, d.reasons
    assert d.lots == D("0.01")
    s = spec(min_commission_per_side=D("1.00"))
    e = engine(symbol=s)
    fresh(e)
    d = e.evaluate(sig, account(), [], s, market(), EM_MIN, NOW)
    assert not d.approved
    assert d.checks["max_loss_per_trade"] is False
    assert "skip: min lot loss 20.4% > max 20%" in d.reasons


def test_minimum_commission_reduces_resized_volume() -> None:
    # SL 2.00 away: price loss 240 per lot. Max loss 25.
    # rate only: 0.10 lots -> 24.00 + 0.70 = 24.70 fits.
    # minimum 1.00/side: 0.10 lots -> 24.00 + 2.00 = 26.00 > 25; 0.09 -> 21.60 + 2.00 fits.
    s = spec(min_commission_per_side=D("1.00"))
    e = engine(symbol=s)
    fresh(e)
    d = e.evaluate(signal(), account(), [], s, market(), EM_MIN, NOW)
    assert d.approved, d.reasons
    assert d.lots == D("0.09")
    assert d.reasons[-1].startswith("loss at SL 23.60 (18.9% of equity)")


def test_open_positions_closing_cost_uses_minimum_commission() -> None:
    p = position(1, lots=D("0.01"), sl=D("2649.00"))
    s = spec(min_commission_per_side=D("1.00"))
    loss = open_positions_loss_to(
        [p], target=D("2645"), spec=s, bid=D("2650"), ask=D("2650.2"), slippage_buffer=D("0")
    )
    assert loss == D("1.00") * 100 * D("0.01") + D("1.00")
