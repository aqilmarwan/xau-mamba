"""Open API wire encodings <-> engine Decimals. The ONLY place scaled integers are handled
(CONTRACTS §0). Encodings verified against the official docs (findings §4):

- Spot / trendbar / tick / relative SL-TP prices: integers in 1e-5 price units.
- Volumes (order volume, lotSize, min/step/max volume): integers in cents of a unit
  (``1000`` = 10.00 units). Lots = volume / lotSize.
- Money: integers scaled by ``10**moneyDigits`` (sent with each response).
- Absolute prices in orders/positions (limitPrice, stopLoss, executionPrice, ...): doubles.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal
from typing import Final

PRICE_SCALE: Final = Decimal(100_000)
MS_NS: Final = 1_000_000


class EncodingError(ValueError):
    """A value cannot be represented exactly on the wire (e.g. lots not on the volume step)."""


def quantum(digits: int) -> Decimal:
    return Decimal(1).scaleb(-digits)


def price_from_points(points: int, digits: int) -> Decimal:
    """1e-5 integer price -> Decimal rounded to the symbol's digits."""
    return (Decimal(points) / PRICE_SCALE).quantize(quantum(digits), ROUND_HALF_EVEN)


def price_from_double(value: float, digits: int) -> Decimal:
    """Wire double -> Decimal via its shortest repr, rounded to the symbol's digits."""
    return Decimal(repr(value)).quantize(quantum(digits), ROUND_HALF_EVEN)


def price_to_double(price: Decimal, digits: int) -> float:
    """Decimal -> wire double. Refuses prices finer than the symbol's tick."""
    q = price.quantize(quantum(digits), ROUND_HALF_EVEN)
    if q != price:
        raise EncodingError(f"price {price} has more than {digits} decimals")
    return float(q)


def distance_to_points(distance: Decimal) -> int:
    """Absolute price distance -> 1e-5 integer (relative SL/TP). Must be exact and > 0."""
    if distance <= 0:
        raise EncodingError(f"relative distance must be positive, got {distance}")
    points = distance * PRICE_SCALE
    if points != points.to_integral_value():
        raise EncodingError(f"distance {distance} is finer than 1e-5")
    return int(points)


def lots_from_volume(volume: int, lot_size: int) -> Decimal:
    if lot_size <= 0:
        raise EncodingError("lotSize must be positive")
    return Decimal(volume) / Decimal(lot_size)


def volume_from_lots(lots: Decimal, lot_size: int, step_volume: int | None = None) -> int:
    """Lots -> volume in cents of units. Exact, positive and on the step, or it raises
    (never silently rounds an order size)."""
    if lots <= 0:
        raise EncodingError(f"lots must be positive, got {lots}")
    raw = lots * Decimal(lot_size)
    if raw != raw.to_integral_value():
        raise EncodingError(f"{lots} lots is not a whole volume unit (lotSize={lot_size})")
    volume = int(raw)
    if step_volume and volume % step_volume:
        raise EncodingError(f"{lots} lots is not a multiple of the volume step")
    return volume


def money(value: int, money_digits: int) -> Decimal:
    return Decimal(value).scaleb(-money_digits)


def ms_to_ns(ms: int) -> int:
    return ms * MS_NS


def ns_to_ms(ns: int) -> int:
    return ns // MS_NS
