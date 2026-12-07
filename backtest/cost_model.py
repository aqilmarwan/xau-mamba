"""Trading cost, margin and latency models (owner: quant-research).

Every price, money and lot value is a ``Decimal``. Units:
- prices and ``slippage_points``: USD per oz (quote currency = account currency = USD;
  a non-USD account would need a conversion that is not modelled)
- ``contract_size``: oz per 1.00 lot (from ``SymbolSpec``)
- commission: USD per 1.00 lot per side, with an optional minimum per deal side (both from
  ``SymbolSpec``, never hardcoded). Per side = max(rate x lots, minimum), rounded UP to cents.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_UP, Decimal

import numpy as np

from engine.contracts import LeverageTier, Side, SymbolSpec, Tick


@dataclass(frozen=True, slots=True)
class CostModel:
    contract_size: Decimal
    commission_per_lot_side: Decimal
    slippage_points: Decimal
    commission_rounding: Decimal = Decimal("0.01")
    frictionless: bool = False
    """Research-only: mid prices, zero commission and zero slippage (PRE-COST reference)."""
    min_commission_per_side: Decimal | None = None
    """Broker minimum commission per deal side, USD (ADR-014). None = no minimum."""

    @classmethod
    def from_spec(
        cls,
        spec: SymbolSpec,
        *,
        slippage_points: Decimal,
        commission_rounding: Decimal = Decimal("0.01"),
        frictionless: bool = False,
    ) -> CostModel:
        return cls(
            contract_size=spec.contract_size,
            commission_per_lot_side=spec.commission_per_lot_side,
            slippage_points=slippage_points,
            commission_rounding=commission_rounding,
            frictionless=frictionless,
            min_commission_per_side=spec.min_commission_per_side,
        )

    def commission(self, lots: Decimal) -> Decimal:
        """Commission for ONE side of ``lots``: max(rate x lots, minimum per side), rounded
        up to ``commission_rounding``."""
        if self.frictionless:
            return Decimal(0)
        raw = self.commission_per_lot_side * lots
        if self.min_commission_per_side is not None:
            raw = max(raw, self.min_commission_per_side)
        return raw.quantize(self.commission_rounding, rounding=ROUND_UP)

    def round_trip_commission(self, lots: Decimal) -> Decimal:
        return 2 * self.commission(lots)

    def executable_price(self, tick: Tick, side: Side) -> Decimal:
        """Price at which ``side`` trades on ``tick`` before slippage: BUY at the ask,
        SELL at the bid (mid when frictionless)."""
        if self.frictionless:
            return tick.mid
        return tick.ask if side is Side.BUY else tick.bid

    def mark_price(self, tick: Tick, position_side: Side) -> Decimal:
        """Price an open position is marked at: the price that would close it."""
        return self.executable_price(tick, position_side.opposite)

    def slip(self, price: Decimal, side: Side) -> Decimal:
        """Apply market-type slippage against ``side`` (buys pay more, sells get less)."""
        if self.frictionless:
            return price
        return price + side.sign * self.slippage_points

    @property
    def slippage(self) -> Decimal:
        return Decimal(0) if self.frictionless else self.slippage_points

    def pnl(self, side: Side, lots: Decimal, entry: Decimal, exit_: Decimal) -> Decimal:
        """Gross P&L in USD (spread and slippage are inside entry/exit; commission is not)."""
        return (exit_ - entry) * side.sign * lots * self.contract_size

    def round_trip_cost_at(self, tick: Tick, lots: Decimal) -> Decimal:
        """Cost of opening and immediately closing ``lots`` on ``tick``: full spread plus two
        sides of slippage plus round-trip commission. Useful as the hurdle a trade must clear."""
        if self.frictionless:
            return Decimal(0)
        per_oz = tick.spread + 2 * self.slippage_points
        return per_oz * lots * self.contract_size + self.round_trip_commission(lots)


@dataclass(frozen=True, slots=True)
class MarginModel:
    """Local estimate of the broker's margin requirement from dynamic leverage tiers.

    Live, the engine asks the broker (``ProtoOAExpectedMarginReq``); this model stands in for it
    offline. Tiers are applied progressively to the total notional on one side: the part of
    the notional up to the first ``notional_upto`` uses the first tier's leverage, and so on;
    the last tier applies to everything above. UNVERIFIED against the broker until the Open
    API app is active (connectivity findings §5).
    """

    contract_size: Decimal
    tiers: tuple[LeverageTier, ...]

    @classmethod
    def from_spec(cls, spec: SymbolSpec) -> MarginModel:
        if not spec.leverage_tiers:
            raise ValueError("SymbolSpec has no leverage tiers")
        tiers = tuple(sorted(spec.leverage_tiers, key=lambda t: t.notional_upto))
        return cls(contract_size=spec.contract_size, tiers=tiers)

    def margin_for_notional(self, notional: Decimal) -> Decimal:
        if notional < 0:
            raise ValueError("notional must be >= 0")
        margin = Decimal(0)
        lower = Decimal(0)
        remaining = notional
        for i, tier in enumerate(self.tiers):
            last = i == len(self.tiers) - 1
            width = remaining if last else max(Decimal(0), tier.notional_upto - lower)
            part = min(remaining, width)
            margin += part / tier.leverage
            remaining -= part
            lower = tier.notional_upto
            if remaining <= 0:
                break
        return margin

    def notional(self, lots: Decimal, price: Decimal) -> Decimal:
        return lots * self.contract_size * price

    def margin(self, lots: Decimal, price: Decimal) -> Decimal:
        return self.margin_for_notional(self.notional(lots, price))

    def incremental_margin(
        self, existing_notional: Decimal, lots: Decimal, price: Decimal
    ) -> Decimal:
        """Extra margin for adding ``lots`` at ``price`` to a side with ``existing_notional``."""
        before = self.margin_for_notional(existing_notional)
        after = self.margin_for_notional(existing_notional + self.notional(lots, price))
        return after - before


class LatencyModel:
    """Order arrival time = decision tick's server timestamp + latency (+ seeded jitter).

    ``latency_ms`` covers market data reaching us and the order reaching the broker. Jitter is
    uniform in [0, jitter_ms] and only ever adds delay. Seeded, so runs are reproducible.
    """

    def __init__(self, latency_ms: int, jitter_ms: int = 0, seed: int = 0) -> None:
        if latency_ms < 0 or jitter_ms < 0:
            raise ValueError("latency must be >= 0")
        self.latency_ns = latency_ms * 1_000_000
        self.jitter_ns = jitter_ms * 1_000_000
        self._rng = np.random.default_rng(seed)

    def arrival_ns(self, decision_ts_ns: int) -> int:
        extra = int(self._rng.integers(0, self.jitter_ns + 1)) if self.jitter_ns else 0
        return decision_ts_ns + self.latency_ns + extra
