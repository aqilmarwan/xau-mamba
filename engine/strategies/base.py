"""Strategy plug-in helpers (owner: quant-research).

The ``Strategy`` protocol itself lives in ``engine.contracts`` (CONTRACTS §5) and is NOT
redefined here. This module gives plug-ins a small, optional base class plus pure price
helpers, so every strategy handles bars and prices the same way in live and in the backtest.

Optional attribute ``required_timeframes: tuple[str, ...]``: the bar timeframes a strategy
consumes. ``main.py`` refuses to start when any of them is missing from
``cfg.engine.timeframes`` (live builds bars only for those). ``BaseStrategy`` defaults it to
``()``, meaning no requirement.

Rules every strategy follows (enforced by ``BaseStrategy`` where possible):
- Pure: state in, signal out. No I/O, no clock reads, no randomness without an explicit seed.
- No look-ahead: only **closed** bars are acted on. ``BaseStrategy.on_bar`` raises
  ``LookAheadError`` if it is handed a bar that is still forming.
- Every signal carries absolute SL and TP prices (BRIEF §5.1), rounded to the symbol's digits.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal

from engine.contracts import Bar, OrderType, Side, Signal, Strategy, Tick

__all__ = [
    "BaseStrategy",
    "LookAheadError",
    "Strategy",
    "build_signal",
    "price_step",
    "round_price",
]


class LookAheadError(RuntimeError):
    """A strategy was given data that would not yet be visible live (an unclosed bar)."""


def price_step(digits: int) -> Decimal:
    """Smallest price increment for a symbol quoted with ``digits`` decimals."""
    if digits < 0:
        raise ValueError("digits must be >= 0")
    return Decimal(1).scaleb(-digits)


def round_price(price: Decimal, digits: int, rounding: str = ROUND_HALF_EVEN) -> Decimal:
    """Round ``price`` to the symbol's price grid."""
    return price.quantize(price_step(digits), rounding=rounding)


def _protective_prices(
    side: Side, entry: Decimal, sl_distance: Decimal, tp_distance: Decimal, digits: int
) -> tuple[Decimal, Decimal]:
    """Absolute SL/TP from distances. SL is rounded *away* from entry (never tighter than
    asked, so the risk engine's loss-at-SL check is not understated); TP is rounded *towards*
    entry (never more optimistic than asked)."""
    if sl_distance <= 0 or tp_distance <= 0:
        raise ValueError("sl_distance and tp_distance must be positive")
    if side is Side.BUY:
        sl = round_price(entry - sl_distance, digits, ROUND_FLOOR)
        tp = round_price(entry + tp_distance, digits, ROUND_FLOOR)
    else:
        sl = round_price(entry + sl_distance, digits, ROUND_CEILING)
        tp = round_price(entry - tp_distance, digits, ROUND_CEILING)
    return sl, tp


def build_signal(
    *,
    strategy_id: str,
    ts_ns: int,
    side: Side,
    order_type: OrderType,
    reference_price: Decimal,
    sl_distance: Decimal,
    tp_distance: Decimal,
    digits: int,
    ttl_ms: int,
    confidence: float,
    reason: str,
) -> Signal:
    """Build a ``Signal`` with SL/TP placed at fixed distances from ``reference_price``.

    For LIMIT and STOP orders ``reference_price`` is the order price (rounded to the grid) and
    SL/TP are measured from it. For MARKET orders it is the price the strategy expects to
    trade at (ask for a buy, bid for a sell); the order carries no limit price.
    """
    entry = round_price(reference_price, digits)
    sl, tp = _protective_prices(side, entry, sl_distance, tp_distance, digits)
    return Signal(
        strategy_id=strategy_id,
        ts_ns=ts_ns,
        side=side,
        order_type=order_type,
        limit_price=None if order_type is OrderType.MARKET else entry,
        sl=sl,
        tp=tp,
        ttl_ms=ttl_ms,
        confidence=confidence,
        reason=reason,
    )


class BaseStrategy(ABC):
    """Optional base class satisfying the ``Strategy`` protocol.

    Subclasses implement ``_on_closed_bar`` (and optionally ``on_tick``). ``warmup`` replays
    history through the same code path and discards the signals, so a strategy's state after
    warmup is identical to having run live over those bars.
    """

    strategy_id: str
    required_timeframes: tuple[str, ...] = ()

    def __init__(self, strategy_id: str) -> None:
        if not strategy_id:
            raise ValueError("strategy_id must be non-empty")
        self.strategy_id = strategy_id

    def warmup(self, bars: Sequence[Bar]) -> None:
        for bar in bars:
            if bar.closed:
                self._on_closed_bar(bar)

    def on_tick(self, tick: Tick) -> Signal | None:
        """Default: bar-driven strategies ignore ticks."""
        return None

    def on_bar(self, bar: Bar) -> Signal | None:
        if not bar.closed:
            raise LookAheadError(
                f"{self.strategy_id}: received an unclosed {bar.tf} bar opened at "
                f"{bar.open_ts_ns}; only closed bars are visible"
            )
        return self._on_closed_bar(bar)

    @abstractmethod
    def _on_closed_bar(self, bar: Bar) -> Signal | None:
        """Update state with a closed bar and optionally return a signal."""
