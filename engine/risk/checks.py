"""Pre-trade checks (BRIEF §5.1, §5.2). Pure functions returning ``CheckResult``s.

Loss at SL for a new order (conservative reading of BRIEF §5.1, see findings/risk.md):

    loss_at_sl(lots) = (|entry - SL| + spread + slippage_buffer) x contract_size x lots
                       + 2 x commission_per_side(lots)
    commission_per_side(lots) = max(commission_per_lot_side x lots, min_commission_per_side)

``spread`` is added on top of the entry-to-SL distance even though a fill at the ask (buy)
already pays it, as the brief lists it explicitly. Commission is the round trip. With a
broker minimum commission (ADR-014) the loss is not linear in lots, so every volume search
evaluates ``loss_at_sl`` at the candidate volume (it stays monotone non-decreasing).

Stop-out distance: with the new order filled, price moving to the new SL must leave the
margin level at or above ``margin_guard.close_worst_below_pct`` (70%), i.e. our own
guard - not the broker's 50% Smart Stop Out - is the last line. Open positions are marked to
the current bid/ask and assumed to lose the further move to the new SL (capped by their
own SL, plus the slippage buffer and their closing commission); their gains are ignored.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from engine.contracts import (
    OrderState,
    OrderType,
    Position,
    Side,
    Signal,
    SymbolSpec,
    Tick,
    WorkingOrder,
)
from engine.risk._common import (
    HUNDRED,
    NS_PER_MIN,
    ZERO,
    CheckResult,
    fmt_level,
    fmt_lots,
    fmt_money,
    fmt_pct,
    max_steps_where,
)

__all__ = [
    "THROTTLE_WINDOW_NS",
    "SlLoss",
    "check_max_positions",
    "check_no_working_entries",
    "check_positions_protected",
    "check_same_direction",
    "check_sl_tp",
    "check_throttle",
    "check_volume",
    "commission_per_side",
    "entry_price",
    "loss_at_sl",
    "margin_level_at_sl",
    "max_steps_for_loss",
    "max_steps_for_stop_out",
    "open_positions_loss_to",
    "orders_in_window",
    "unprotected_positions",
    "working_entry_orders",
]

THROTTLE_WINDOW_NS = NS_PER_MIN


# --------------------------------------------------------------------------- SL / TP


def entry_price(signal: Signal, last_tick: Tick | None) -> Decimal | None:
    """Expected entry: the limit/stop price, or for MARKET the ask (buy) / bid (sell)."""
    if signal.order_type is not OrderType.MARKET:
        return signal.limit_price
    if last_tick is None:
        return None
    return last_tick.ask if signal.side is Side.BUY else last_tick.bid


def check_sl_tp(signal: Signal, entry: Decimal | None) -> CheckResult:
    """SL and TP present, positive, and on the correct sides of the entry price."""
    name = "sl_tp_valid"
    if entry is None:
        return CheckResult(name, False, "skip: no entry price (market order without a tick)")
    if signal.sl <= 0 or signal.tp <= 0:
        return CheckResult(name, False, f"skip: SL {signal.sl} / TP {signal.tp} must be > 0")
    if signal.side is Side.BUY:
        ok = signal.sl < entry < signal.tp
        rule = "BUY needs SL < entry < TP"
    else:
        ok = signal.tp < entry < signal.sl
        rule = "SELL needs TP < entry < SL"
    if not ok:
        return CheckResult(
            name, False, f"skip: {rule} (SL {signal.sl}, entry {entry}, TP {signal.tp})"
        )
    return CheckResult(name, True, f"SL {signal.sl} and TP {signal.tp} attached")


# --------------------------------------------------------------------------- loss at SL


def commission_per_side(spec: SymbolSpec, lots: Decimal) -> Decimal:
    """Commission for one side of a deal of ``lots``: the per-lot rate, but never less than
    the broker minimum per side (ADR-014). Zero for zero volume; a negative rate counts as 0."""
    if lots <= 0:
        return ZERO
    rate = max(ZERO, spec.commission_per_lot_side) * lots
    minimum = spec.min_commission_per_side
    if minimum is not None and minimum > rate:
        return minimum
    return rate


@dataclass(frozen=True, slots=True)
class SlLoss:
    """Loss at SL as a function of volume: price part (linear) plus round-trip commission."""

    price_loss_per_lot: Decimal  # (|entry - SL| + spread + slippage) x contract_size
    spec: SymbolSpec

    def __call__(self, lots: Decimal) -> Decimal:
        if lots <= 0:
            return ZERO
        return self.price_loss_per_lot * lots + 2 * commission_per_side(self.spec, lots)


def loss_at_sl(
    *,
    entry: Decimal,
    sl: Decimal,
    spec: SymbolSpec,
    spread: Decimal,
    slippage_buffer: Decimal,
) -> SlLoss:
    """Loss-at-SL function for an order (call it with the volume in lots)."""
    distance = abs(entry - sl)
    per_lot = (distance + max(ZERO, spread) + slippage_buffer) * spec.contract_size
    return SlLoss(price_loss_per_lot=per_lot, spec=spec)


def max_steps_for_loss(
    *, loss: Callable[[Decimal], Decimal], max_loss: Decimal, step: Decimal, max_steps: int
) -> int:
    """Largest step count whose loss at SL is <= ``max_loss``."""
    if max_loss <= 0:
        return 0
    return max_steps_where(lambda n: loss(n * step) <= max_loss, max_steps)


def open_positions_loss_to(
    positions: Sequence[Position],
    *,
    target: Decimal,
    spec: SymbolSpec,
    bid: Decimal,
    ask: Decimal,
    slippage_buffer: Decimal,
) -> Decimal:
    """Further loss of the open positions if price moves from the current mark to
    ``target``, each capped by its own SL. Gains are ignored (conservative)."""
    cs = spec.contract_size
    total = ZERO
    for p in positions:
        if p.side is Side.BUY:
            stop = target if p.sl is None else max(target, p.sl)
            adverse = bid - stop
        else:
            stop = target if p.sl is None else min(target, p.sl)
            adverse = stop - ask
        adverse = max(ZERO, adverse)
        total += (adverse + slippage_buffer) * cs * p.lots + commission_per_side(spec, p.lots)
    return total


def margin_level_at_sl(
    *, equity_at_sl: Decimal, margin_used: Decimal, new_margin: Decimal
) -> Decimal | None:
    """Margin level in percent after the new order fills and price reaches its SL.
    None when no margin is used at all (infinite level)."""
    total = margin_used + new_margin
    if total <= 0:
        return None
    return equity_at_sl / total * HUNDRED


def max_steps_for_stop_out(
    *,
    equity: Decimal,
    open_loss: Decimal,
    loss: Callable[[Decimal], Decimal],
    margin_used: Decimal,
    margin_for_lots: Callable[[Decimal], Decimal],
    step: Decimal,
    max_steps: int,
    min_level_pct: Decimal,
) -> int:
    """Largest step count keeping the margin level at SL >= ``min_level_pct``."""

    def ok(n: int) -> bool:
        lots = n * step
        eq_at_sl = equity - open_loss - loss(lots)
        total_margin = margin_used + margin_for_lots(lots)
        if total_margin <= 0:
            return eq_at_sl > 0
        return eq_at_sl * HUNDRED >= min_level_pct * total_margin

    return max_steps_where(ok, max_steps)


# --------------------------------------------------------------------------- volume


def check_volume(lots: Decimal, spec: SymbolSpec) -> CheckResult:
    """min <= lots <= max and lots is an exact multiple of the step."""
    name = "volume_rules"
    if lots < spec.min_lots:
        return CheckResult(
            name, False, f"skip: volume {fmt_lots(lots)} below min {fmt_lots(spec.min_lots)}"
        )
    if lots > spec.max_lots:
        return CheckResult(
            name, False, f"skip: volume {fmt_lots(lots)} above max {fmt_lots(spec.max_lots)}"
        )
    if lots % spec.step_lots != 0:
        return CheckResult(
            name,
            False,
            f"skip: volume {fmt_lots(lots)} not a multiple of step {fmt_lots(spec.step_lots)}",
        )
    return CheckResult(name, True, f"volume {fmt_lots(lots)} lots within min/max/step")


# --------------------------------------------------------------------------- positions


def unprotected_positions(positions: Sequence[Position]) -> list[Position]:
    return sorted(
        (p for p in positions if p.sl is None or p.tp is None), key=lambda p: p.position_id
    )


def check_positions_protected(positions: Sequence[Position]) -> CheckResult:
    """Every open position must carry SL and TP; otherwise block all entries."""
    bad = unprotected_positions(positions)
    if bad:
        ids = ", ".join(str(p.position_id) for p in bad)
        return CheckResult(
            "positions_protected", False, f"block: unprotected position(s) {ids} (no SL/TP)"
        )
    return CheckResult("positions_protected", True, "all open positions have SL and TP")


def working_entry_orders(
    orders: Sequence[WorkingOrder], positions: Sequence[Position] = ()
) -> list[WorkingOrder]:
    """Non-terminal broker orders that open or add exposure (review R-1).

    * No position link: an entry.
    * Linked to a position on the **same side**: an entry. Under the Open API the unfilled
      remainder of a partially filled entry is linked to the position it opened.
    * Linked to a position that is not in ``positions``: counted as an entry (unknown,
      conservative).
    * Linked to a position on the **opposite side**: it reduces exposure (a close in flight
      or a protective order), so it is not an entry. ``CANCEL_ALL`` therefore never cancels
      a requested close.
    """
    side_of = {p.position_id: p.side for p in positions}
    out: list[WorkingOrder] = []
    for o in orders:
        if o.state.terminal or o.state is OrderState.FILLED:
            continue
        if o.position_id is not None:
            pos_side = side_of.get(o.position_id)
            if pos_side is not None and pos_side is not o.side:
                continue
        out.append(o)
    return out


def check_no_working_entries(
    orders: Sequence[WorkingOrder], positions: Sequence[Position] = ()
) -> CheckResult:
    """An unfilled entry is not 'in profit with SL at breakeven', so it blocks any add."""
    pending = working_entry_orders(orders, positions)
    if pending:
        ids = ", ".join(str(o.broker_order_id) for o in pending)
        return CheckResult("no_working_entry", False, f"block: entry order(s) {ids} still working")
    return CheckResult("no_working_entry", True, "no entry order working")


def check_same_direction(
    side: Side, positions: Sequence[Position], orders: Sequence[WorkingOrder]
) -> CheckResult:
    opposite = [p.position_id for p in positions if p.side is not side]
    opposite_orders = [
        o.broker_order_id for o in working_entry_orders(orders, positions) if o.side is not side
    ]
    if opposite or opposite_orders:
        what = []
        if opposite:
            what.append("positions " + ", ".join(map(str, sorted(opposite))))
        if opposite_orders:
            what.append("orders " + ", ".join(map(str, sorted(opposite_orders))))
        return CheckResult(
            "same_direction",
            False,
            f"block: {side} signal against open {side.opposite} " + " and ".join(what),
        )
    return CheckResult("same_direction", True, f"all exposure is {side} or flat")


def check_max_positions(positions: Sequence[Position], max_positions: int) -> CheckResult:
    n = len(positions)
    if n >= max_positions:
        return CheckResult(
            "max_positions", False, f"block: {n} open positions >= max {max_positions}"
        )
    return CheckResult("max_positions", True, f"{n} open positions < max {max_positions}")


# --------------------------------------------------------------------------- throttle


def orders_in_window(order_ts_ns: Sequence[int], now_ns: int, window_ns: int) -> int:
    """Orders with ``now - window < ts`` (timestamps after ``now`` count: clock went back)."""
    lo = now_ns - window_ns
    return sum(1 for ts in order_ts_ns if ts > lo)


def check_throttle(order_ts_ns: Sequence[int], now_ns: int, max_per_minute: int) -> CheckResult:
    n = orders_in_window(order_ts_ns, now_ns, THROTTLE_WINDOW_NS)
    if n >= max_per_minute:
        return CheckResult(
            "order_throttle", False, f"block: {n} orders in the last 60 s >= max {max_per_minute}"
        )
    return CheckResult("order_throttle", True, f"{n} orders in the last 60 s < {max_per_minute}")


# --------------------------------------------------------------------------- formatting


def describe_loss(loss: Decimal, equity: Decimal) -> str:
    if equity <= 0:
        return fmt_money(loss)
    return f"{fmt_money(loss)} ({fmt_pct(loss / equity)}%)"


def describe_level(level: Decimal | None) -> str:
    return "inf" if level is None else f"{fmt_level(level)}%"
