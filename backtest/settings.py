"""Backtest settings (owner: quant-research).

Every simulator knob in ``config/default.yaml`` (``backtest.*``, ADR-014) is a required
field here, with no code default, so the YAML is the single source of truth. Build settings
with ``BacktestSettings.from_config(cfg.engine.backtest, ...)``. The configured values are the
*conservative* option for each choice, as documented below. Commission is never a setting
here: it comes from the ``SymbolSpec`` (broker-sourced live, an explicit fixture in research
and tests).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from engine.config import BacktestConfig


class TpFillRule(StrEnum):
    """How a triggered take-profit is filled."""

    WORSE_OF_NEXT_TICK = "worse_of_next_tick"
    """Default (conservative, per BRIEF §7 / task T1.12): the TP triggers only when price
    trades *through* it, and fills at the worst of the TP price, the triggering tick and the
    next tick."""
    LIMIT_PRICE = "limit_price"
    """Fill at exactly the TP price once price trades through it (a resting limit order).
    Less conservative; for sensitivity analysis only."""


class MarketableLimitRule(StrEnum):
    """What the broker does with a LIMIT entry that is already marketable on arrival
    (buy limit at or above the ask, sell limit at or below the bid). UNVERIFIED on cTrader."""

    REJECT = "reject"
    FILL_AT_MARKET = "fill_at_market"


class MarketSlTpMode(StrEnum):
    """How SL/TP attach to MARKET entries.

    The Open API takes only *relative* SL/TP on market orders. The gateway converts the
    absolute SL/TP to distances from its latest quote on the order's side at send time (the
    signal tick in replay) and the broker re-anchors them on the actual fill price
    (RELATIVE, default; confirmed by broker-connectivity). An order whose SL/TP is on the
    wrong side of that quote is refused locally and never sent. ABSOLUTE keeps the signal's
    prices, which can be crossed already at fill time after latency and slippage."""

    RELATIVE = "relative"
    ABSOLUTE = "absolute"


@dataclass(frozen=True, slots=True)
class BacktestSettings:
    initial_capital: Decimal
    latency_ms: int
    """Server timestamp of the tick that triggered a decision -> order arrival at the broker.
    Covers the market-data leg plus the order leg, i.e. about one full round trip
    (measured Open API RTT p50/p99 = 189/198 ms, connectivity findings §3)."""
    slippage_points: Decimal
    """USD per oz added against us on market-type fills: MARKET orders, stop entries, SL
    exits, risk/kill closes and broker stop-outs. Not applied to limit fills or TP."""
    latency_jitter_ms: int
    """Extra uniform [0, jitter] ms added to every order's latency (seeded). Only adds delay."""
    limit_through_points: Decimal | None
    """How far price must trade *through* a limit (entry or TP) for a fill. None = one price
    step (10^-digits), i.e. strictly through. Touching the price never fills."""
    tp_fill: TpFillRule
    marketable_limit: MarketableLimitRule
    market_sltp: MarketSlTpMode
    broker_stop_out_pct: Decimal
    """Simulated broker Smart Stop Out level (BRIEF §3: 50% margin level). Modelled as
    closing the worst position at market until the level recovers; the risk engine's own
    margin guard is expected to act long before this."""
    commission_rounding: Decimal = Decimal("0.01")
    """Commission per side is rounded UP to this (account money digits; conservative)."""
    timeframes: tuple[str, ...] = ("5s", "15s", "1m")
    equity_sample_s: int = 60
    seed: int = 0
    frictionless: bool = False
    """RESEARCH ONLY, never reported alone: trade at mid with zero commission and slippage.
    Used to show what an edge looks like *before* costs, next to the after-cost result."""

    def __post_init__(self) -> None:
        if self.initial_capital <= 0:
            raise ValueError("initial_capital must be positive")
        if self.latency_ms < 0 or self.latency_jitter_ms < 0:
            raise ValueError("latency must be >= 0")
        if self.slippage_points < 0:
            raise ValueError("slippage_points must be >= 0")
        if self.limit_through_points is not None and self.limit_through_points <= 0:
            raise ValueError("limit_through_points must be positive (touching never fills)")
        if self.equity_sample_s <= 0:
            raise ValueError("equity_sample_s must be positive")
        if not self.timeframes:
            raise ValueError("at least one timeframe is required")

    @classmethod
    def from_config(
        cls,
        cfg: BacktestConfig,
        *,
        initial_capital: Decimal,
        timeframes: tuple[str, ...] | None = None,
        **overrides: object,
    ) -> BacktestSettings:
        """Settings from ``config/default.yaml`` (``AppConfig.engine.backtest``). ``overrides``
        replace individual fields (research sensitivity runs, tests)."""
        kwargs: dict[str, object] = {
            "initial_capital": initial_capital,
            "latency_ms": cfg.latency_ms,
            "slippage_points": cfg.slippage_points,
            "latency_jitter_ms": cfg.latency_jitter_ms,
            "limit_through_points": cfg.limit_through_points,
            "tp_fill": TpFillRule(cfg.tp_fill),
            "marketable_limit": MarketableLimitRule(cfg.marketable_limit),
            "market_sltp": MarketSlTpMode(cfg.market_sltp),
            "broker_stop_out_pct": cfg.broker_stop_out_pct,
        }
        if timeframes is not None:
            kwargs["timeframes"] = timeframes
        kwargs.update(overrides)
        return cls(**kwargs)  # type: ignore[arg-type]
