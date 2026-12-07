"""Order state machine (CONTRACTS §3, BRIEF §6.1). Pure: no I/O, no clock reads.

``PENDING_RISK -> SENT -> ACCEPTED -> (PARTIALLY_FILLED) -> FILLED -> CLOSED``, plus the
terminal ``REJECTED``, ``CANCELLED``, ``EXPIRED``.

Reports can arrive duplicated or re-ordered (events are de-duplicated by ``exec_id`` before
they get here, but a FILLED may still overtake an ACCEPTED). The rules make every update
monotonic, so the order never moves backwards:

- progress states are ranked SENT < ACCEPTED < PARTIALLY_FILLED < FILLED < CLOSED and only
  move forward; ``filled_lots`` only grows (it is cumulative, ADR-014);
- REJECTED is accepted only while nothing was acknowledged or filled;
- CANCELLED / EXPIRED end a working order; fills reported late still raise ``filled_lots``
  (a partially filled order that expired still owns a position);
- CLOSED (the position opened by this order is fully closed) is final and may arrive after
  CANCELLED / EXPIRED when the order was partially filled.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Final

from engine.contracts import ExecutionReport, OrderIntent, OrderState

_RANK: Final = {
    OrderState.PENDING_RISK: 0,
    OrderState.SENT: 1,
    OrderState.ACCEPTED: 2,
    OrderState.PARTIALLY_FILLED: 3,
    OrderState.FILLED: 4,
    OrderState.CLOSED: 5,
}
WORKING: Final = frozenset({OrderState.SENT, OrderState.ACCEPTED, OrderState.PARTIALLY_FILLED})


@dataclass(slots=True)
class ManagedOrder:
    intent: OrderIntent
    state: OrderState = OrderState.PENDING_RISK
    broker_order_id: int | None = None
    position_id: int | None = None
    filled_lots: Decimal = Decimal(0)
    fill_price: Decimal | None = None
    error: str | None = None
    send_ts_ns: int | None = None
    acked: bool = False  # any broker report seen
    outcome_unknown: bool = False  # send failed mid-flight / no ack: reconcile first
    missed_reconciles: int = 0  # reconciles that found no trace of an unknown order
    cancel_requested_ns: int | None = None
    cancel_on_ack: bool = False  # cancel as soon as the broker id is known (CANCEL_ALL/KILL)
    rejection_reported: bool = False  # ORDER_REJECTED risk event already published
    history: list[OrderState] = field(default_factory=list)

    @property
    def client_order_id(self) -> object:
        return self.intent.client_order_id

    @property
    def working(self) -> bool:
        """Possibly working at the broker (includes outcome-unknown sends)."""
        return self.state in WORKING

    @property
    def terminal(self) -> bool:
        return self.state.terminal

    @property
    def has_fill(self) -> bool:
        return self.filled_lots > 0


@dataclass(frozen=True, slots=True)
class Transition:
    changed: bool
    before: OrderState
    after: OrderState
    note: str | None = None


def _set(order: ManagedOrder, state: OrderState) -> None:
    if state is not order.state:
        order.history.append(state)
        order.state = state


def apply_report(order: ManagedOrder, rep: ExecutionReport) -> Transition:
    """Apply one broker report to ``order`` (mutates it). Never moves backwards."""
    before = order.state
    order.acked = True
    order.outcome_unknown = False
    order.missed_reconciles = 0
    if rep.broker_order_id is not None and order.broker_order_id is None:
        order.broker_order_id = rep.broker_order_id
    if rep.position_id is not None and order.position_id is None:
        order.position_id = rep.position_id
    note: str | None = None
    new = rep.state

    # Fills always raise filled_lots (cumulative) even when the state cannot move.
    if (
        new in (OrderState.PARTIALLY_FILLED, OrderState.FILLED)
        and rep.filled_lots > order.filled_lots
    ):
        order.filled_lots = rep.filled_lots
        order.fill_price = rep.fill_price

    if new is OrderState.REJECTED:
        if order.state in (OrderState.PENDING_RISK, OrderState.SENT) and not order.has_fill:
            _set(order, OrderState.REJECTED)
            order.error = rep.error
        else:
            note = f"ignored REJECTED in state {order.state}"
    elif new in (OrderState.CANCELLED, OrderState.EXPIRED):
        if order.state in WORKING or order.state is OrderState.PENDING_RISK:
            _set(order, new)
            order.error = rep.error
        else:
            note = f"ignored {new} in state {order.state}"
    elif new is OrderState.CLOSED:
        if order.state is not OrderState.CLOSED:
            _set(order, OrderState.CLOSED)
    elif new in _RANK:
        if order.state in _RANK and _RANK[new] > _RANK[order.state]:
            _set(order, new)
        elif order.state.terminal:
            note = f"late {new} after {order.state}"
    return Transition(order.state is not before, before, order.state, note)
