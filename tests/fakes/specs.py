"""Test-only symbol specs and fixed times (owner: qa-verifier).

These values are TEST FIXTURES, not broker facts. The engine reads the real spec from the
broker at runtime (BRIEF §12); nothing in ``engine/`` may import this module.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from engine.contracts import LeverageTier, SessionInterval, SymbolSpec

DAY_S = 86_400
HOUR_S = 3_600

# Wednesday 2026-12-09 12:00:00 UTC: mid-session, far from the daily break and the weekend.
WEDNESDAY_NOON_NS = int(dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.UTC).timestamp()) * 10**9


def weekday_schedule(break_start_hour: int = 22, break_end_hour: int = 23) -> list[SessionInterval]:
    """Weekly open intervals, seconds from Sunday 00:00 UTC: Sun 23:00 -> Fri 22:00 with a
    daily break from ``break_start_hour`` to ``break_end_hour`` UTC (default 22:00-23:00)."""
    out: list[SessionInterval] = []
    for day in range(5):  # Sunday evening .. Thursday evening opens
        start = day * DAY_S + break_end_hour * HOUR_S
        end = (day + 1) * DAY_S + break_start_hour * HOUR_S
        out.append(SessionInterval(start_s=start, end_s=end))
    return out


def xauusd_spec(
    *,
    leverage: int = 100,
    tiers: list[LeverageTier] | None = None,
    contract_size: Decimal = Decimal(100),
    min_lots: Decimal = Decimal("0.01"),
    step_lots: Decimal = Decimal("0.01"),
    max_lots: Decimal = Decimal(50),
    commission_per_lot_side: Decimal = Decimal("3.50"),
    min_commission_per_side: Decimal | None = None,
    digits: int = 2,
) -> SymbolSpec:
    """An XAUUSD-like spec for tests. A single leverage tier unless ``tiers`` is given."""
    return SymbolSpec(
        symbol_id=41,
        name="XAUUSD",
        digits=digits,
        pip_position=1,
        contract_size=contract_size,
        min_lots=min_lots,
        step_lots=step_lots,
        max_lots=max_lots,
        commission_per_lot_side=commission_per_lot_side,
        min_commission_per_side=min_commission_per_side,
        leverage_tiers=tiers
        if tiers is not None
        else [LeverageTier(notional_upto=Decimal(10) ** 12, leverage=leverage)],
        schedule=weekday_schedule(),
    )
