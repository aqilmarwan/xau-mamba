"""Conservative fill rules (owner: quant-research). Pure functions, no state.

Conventions:
- ``side`` is the side of the *order being filled* (a long's SL/TP is filled by a SELL).
- "Worse" for a BUY fill is a higher price; for a SELL fill a lower price.
- Prices compared against a tick are the executable ones (BUY at the ask, SELL at the bid),
  supplied by the caller so that the frictionless (mid) variant uses the same rules.

Rules (BRIEF §7, task T1.12):
1. LIMIT (entry or TP): fills only if price trades THROUGH the limit by at least
   ``through`` (> 0). Touching the price never fills. An entry limit fills at its price.
2. Stop-type orders (STOP entries, SL): trigger when the executable price touches or crosses
   the level; they fill at the WORST of the level, the triggering tick and the NEXT tick,
   then market-type slippage is applied by the caller.
3. TP: rule 1 decides the trigger; the fill uses rule 2's "worst of level, triggering tick and
   next tick" (default ``TpFillRule.WORSE_OF_NEXT_TICK``), with no slippage.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum

from engine.contracts import Side


class ExitReason(StrEnum):
    SL = "SL"
    TP = "TP"
    RISK_CLOSE = "RISK_CLOSE"  # CLOSE_POSITION / CLOSE_ALL from the risk engine
    KILL = "KILL"
    STOP_OUT = "STOP_OUT"  # simulated broker Smart Stop Out
    END_OF_DATA = "END_OF_DATA"


def worse(side: Side, *prices: Decimal) -> Decimal:
    """The worst of ``prices`` for an order on ``side``."""
    if not prices:
        raise ValueError("need at least one price")
    return max(prices) if side is Side.BUY else min(prices)


def limit_trades_through(side: Side, limit: Decimal, executable: Decimal, through: Decimal) -> bool:
    """True if a LIMIT order on ``side`` at ``limit`` is filled by a tick whose executable
    price for ``side`` is ``executable``: BUY needs ask <= limit - through, SELL needs
    bid >= limit + through."""
    if through <= 0:
        raise ValueError("through must be > 0: touching a limit never fills")
    if side is Side.BUY:
        return executable <= limit - through
    return executable >= limit + through


def limit_is_marketable(side: Side, limit: Decimal, executable: Decimal) -> bool:
    """True if a LIMIT on ``side`` is already on the wrong side of the market (it would
    execute immediately): BUY limit at or above the ask, SELL limit at or below the bid."""
    if side is Side.BUY:
        return executable <= limit
    return executable >= limit


def stop_triggered(side: Side, level: Decimal, executable: Decimal) -> bool:
    """True if a stop-type order on ``side`` at ``level`` triggers: a BUY stop when the ask
    reaches the level or above, a SELL stop when the bid reaches the level or below."""
    if side is Side.BUY:
        return executable >= level
    return executable <= level


def stop_fill_price(
    side: Side, level: Decimal, trigger_executable: Decimal, next_executable: Decimal | None
) -> Decimal:
    """Worst of the trigger level, the triggering tick and the next tick (if any) for an
    order on ``side``. Slippage is applied separately by the caller."""
    candidates = [level, trigger_executable]
    if next_executable is not None:
        candidates.append(next_executable)
    return worse(side, *candidates)


def protective_trigger(
    position_side: Side,
    sl: Decimal,
    tp: Decimal,
    close_executable: Decimal,
    through: Decimal,
) -> ExitReason | None:
    """Which protective order (if any) a tick triggers for an open position.

    ``close_executable`` is the price the closing side trades at (bid for a long, ask for a
    short). The SL triggers on touch; the TP only when price trades through it. A single
    tick cannot trigger both, because SL and TP sit on opposite sides of the market."""
    close_side = position_side.opposite
    if stop_triggered(close_side, sl, close_executable):
        return ExitReason.SL
    if limit_trades_through(close_side, tp, close_executable, through):
        return ExitReason.TP
    return None
