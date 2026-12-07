"""Signal, risk decision and order contracts (CONTRACTS §3)."""

from __future__ import annotations

from enum import StrEnum
from typing import Self
from uuid import UUID

from pydantic import Field, model_validator

from engine.contracts._base import Contract, Dec, ExecutionRoute, OrderType, Side, TsNs


def _check_price_for_type(order_type: OrderType, price: Dec | None) -> None:
    if order_type is OrderType.MARKET:
        if price is not None:
            raise ValueError("MARKET orders must not carry limit_price")
    elif price is None or price <= 0:
        raise ValueError(f"{order_type} orders require a positive limit_price")


class Signal(Contract):
    strategy_id: str
    ts_ns: TsNs
    side: Side
    order_type: OrderType
    limit_price: Dec | None
    sl: Dec  # absolute price, always required (BRIEF §5.1)
    tp: Dec  # absolute price, always required (BRIEF §5.1)
    ttl_ms: int = Field(gt=0)
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str

    @model_validator(mode="after")
    def _check(self) -> Self:
        _check_price_for_type(self.order_type, self.limit_price)
        return self


class RiskDecision(Contract):
    approved: bool
    lots: Dec
    tranche_index: int | None
    sl: Dec
    tp: Dec
    reasons: list[str]
    checks: dict[str, bool]  # every check's name -> passed

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.approved:
            if self.lots <= 0:
                raise ValueError("an approved decision must have lots > 0")
            if not all(self.checks.values()):
                raise ValueError("an approved decision cannot contain a failed check")
        return self


class OrderIntent(Contract):
    client_order_id: UUID  # FIX ClOrdID / Open API clientOrderId
    signal: Signal
    side: Side
    order_type: OrderType
    lots: Dec = Field(gt=0)
    limit_price: Dec | None
    sl: Dec
    tp: Dec
    ttl_ms: int = Field(gt=0)
    label: str

    @model_validator(mode="after")
    def _check(self) -> Self:
        _check_price_for_type(self.order_type, self.limit_price)
        return self


class OrderState(StrEnum):
    PENDING_RISK = "PENDING_RISK"
    SENT = "SENT"
    ACCEPTED = "ACCEPTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CLOSED = "CLOSED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"

    @property
    def terminal(self) -> bool:
        return self in _TERMINAL


_TERMINAL = frozenset(
    {OrderState.CLOSED, OrderState.REJECTED, OrderState.CANCELLED, OrderState.EXPIRED}
)


class ExecutionReport(Contract):
    client_order_id: UUID
    broker_order_id: int | None
    position_id: int | None
    state: OrderState
    filled_lots: Dec
    fill_price: Dec | None
    ts_ns: TsNs
    send_ts_ns: TsNs | None
    ack_latency_ms: float | None
    error: str | None
    # Additive (ADR-006): transport that produced the report and a unique execution id used
    # to de-duplicate repeated/resent reports. cTrader FIX sends no ExecID (17), so the FIX
    # transport fills "{OrderID}:{ExecType}:{OrdStatus}:{CumQty}:{TransactTime}".
    route: ExecutionRoute = ExecutionRoute.FIX
    exec_id: str | None = None
