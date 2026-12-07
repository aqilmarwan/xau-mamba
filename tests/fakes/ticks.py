"""Deterministic synthetic XAUUSD ticks for tests (owner: qa-verifier).

``synthetic_ticks(seed=...)`` always returns the same sequence for the same arguments, so it
can drive replay/determinism tests. Prices are Decimals quantised to ``digits``.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal

from engine.contracts import Tick
from tests.fakes.specs import WEDNESDAY_NOON_NS


@dataclass(frozen=True)
class TickPath:
    """A tick as (dt_ms since previous tick, bid, ask). Feed it to ``FakeBroker.tick``."""

    dt_ms: int
    bid: Decimal
    ask: Decimal


def synthetic_path(
    *,
    seed: int,
    n: int,
    start_mid: Decimal = Decimal("2650.00"),
    spread: Decimal = Decimal("0.20"),
    max_step_points: int = 30,
    digits: int = 2,
    dt_ms_range: tuple[int, int] = (50, 500),
    drift_points: int = 0,
    spread_jitter_points: int = 0,
) -> list[TickPath]:
    """A seeded random walk of the mid in whole points (10**-digits), with a fixed spread
    (plus optional seeded jitter) and seeded inter-tick gaps."""
    rng = random.Random(seed)
    point = Decimal(1).scaleb(-digits)
    mid = start_mid
    out: list[TickPath] = []
    for _ in range(n):
        mid += (rng.randint(-max_step_points, max_step_points) + drift_points) * point
        sp = spread + rng.randint(0, spread_jitter_points) * point
        bid = (mid - sp / 2).quantize(point)
        ask = bid + sp
        if bid <= 0:
            raise ValueError("random walk went non-positive; lower max_step_points")
        out.append(TickPath(dt_ms=rng.randint(*dt_ms_range), bid=bid, ask=ask))
    return out


def synthetic_ticks(
    *, seed: int, n: int, start_ns: int = WEDNESDAY_NOON_NS, **kwargs: object
) -> list[Tick]:
    """``synthetic_path`` materialised as ``Tick`` objects with absolute timestamps
    (``recv_ts_ns == ts_ns``)."""
    ticks: list[Tick] = []
    ts = start_ns
    for step in synthetic_path(seed=seed, n=n, **kwargs):  # type: ignore[arg-type]
        ts += step.dt_ms * 1_000_000
        ticks.append(Tick(ts_ns=ts, recv_ts_ns=ts, bid=step.bid, ask=step.ask))
    return ticks


def ramp(
    start_bid: Decimal,
    end_bid: Decimal,
    steps: int,
    *,
    spread: Decimal = Decimal("0.20"),
    dt_ms: int = 100,
    digits: int = 2,
) -> Iterator[TickPath]:
    """A straight line of ``steps`` ticks from ``start_bid`` to ``end_bid`` (inclusive)."""
    point = Decimal(1).scaleb(-digits)
    for i in range(1, steps + 1):
        bid = (start_bid + (end_bid - start_bid) * i / steps).quantize(point)
        yield TickPath(dt_ms=dt_ms, bid=bid, ask=bid + spread)
