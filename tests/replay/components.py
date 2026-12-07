"""In-test strategy and risk stub for the replay harness (owner: qa-verifier).

``TickMomentum`` is a trivial deterministic strategy (not a trading idea) used until
quant-research's strategies exist. ``FixedLotRisk`` is a minimal RiskEngine stub so the
harness can be tested independently of ``engine/risk``; the real engine is exercised too.
"""

from __future__ import annotations

import itertools
from collections import deque
from collections.abc import Sequence
from decimal import Decimal

from engine.contracts import (
    AccountState,
    Bar,
    ClosedTrade,
    MarketState,
    OrderType,
    Position,
    RiskAction,
    RiskDecision,
    RiskEvent,
    Side,
    Signal,
    SymbolSpec,
    Tick,
    WorkingOrder,
)


class TickMomentum:
    """BUY after ``n`` strictly rising mids, SELL after ``n`` strictly falling ones.
    Alternates MARKET and LIMIT entries (LIMIT 0.30 inside the mid, short TTL), with fixed
    SL/TP distances and a gap of ``gap`` ticks between signals."""

    def __init__(self, strategy_id: str = "tick_momentum", n: int = 4, gap: int = 15) -> None:
        self.strategy_id = strategy_id
        self._n = n
        self._gap = gap
        self._mids: deque[Decimal] = deque(maxlen=n + 1)
        self._since = gap
        self._count = 0

    def warmup(self, bars: Sequence[Bar]) -> None:
        return None

    def on_bar(self, bar: Bar) -> Signal | None:
        return None

    def on_tick(self, tick: Tick) -> Signal | None:
        self._mids.append(tick.mid)
        self._since += 1
        if len(self._mids) <= self._n or self._since < self._gap:
            return None
        m = list(self._mids)
        rising = all(b > a for a, b in itertools.pairwise(m))
        falling = all(b < a for a, b in itertools.pairwise(m))
        if not (rising or falling):
            return None
        side = Side.BUY if rising else Side.SELL
        sign = side.sign
        self._since = 0
        self._count += 1
        limit = self._count % 2 == 0
        entry = (tick.mid - sign * Decimal("0.30")) if limit else (tick.ask if rising else tick.bid)
        entry = entry.quantize(Decimal("0.01"))
        return Signal(
            strategy_id=self.strategy_id,
            ts_ns=tick.ts_ns,
            side=side,
            order_type=OrderType.LIMIT if limit else OrderType.MARKET,
            limit_price=entry if limit else None,
            sl=entry - sign * Decimal("3.00"),
            tp=entry + sign * Decimal("3.00"),
            ttl_ms=5_000,
            confidence=0.5,
            reason=f"{self._n} {'rising' if rising else 'falling'} mids",
        )


class FixedLotRisk:
    """Approves the minimum lot when nothing conflicts; never emits limits."""

    def evaluate(
        self,
        signal: Signal,
        account: AccountState,
        positions: Sequence[Position],
        spec: SymbolSpec,
        market: MarketState,
        expected_margin_per_min_lot: Decimal,
        now_ns: int,
        *,
        working_orders: Sequence[WorkingOrder] = (),
    ) -> RiskDecision:
        checks = {
            "same_direction": all(p.side is signal.side for p in positions),
            "max_positions": len(positions) < 3,
            "no_working_entry": not working_orders,
            "free_margin": account.free_margin > expected_margin_per_min_lot,
        }
        ok = all(checks.values())
        return RiskDecision(
            approved=ok,
            lots=spec.min_lots if ok else Decimal(0),
            tranche_index=len(positions) if ok else None,
            sl=signal.sl,
            tp=signal.tp,
            reasons=[k for k, v in checks.items() if not v],
            checks=checks,
        )

    def check_limits(
        self,
        account: AccountState,
        closed_trades_today: Sequence[ClosedTrade],
        positions: Sequence[Position],
        market: MarketState,
        now_ns: int,
        *,
        working_orders: Sequence[WorkingOrder] = (),
    ) -> tuple[list[RiskEvent], list[RiskAction]]:
        return [], []
