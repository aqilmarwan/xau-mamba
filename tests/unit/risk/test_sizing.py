"""BRIEF §5.1 sizing modes."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from engine.contracts import Side
from engine.risk._common import max_steps_where, steps_ceil, steps_floor
from engine.risk.sizing import (
    add_on_allowed,
    estimate_margin,
    floor_to_step,
    margin_budget,
    size_fixed_fractional,
    size_full_margin,
    sl_at_breakeven_or_better,
    tier_leverage,
)
from tests.unit.risk.factories import EM_MIN, TIERS, cfg, mode_b, position, spec

SIZING = cfg().sizing


def full(equity: str = "125", margin_used: str = "0", n_open: int = 0, em: D = EM_MIN, **kw):  # type: ignore[no-untyped-def]
    return size_full_margin(
        equity=D(equity),
        margin_used=D(margin_used),
        open_positions=n_open,
        cfg=kw.pop("sizing", SIZING),
        spec=kw.pop("symbol", spec()),
        price=D("2650"),
        expected_margin_per_min_lot=em,
        **kw,
    )


# ------------------------------------------------------------------ step arithmetic


@pytest.mark.parametrize(
    ("lots", "step", "expected"),
    [("0.129", "0.01", "0.12"), ("0.12", "0.01", "0.12"), ("0.009", "0.01", "0"), ("7", "2", "6")],
)
def test_floor_to_step_rounds_down(lots: str, step: str, expected: str) -> None:
    assert floor_to_step(D(lots), D(step)) == D(expected)


def test_steps_floor_and_ceil_are_exact() -> None:
    assert steps_floor(D("0.3"), D("0.1")) == 3
    assert steps_ceil(D("0.3"), D("0.1")) == 3
    assert steps_ceil(D("0.31"), D("0.1")) == 4
    assert steps_floor(D("-1"), D("0.1")) == 0
    with pytest.raises(ValueError, match="step"):
        steps_floor(D(1), D(0))


def test_max_steps_where_binary_search() -> None:
    assert max_steps_where(lambda n: n <= 37, 100) == 37
    assert max_steps_where(lambda n: True, 100) == 100
    assert max_steps_where(lambda n: n == 0, 100) == 0
    assert max_steps_where(lambda n: True, 0) == 0


# ------------------------------------------------------------------ Mode A


def test_margin_budget_is_equity_times_margin_usage() -> None:
    assert margin_budget(D("125"), D("0.90")) == D("112.50")
    assert margin_budget(D("-5"), D("0.90")) == 0


def test_mode_a_first_entry_uses_tranche_1() -> None:
    r = full()
    # budget 112.50, tranche 1 = 60% = 67.50; 67.50 / 5.30 = 12.7 min lots -> 0.12 lots
    assert r.ok
    assert r.tranche_index == 0
    assert r.margin_cap == D("67.50")
    assert r.lots == D("0.12")
    assert "tranche 1/3 (60%)" in r.reason


def test_mode_a_volume_formula_matches_brief() -> None:
    # volume = floor_to_step(tranche_margin / expected_margin_per_min_lot) x min_lot
    r = full(em=D("1.00"))
    assert r.lots == D("0.67")  # floor(67.50 / 1.00) x 0.01


def test_mode_a_budget_recomputed_from_current_equity_compounds() -> None:
    assert full(equity="250").lots == D("0.25")  # 135 / 5.30 = 25.5 min lots
    assert full(equity="62.5").lots == D("0.06")  # 33.75 / 5.30 = 6.4 min lots


def test_mode_a_second_and_third_entries_use_tranches_2_and_3() -> None:
    r2 = full(margin_used="67.31", n_open=1)
    assert r2.tranche_index == 1
    assert r2.margin_cap == D("28.125")  # 112.5 x 0.25
    r3 = full(margin_used="95.0", n_open=2)
    assert r3.tranche_index == 2
    assert r3.margin_cap == D("16.875")  # 112.5 x 0.15 < remaining 17.50


def test_mode_a_total_margin_never_exceeds_budget() -> None:
    # Remaining budget (112.5 - 100 = 12.5) is below tranche 2 (28.125): capped.
    r = full(margin_used="100", n_open=1)
    assert r.margin_cap == D("12.5")
    assert r.lots / D("0.01") * EM_MIN <= D("12.5")


def test_mode_a_budget_exhausted_skips() -> None:
    r = full(margin_used="112.50", n_open=1)
    assert not r.ok
    assert r.reason.startswith("skip: margin budget exhausted")


def test_mode_a_all_tranches_used_skips() -> None:
    r = full(n_open=3)
    assert not r.ok
    assert r.reason == "skip: all 3 tranches in use (3 open positions)"


def test_mode_a_single_tranche_is_all_margin_on_one_order() -> None:
    one = cfg(sizing={"tranches": [D("1.0")]}).sizing
    r = full(sizing=one)
    assert r.margin_cap == D("112.50")
    assert r.lots == D("0.21")  # 112.5 / 5.30 = 21.2
    assert not full(sizing=one, n_open=1).ok  # no second tranche


def test_equity_below_min_lot_margin_skips() -> None:
    # tranche 1 margin = equity x 0.9 x 0.6; the min lot needs 5.30
    assert full(equity="10.00").lots == D("0.01")  # 5.40 >= 5.30
    r = full(equity="9.00")  # 4.86 < 5.30
    assert not r.ok
    assert r.reason.startswith("skip: margin for min lot 5.30 > tranche 1/3 (60%) margin 4.86")


def test_expected_margin_above_budget_skips() -> None:
    r = full(em=D("200"))  # broker says 0.01 lot needs 200 > tranche margin 67.50
    assert not r.ok
    assert "skip: margin for min lot 200.00 > tranche 1/3 (60%) margin 67.50" in r.reason


@pytest.mark.parametrize("em", [D("0"), D("-1")])
def test_invalid_expected_margin_skips(em: D) -> None:
    r = full(em=em)
    assert not r.ok
    assert "invalid expected margin" in r.reason


def test_non_positive_equity_skips() -> None:
    assert full(equity="0").reason == "skip: equity 0.00 <= 0"


def test_volume_capped_at_max_lots() -> None:
    r = full(equity="1000000", symbol=spec(max_lots=D("5")))
    assert r.lots == D("5")
    assert "capped at max volume" in r.reason


def test_volume_is_multiple_of_non_trivial_step() -> None:
    r = full(symbol=spec(min_lots=D("0.10"), step_lots=D("0.05")))
    assert r.lots == D("1.25")  # 67.50 / 5.30 x 0.10 = 1.273 lots -> floor to 0.05
    assert r.lots % D("0.05") == 0


# ------------------------------------------------------------------ margin estimate


def test_tier_leverage_is_conservative_and_monotone() -> None:
    assert tier_leverage(TIERS, D("1000")) == 500
    assert tier_leverage(TIERS, D("200000")) == 500
    assert tier_leverage(TIERS, D("200001")) == 200
    assert tier_leverage(TIERS, D("9e9")) == 100  # above the last tier: last tier applies


def test_margin_estimate_uses_lower_leverage_tier_for_large_notional() -> None:
    s = spec(leverage_tiers=TIERS)
    price = D("2650")
    em = D("5.30")  # 0.01 x 100 x 2650 / 500
    small = estimate_margin(D("0.5"), spec=s, price=price, expected_margin_per_min_lot=em)
    assert small == D("265")  # linear and tier agree inside the first tier
    big = estimate_margin(D("1"), spec=s, price=price, expected_margin_per_min_lot=em)
    # 265,000 notional is in the 1:200 tier -> 1325, linear would say 530
    assert big == D("1325")
    with_existing = estimate_margin(
        D("0.5"), spec=s, price=price, expected_margin_per_min_lot=em, existing_notional=D("150000")
    )
    assert with_existing == D("662.5")  # total exposure crosses into 1:200


def test_margin_estimate_never_below_broker_linear_figure() -> None:
    s = spec(leverage_tiers=TIERS)
    # broker figure 2x our tier estimate (e.g. account leverage cap): scale, never shrink
    m = estimate_margin(D("0.10"), spec=s, price=D("2650"), expected_margin_per_min_lot=D("10.60"))
    assert m == D("106")


# ------------------------------------------------------------------ add-on rule


def test_add_on_allowed_only_when_all_in_profit_and_sl_at_breakeven() -> None:
    good = position(1)
    assert add_on_allowed([good], require_all_in_profit=True, require_sl_at_breakeven=True)[0]
    losing = position(2, unrealized_pnl=D("-1"))
    ok, reason = add_on_allowed(
        [good, losing], require_all_in_profit=True, require_sl_at_breakeven=True
    )
    assert not ok
    assert "position 2 not in profit" in reason
    flat = position(3, unrealized_pnl=D("0"))
    assert not add_on_allowed([flat], require_all_in_profit=True, require_sl_at_breakeven=True)[0]
    below_be = position(4, sl=D("2647.99"))
    ok, reason = add_on_allowed(
        [below_be], require_all_in_profit=True, require_sl_at_breakeven=True
    )
    assert not ok
    assert "SL 2647.99 not at breakeven (entry 2648.00)" in reason


def test_first_entry_not_subject_to_add_on_rule() -> None:
    assert add_on_allowed([], require_all_in_profit=True, require_sl_at_breakeven=True)[0]


def test_sl_at_breakeven_or_better_both_sides() -> None:
    assert sl_at_breakeven_or_better(position(side=Side.BUY, entry_price=D(10), sl=D(10)))
    assert sl_at_breakeven_or_better(position(side=Side.BUY, entry_price=D(10), sl=D(11)))
    assert not sl_at_breakeven_or_better(position(side=Side.BUY, entry_price=D(10), sl=D(9)))
    assert sl_at_breakeven_or_better(position(side=Side.SELL, entry_price=D(10), sl=D(10)))
    assert sl_at_breakeven_or_better(position(side=Side.SELL, entry_price=D(10), sl=D(9)))
    assert not sl_at_breakeven_or_better(position(side=Side.SELL, entry_price=D(10), sl=D(11)))
    assert not sl_at_breakeven_or_better(position(sl=None))


# ------------------------------------------------------------------ Mode B


def ff(equity: str = "125", loss_per_lot: str = "247", **kw):  # type: ignore[no-untyped-def]
    per_lot = D(loss_per_lot)
    return size_fixed_fractional(
        equity=D(equity),
        margin_used=D(kw.pop("margin_used", "0")),
        cfg=kw.pop("sizing", mode_b().sizing),
        spec=kw.pop("symbol", spec()),
        price=D("2650"),
        loss_at_sl=kw.pop("loss_at_sl", lambda lots: per_lot * lots),
        expected_margin_per_min_lot=kw.pop("em", EM_MIN),
    )


def test_mode_b_risks_fraction_of_equity_at_sl() -> None:
    # 2% of 10,000 = 200; 200 / 247 per lot = 0.809 -> 0.80 lots
    r = ff(equity="10000")
    assert r.ok
    assert r.lots == D("0.80")
    assert r.tranche_index is None
    assert r.lots * D("247") <= D("200")


def test_mode_b_capped_by_max_effective_leverage() -> None:
    # tiny SL: risk allows a lot; leverage 100 x 10,000 = 1,000,000 notional = 3.77 lots
    r = ff(equity="10000", loss_per_lot="10", em=D("0.01"))
    assert r.lots == D("3.77")


def test_mode_b_capped_by_margin_budget() -> None:
    r = ff(equity="10000", loss_per_lot="10", em=D("100"))
    assert r.lots == D("0.90")  # 9000 budget / 100 per 0.01 lot


def test_mode_b_min_lot_exceeds_risk_skips() -> None:
    r = ff(equity="125")  # 0.01 lot loses 2.47 = 1.98% ... fits; make it tighter
    assert r.ok
    r = ff(equity="100")
    assert not r.ok
    assert r.reason == "skip: min lot risk 2.5% > risk_per_trade 2%"


def test_mode_b_risk_includes_minimum_commission() -> None:
    # price loss 2.40 per oz -> 2.40 per 0.01 lot; min commission 1.00 per side dominates
    s = spec(min_commission_per_side=D("1.00"))
    from engine.risk.checks import loss_at_sl

    loss = loss_at_sl(
        entry=D("2650"), sl=D("2648"), spec=s, spread=D("0.2"), slippage_buffer=D("0.2")
    )
    # 2% of 200 = 4.00; 0.01 lot loses 2.40 + 2 x 1.00 = 4.40 > 4 -> skip
    r = ff(equity="200", symbol=s, loss_at_sl=loss)
    assert not r.ok
    assert r.reason == "skip: min lot risk 2.2% > risk_per_trade 2%"
    # without the minimum the same trade fits (2.40 + 0.07 = 2.47)
    plain = loss_at_sl(
        entry=D("2650"), sl=D("2648"), spec=spec(), spread=D("0.2"), slippage_buffer=D("0.2")
    )
    assert ff(equity="200", loss_at_sl=plain).ok
