"""Account, position and working-order contracts (CONTRACTS §2)."""

from __future__ import annotations

from uuid import UUID

from engine.contracts._base import Contract, Dec, OrderType, Side, TsNs
from engine.contracts.orders import OrderState


class AccountState(Contract):
    ts_ns: TsNs
    balance: Dec
    equity: Dec
    margin_used: Dec
    free_margin: Dec
    margin_level_pct: Dec | None  # None when no positions are open
    start_capital: Dec
    day_start_equity: Dec
    peak_equity: Dec


class Position(Contract):
    """Broker-reported position. ``sl``/``tp`` are None when the broker reports the
    position unprotected (possible under FIX, ADR-006); risk treats that as an alarm."""

    position_id: int
    side: Side
    lots: Dec
    entry_price: Dec
    sl: Dec | None
    tp: Dec | None
    unrealized_pnl: Dec
    opened_ts_ns: TsNs
    strategy_id: str | None  # None if unknown (e.g. found by reconciliation)
    # Additive (ADR-014): the broker-side label copied from OrderIntent.label at placement
    # (Open API tradeData.label). Lets reconciliation attribute a position that filled while
    # disconnected to the lost intent, instead of resending (BRIEF §12) or orphaning it.
    label: str | None = None


class WorkingOrder(Contract):
    """A pending order as the broker reports it (reconciliation / status)."""

    broker_order_id: int
    client_order_id: UUID | None  # None if the order did not originate from us
    position_id: int | None  # set for protective orders linked to a position
    side: Side
    order_type: OrderType
    lots: Dec
    price: Dec | None
    sl: Dec | None
    tp: Dec | None
    state: OrderState
    ts_ns: TsNs


class ClosedTrade(Contract):
    position_id: int
    strategy_id: str | None
    side: Side
    lots: Dec
    entry: Dec
    exit: Dec
    pnl_gross: Dec
    costs: Dec  # commission + swap; spread is already inside entry/exit
    pnl_net: Dec
    opened_ts_ns: TsNs
    closed_ts_ns: TsNs


class Deal(Contract):
    """One broker execution (Open API ProtoOADeal), additive ADR-017. Used to resolve an
    order whose outcome is unknown after an outage, including a trade that both opened
    and closed while disconnected (execution review X-1)."""

    deal_id: int
    order_id: int
    position_id: int
    label: str | None  # the order/position label (OrderIntent.label) when the broker has it
    side: Side
    lots: Dec  # filled volume of this deal
    price: Dec  # execution price
    ts_ns: TsNs  # execution time
    commission: Dec  # USD, this deal (negative = charged)
    closes_position: bool  # True if this deal (partly) closed position_id
    gross_pnl: Dec | None = None  # USD, closing deals only
    swap: Dec | None = None  # USD, closing deals only


class PositionsSnapshot(Contract):
    """Payload of the ``positions`` bus topic."""

    ts_ns: TsNs
    positions: list[Position]
    working_orders: list[WorkingOrder]
