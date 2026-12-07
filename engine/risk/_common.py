"""Small shared helpers for the risk modules: time units, step arithmetic, formatting and
the internal ``CheckResult`` record.

Everything here is pure. ``CheckResult`` is an internal building block: the public result
is ``engine.contracts.RiskDecision`` (``checks`` maps each ``CheckResult.name`` to
``CheckResult.passed``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

NS_PER_S = 1_000_000_000
NS_PER_MIN = 60 * NS_PER_S
NS_PER_DAY = 86_400 * NS_PER_S
ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One named pre-trade check. ``reason`` is a human-readable log line."""

    name: str
    passed: bool
    reason: str


def steps_floor(value: Decimal, step: Decimal) -> int:
    """Largest integer ``n >= 0`` with ``n * step <= value``.

    The division result is re-verified with exact multiplication, so Decimal rounding of
    the quotient can never round a size *up* past ``value``.
    """
    if step <= 0:
        raise ValueError(f"step must be positive, got {step}")
    if value <= 0:
        return 0
    n = int((value / step).to_integral_value(rounding=ROUND_FLOOR))
    while n > 0 and n * step > value:
        n -= 1
    while (n + 1) * step <= value:
        n += 1
    return n


def steps_ceil(value: Decimal, step: Decimal) -> int:
    """Smallest integer ``n >= 0`` with ``n * step >= value``."""
    if step <= 0:
        raise ValueError(f"step must be positive, got {step}")
    if value <= 0:
        return 0
    n = int((value / step).to_integral_value(rounding=ROUND_CEILING))
    while n > 0 and (n - 1) * step >= value:
        n -= 1
    while n * step < value:
        n += 1
    return n


def max_steps_where(pred: Callable[[int], bool], hi: int) -> int:
    """Largest ``n`` in ``[0, hi]`` with ``pred(n)`` true, for a predicate that is true for
    small ``n`` and false from some point on (monotone). Returns 0 when no ``n >= 1``
    satisfies it. Only values for which ``pred`` returned True are ever returned (besides 0).
    """
    if hi <= 0:
        return 0
    if pred(hi):
        return hi
    lo, top = 0, hi  # pred(top) is False; lo is 0 or a verified True
    while top - lo > 1:
        mid = (lo + top) // 2
        if pred(mid):
            lo = mid
        else:
            top = mid
    return lo


def fmt_money(x: Decimal) -> str:
    return f"{x:.2f}"


def fmt_pct(fraction: Decimal) -> str:
    """0.312 -> '31.2', 0.20 -> '20'."""
    s = f"{fraction * HUNDRED:.1f}"
    return s[:-2] if s.endswith(".0") else s


def fmt_level(pct: Decimal) -> str:
    """A margin level already in percent: 85.04 -> '85.0', 70 -> '70'."""
    s = f"{pct:.1f}"
    return s[:-2] if s.endswith(".0") else s


def fmt_lots(lots: Decimal) -> str:
    """0.250 -> '0.25', 10 -> '10'."""
    if lots == 0:
        return "0"
    return f"{lots.normalize():f}"


_DAYS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")


def fmt_week_s(week_s: int) -> str:
    """Seconds from Sunday 00:00 UTC -> 'Fri 21:00'."""
    week_s %= 7 * 86_400
    day, rem = divmod(week_s, 86_400)
    hh, rem = divmod(rem, 3_600)
    mm = rem // 60
    return f"{_DAYS[day]} {hh:02d}:{mm:02d}"


def fmt_ts(ts_ns: int) -> str:
    """UTC epoch ns -> 'Mon 2026-12-07 21:00 UTC' (formatting only, no clock read)."""
    return datetime.fromtimestamp(ts_ns // NS_PER_S, tz=UTC).strftime("%a %Y-%m-%d %H:%M UTC")
