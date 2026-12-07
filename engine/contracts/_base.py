"""Shared base types for every contract model.

Conventions (CONTRACTS §0):
- Money, prices and lots are ``Decimal``. Floats are rejected at the boundary so binary
  rounding can never leak into sizing or P&L. JSON carries them as strings.
- Timestamps are ``int`` UTC epoch nanoseconds.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def _reject_float(value: Any) -> Any:
    if isinstance(value, float):
        raise ValueError("floats are not allowed for Decimal fields; pass str, int or Decimal")
    return value


Dec = Annotated[Decimal, BeforeValidator(_reject_float), Field(allow_inf_nan=False)]
"""A finite Decimal that refuses Python floats."""

TsNs = Annotated[int, Field(ge=0)]
"""UTC epoch nanoseconds."""


class Contract(BaseModel):
    """Base for all contract models: immutable, no unknown fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1

    @property
    def opposite(self) -> Side:
        return Side.SELL if self is Side.BUY else Side.BUY


class OrderType(StrEnum):
    LIMIT = "LIMIT"
    MARKET = "MARKET"
    STOP = "STOP"


class ExecutionRoute(StrEnum):
    """Which transport carries order actions. Only OPENAPI is allowed (ADR-009)."""

    FIX = "fix"
    OPENAPI = "openapi"
