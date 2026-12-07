"""Cost, margin and latency models against hand-calculated values."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from backtest.cost_model import CostModel, LatencyModel, MarginModel
from engine.contracts import LeverageTier, Side
from tests.unit.backtest.conftest import synth_spec, tick


def cm(**kw: object) -> CostModel:
    base: dict[str, object] = {
        "contract_size": D(100),
        "commission_per_lot_side": D("3.5"),
        "slippage_points": D("0.05"),
    }
    base.update(kw)
    return CostModel(**base)  # type: ignore[arg-type]


class TestCommission:
    @pytest.mark.parametrize(
        ("lots", "per_side"),
        [
            ("1", "3.50"),  # 3.5 x 1
            ("0.10", "0.35"),  # 3.5 x 0.10
            ("0.01", "0.04"),  # 0.035 rounded UP to the cent
            ("0.03", "0.11"),  # 0.105 -> 0.11
            ("0.16", "0.56"),  # exact
        ],
    )
    def test_per_side_rounds_up_to_cents(self, lots: str, per_side: str) -> None:
        assert cm().commission(D(lots)) == D(per_side)

    def test_round_trip_is_two_sides(self) -> None:
        assert cm().round_trip_commission(D("0.03")) == D("0.22")

    @pytest.mark.parametrize(
        ("minimum", "lots", "per_side"),
        [
            ("0.10", "0.01", "0.10"),  # max(0.035, 0.10) = 0.10
            ("0.10", "0.03", "0.11"),  # max(0.105, 0.10) = 0.105 -> 0.11
            ("0.10", "0.10", "0.35"),  # rate dominates
            ("0.355", "0.10", "0.36"),  # max(0.35, 0.355) = 0.355 -> rounded up 0.36
        ],
    )
    def test_minimum_per_side(self, minimum: str, lots: str, per_side: str) -> None:
        c = cm(min_commission_per_side=D(minimum))
        assert c.commission(D(lots)) == D(per_side)
        assert c.round_trip_commission(D(lots)) == 2 * D(per_side)

    def test_minimum_from_spec_and_ignored_when_frictionless(self) -> None:
        spec = synth_spec().model_copy(update={"min_commission_per_side": D("0.25")})
        assert CostModel.from_spec(spec, slippage_points=D(0)).commission(D("0.01")) == D("0.25")
        free = CostModel.from_spec(spec, slippage_points=D(0), frictionless=True)
        assert free.commission(D("0.01")) == 0

    def test_from_spec_uses_spec_commission(self) -> None:
        c = CostModel.from_spec(synth_spec(commission="7"), slippage_points=D(0))
        assert c.commission(D("0.10")) == D("0.70")


class TestPrices:
    def test_executable_buy_at_ask_sell_at_bid(self) -> None:
        t = tick(0, "2000.00", "2000.20")
        assert cm().executable_price(t, Side.BUY) == D("2000.20")
        assert cm().executable_price(t, Side.SELL) == D("2000.00")

    def test_mark_price_is_closing_side(self) -> None:
        t = tick(0, "2000.00", "2000.20")
        assert cm().mark_price(t, Side.BUY) == D("2000.00")  # a long closes by selling
        assert cm().mark_price(t, Side.SELL) == D("2000.20")

    def test_slippage_is_adverse(self) -> None:
        assert cm().slip(D("2000.00"), Side.BUY) == D("2000.05")
        assert cm().slip(D("2000.00"), Side.SELL) == D("1999.95")

    def test_pnl(self) -> None:
        # 1.50 USD/oz x 0.10 lot x 100 oz = 15.00
        assert cm().pnl(Side.BUY, D("0.10"), D("2000.00"), D("2001.50")) == D("15.00")
        assert cm().pnl(Side.SELL, D("0.10"), D("2000.00"), D("2001.50")) == D("-15.00")

    def test_round_trip_cost_hurdle(self) -> None:
        # spread 0.20 + 2 x 0.05 slippage = 0.30 USD/oz x 10 oz = 3.00; + 2 x 0.35 = 3.70
        t = tick(0, "2000.00", "2000.20")
        assert cm().round_trip_cost_at(t, D("0.10")) == D("3.70")

    def test_frictionless_uses_mid_and_no_costs(self) -> None:
        c = cm(frictionless=True)
        t = tick(0, "2000.00", "2000.20")
        assert c.executable_price(t, Side.BUY) == D("2000.10")
        assert c.executable_price(t, Side.SELL) == D("2000.10")
        assert c.commission(D(1)) == 0
        assert c.slip(D("2000.10"), Side.BUY) == D("2000.10")
        assert c.round_trip_cost_at(t, D(1)) == 0


class TestMargin:
    def test_single_tier(self) -> None:
        m = MarginModel.from_spec(synth_spec(leverage=500))
        # 0.01 lot x 100 oz x 2000 = 2000 notional / 500 = 4.00
        assert m.margin(D("0.01"), D("2000")) == D("4")

    def test_progressive_tiers(self) -> None:
        m = MarginModel(
            contract_size=D(100),
            tiers=(
                LeverageTier(notional_upto=D(10_000), leverage=500),
                LeverageTier(notional_upto=D(1_000_000), leverage=100),
            ),
        )
        # 15000 notional: 10000/500 + 5000/100 = 20 + 50 = 70
        assert m.margin_for_notional(D(15_000)) == D(70)
        # adding 0.05 lot @ 1000 (= 5000 notional) on top of 10000 existing is all tier 2
        assert m.incremental_margin(D(10_000), D("0.05"), D(1000)) == D(50)

    def test_last_tier_applies_above_its_cap(self) -> None:
        m = MarginModel(
            contract_size=D(1), tiers=(LeverageTier(notional_upto=D(100), leverage=10),)
        )
        assert m.margin_for_notional(D(1000)) == D(100)


class TestLatency:
    def test_fixed(self) -> None:
        assert LatencyModel(200).arrival_ns(1_000) == 1_000 + 200_000_000

    def test_jitter_is_bounded_seeded_and_only_adds(self) -> None:
        a = [LatencyModel(200, 50, seed=7).arrival_ns(0) for _ in range(3)]
        assert len(set(a)) == 1  # same seed -> same first draw
        lm = LatencyModel(200, 50, seed=7)
        draws = [lm.arrival_ns(0) for _ in range(500)]
        assert all(200_000_000 <= d <= 250_000_000 for d in draws)
        assert len(set(draws)) > 1
