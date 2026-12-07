"""Market data contracts (CONTRACTS §1)."""

from __future__ import annotations

from typing import Self

from pydantic import Field, model_validator

from engine.contracts._base import Contract, Dec, TsNs


class Tick(Contract):
    ts_ns: TsNs  # broker/server timestamp
    recv_ts_ns: TsNs  # local receive timestamp
    bid: Dec
    ask: Dec

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.bid <= 0 or self.ask <= 0:
            raise ValueError("bid and ask must be positive")
        if self.ask < self.bid:
            raise ValueError("ask must be >= bid")
        return self

    @property
    def spread(self) -> Dec:
        return self.ask - self.bid

    @property
    def mid(self) -> Dec:
        return (self.ask + self.bid) / 2


class Bar(Contract):
    tf: str  # e.g. "5s", "15s", "1m"
    open_ts_ns: TsNs
    o: Dec
    h: Dec
    l: Dec  # noqa: E741  (name fixed by CONTRACTS)
    c: Dec
    n_ticks: int = Field(ge=0)
    spread_avg: Dec
    closed: bool


class LeverageTier(Contract):
    notional_upto: Dec  # USD notional up to which this leverage applies
    leverage: int = Field(gt=0)


class SessionInterval(Contract):
    """Weekly open interval, seconds from Sunday 00:00 UTC."""

    start_s: int = Field(ge=0, le=7 * 86400)
    end_s: int = Field(ge=0, le=7 * 86400)


class ClosedWindow(Contract):
    """An absolute UTC period when the symbol does not trade beyond the weekly schedule
    (holiday or early close, Open API ProtoOAHoliday), additive ADR-016."""

    name: str
    start_ns: TsNs
    end_ns: TsNs

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.end_ns <= self.start_ns:
            raise ValueError("end_ns must be after start_ns")
        return self


class SymbolSpec(Contract):
    """Read from the broker at runtime. Never hardcoded (BRIEF §12)."""

    symbol_id: int
    name: str
    digits: int = Field(ge=0)
    pip_position: int = Field(ge=0)
    contract_size: Dec  # units (oz) per 1.00 lot
    min_lots: Dec
    step_lots: Dec
    max_lots: Dec
    commission_per_lot_side: Dec  # USD per 1.00 lot per side
    # Additive (ADR-014): broker minimum commission per deal side, USD. None = no minimum.
    # Cost per side = max(commission_per_lot_side x lots, min_commission_per_side).
    min_commission_per_side: Dec | None = None
    leverage_tiers: list[LeverageTier]
    schedule: list[SessionInterval]
    # Additive (ADR-006): broker-specific FIX symbol id (tag 55), resolved at runtime via
    # SecurityList (35=x). May differ from the Open API ``symbol_id``.
    fix_symbol_id: int | None = None
    # Additive (ADR-016): holiday / early-close windows (absolute UTC). The risk filters treat
    # each like the weekly close: block entries before it and flatten per the weekend rule.
    holidays: list[ClosedWindow] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not (0 < self.min_lots <= self.max_lots):
            raise ValueError("require 0 < min_lots <= max_lots")
        if self.step_lots <= 0 or self.contract_size <= 0:
            raise ValueError("step_lots and contract_size must be positive")
        return self


class MarketState(Contract):
    last_tick: Tick | None
    spread: Dec
    stale: bool
    connected: bool
