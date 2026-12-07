"""Backtest settings come from config/default.yaml (ADR-014)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from backtest.settings import BacktestSettings, MarketableLimitRule, MarketSlTpMode, TpFillRule
from engine.config import load_config


def from_yaml(**overrides: object) -> BacktestSettings:
    return BacktestSettings.from_config(
        load_config().engine.backtest, initial_capital=D(125), **overrides
    )


def test_yaml_defaults_equal_previous_code_defaults() -> None:
    s = from_yaml()
    assert s.latency_ms == 200
    assert s.slippage_points == D("0.05")
    assert s.latency_jitter_ms == 0
    assert s.limit_through_points is None  # one price step
    assert s.tp_fill is TpFillRule.WORSE_OF_NEXT_TICK
    assert s.marketable_limit is MarketableLimitRule.REJECT
    assert s.market_sltp is MarketSlTpMode.RELATIVE
    assert s.broker_stop_out_pct == D(50)


def test_enum_values_match_config_literals() -> None:
    cfg = load_config().engine.backtest
    for name, enum in (
        ("tp_fill", TpFillRule),
        ("marketable_limit", MarketableLimitRule),
        ("market_sltp", MarketSlTpMode),
    ):
        literal = type(cfg).model_fields[name].annotation
        assert set(literal.__args__) == {e.value for e in enum}  # type: ignore[union-attr]


def test_overrides_and_timeframes() -> None:
    s = from_yaml(tp_fill=TpFillRule.LIMIT_PRICE, seed=7, timeframes=("1m",))
    assert s.tp_fill is TpFillRule.LIMIT_PRICE
    assert s.seed == 7
    assert s.timeframes == ("1m",)


@pytest.mark.parametrize(
    "bad",
    [
        {"initial_capital": D(0)},
        {"latency_ms": -1},
        {"slippage_points": D(-1)},
        {"limit_through_points": D(0)},
        {"timeframes": ()},
    ],
)
def test_validation(bad: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"\w"):
        replace(from_yaml(), **bad)
