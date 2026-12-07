"""Open API execution events -> ``ExecutionReport`` (pure: no I/O, no clock reads).

Conventions (CONTRACTS §3, identical to the QA fake broker so the order manager sees one
behaviour):
- ``exec_id``: fills ``oa:deal:{dealId}``; other order events
  ``oa:{executionType}:{orderId}:{order.utcLastUpdateTimestamp}``; rejections without an
  order id ``oa:ORDER_REJECTED:{clientOrderId}:{ts}``; order errors
  ``oa:err:{clientMsgId}:{errorCode}``.
- Opening fills: ``filled_lots`` = cumulative executed volume, ``fill_price`` = VWAP.
- Closing fills (``close_position``, broker SL/TP, stop-out): a FULL close reports CLOSED with
  the opening order's ``client_order_id``; a PARTIAL close reports FILLED with a uuid5 of
  the closing order id and ``filled_lots`` = lots closed. Stop-outs carry
  ``error="SMART_STOP_OUT"``.
- Orders we did not create get a deterministic uuid5 ``client_order_id``.
- ORDER_REPLACED / ORDER_CANCEL_REJECTED produce no report (the request that caused them
  raises or returns); SWAP / DEPOSIT_WITHDRAW only signal an account refresh.
"""

from __future__ import annotations

import uuid
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal
from typing import Final
from uuid import UUID

from engine.contracts import (
    Deal,
    ExecutionReport,
    ExecutionRoute,
    OrderState,
    OrderType,
    Position,
    Side,
    WorkingOrder,
)
from engine.transport.convert import lots_from_volume, money, ms_to_ns, price_from_double
from engine.transport.proto import OpenApiMessages_pb2 as oa
from engine.transport.proto import OpenApiModelMessages_pb2 as model

GATEWAY_NAMESPACE: Final = uuid.UUID("0b8f3f6e-6a51-4f7e-9d43-2c6b1f0e7a10")
_DEDUPE_CAPACITY: Final = 10_000

_ORDER_TYPES: Final = {
    model.MARKET: OrderType.MARKET,
    model.LIMIT: OrderType.LIMIT,
    model.STOP: OrderType.STOP,
    model.MARKET_RANGE: OrderType.MARKET,
    model.STOP_LIMIT: OrderType.STOP,  # contract has no STOP_LIMIT; it triggers like a stop
}
ACCOUNT_EVENT_TYPES: Final = frozenset(
    {model.SWAP, model.DEPOSIT_WITHDRAW, model.BONUS_DEPOSIT_WITHDRAW}
)


def side_of(trade_side: int) -> Side:
    return Side.BUY if trade_side == model.BUY else Side.SELL


def parse_client_order_id(raw: str) -> UUID | None:
    if not raw:
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


@dataclass(slots=True)
class _Sent:
    send_ts_ns: int
    acked: bool = False


class ExecutionMapper:
    def __init__(self, *, digits: int, lot_size: int) -> None:
        self.digits = digits
        self.lot_size = lot_size
        self._sent: dict[UUID, _Sent] = {}
        self._msg_to_order: dict[str, UUID] = {}
        self._position_origin: dict[int, UUID] = {}
        self._seen: OrderedDict[str, None] = OrderedDict()

    # ---------------------------------------------------------------- bookkeeping
    def record_send(self, client_order_id: UUID, client_msg_id: str, send_ts_ns: int) -> None:
        self._sent[client_order_id] = _Sent(send_ts_ns)
        self._msg_to_order[client_msg_id] = client_order_id

    def learn_position_origin(self, position_id: int, client_order_id: UUID) -> None:
        self._position_origin.setdefault(position_id, client_order_id)

    def origin_of(self, position_id: int) -> UUID:
        return self._position_origin.get(position_id) or uuid.uuid5(
            GATEWAY_NAMESPACE, f"position:{position_id}"
        )

    def is_duplicate(self, exec_id: str) -> bool:
        """True if ``exec_id`` was already delivered (bounded memory)."""
        if exec_id in self._seen:
            return True
        self._seen[exec_id] = None
        if len(self._seen) > _DEDUPE_CAPACITY:
            self._seen.popitem(last=False)
        return False

    def _lots(self, volume: int) -> Decimal:
        return lots_from_volume(volume, self.lot_size)

    def _px(self, value: float) -> Decimal:
        return price_from_double(value, self.digits)

    def _timing(self, coid: UUID, recv_ts_ns: int) -> tuple[int | None, float | None]:
        sent = self._sent.get(coid)
        if sent is None:
            return None, None
        if sent.acked:
            return sent.send_ts_ns, None
        sent.acked = True
        return sent.send_ts_ns, max(0.0, (recv_ts_ns - sent.send_ts_ns) / 1e6)

    def _coid_for_order(self, order: model.ProtoOAOrder) -> UUID:
        parsed = parse_client_order_id(order.clientOrderId)
        if parsed is not None:
            return parsed
        return uuid.uuid5(GATEWAY_NAMESPACE, f"order:{order.orderId}")

    # ---------------------------------------------------------------- events
    def on_execution(self, ev: oa.ProtoOAExecutionEvent, recv_ts_ns: int) -> ExecutionReport | None:
        et = ev.executionType
        if et in ACCOUNT_EVENT_TYPES or not ev.HasField("order"):
            return None
        order = ev.order
        ts_ms = order.utcLastUpdateTimestamp if order.HasField("utcLastUpdateTimestamp") else 0
        ts_ns = ms_to_ns(ts_ms) if ts_ms else recv_ts_ns
        pos_id = int(order.positionId) if order.HasField("positionId") else None
        closing = order.closingOrder or (
            ev.HasField("deal") and ev.deal.HasField("closePositionDetail")
        )
        if et in (model.ORDER_FILLED, model.ORDER_PARTIAL_FILL):
            if not ev.HasField("deal"):
                return None
            if closing:
                return self._closing_fill(ev, ts_ns)
            return self._opening_fill(ev, et, ts_ns, recv_ts_ns, pos_id)
        if closing:
            return None  # broker-created close orders report on fill only
        coid = self._coid_for_order(order)
        if et == model.ORDER_ACCEPTED:
            state = OrderState.ACCEPTED
            if pos_id is not None:
                self.learn_position_origin(pos_id, coid)
        elif et == model.ORDER_CANCELLED:
            state = OrderState.CANCELLED
        elif et == model.ORDER_EXPIRED:
            state = OrderState.EXPIRED
        elif et == model.ORDER_REJECTED:
            send_ts, latency = self._timing(coid, recv_ts_ns)
            return ExecutionReport(
                client_order_id=coid,
                broker_order_id=None,
                position_id=None,
                state=OrderState.REJECTED,
                filled_lots=Decimal(0),
                fill_price=None,
                ts_ns=ts_ns,
                send_ts_ns=send_ts,
                ack_latency_ms=latency,
                error=ev.errorCode or "ORDER_REJECTED",
                route=ExecutionRoute.OPENAPI,
                exec_id=f"oa:ORDER_REJECTED:{order.clientOrderId or order.orderId}:{ts_ms}",
            )
        else:  # ORDER_REPLACED, ORDER_CANCEL_REJECTED: no state change for the order manager
            return None
        send_ts, latency = self._timing(coid, recv_ts_ns)
        executed = int(order.executedVolume) if order.HasField("executedVolume") else 0
        return ExecutionReport(
            client_order_id=coid,
            broker_order_id=int(order.orderId),
            position_id=pos_id,
            state=state,
            filled_lots=self._lots(executed),
            fill_price=self._px(order.executionPrice) if order.HasField("executionPrice") else None,
            ts_ns=ts_ns,
            send_ts_ns=send_ts,
            ack_latency_ms=latency,
            error=None,
            route=ExecutionRoute.OPENAPI,
            exec_id=f"oa:{model.ProtoOAExecutionType.Name(et)}:{order.orderId}:{ts_ms}",
        )

    def _opening_fill(
        self,
        ev: oa.ProtoOAExecutionEvent,
        et: int,
        ts_ns: int,
        recv_ts_ns: int,
        pos_id: int | None,
    ) -> ExecutionReport:
        order, deal = ev.order, ev.deal
        coid = self._coid_for_order(order)
        position_id = pos_id if pos_id is not None else int(deal.positionId)
        self.learn_position_origin(position_id, coid)
        executed = int(order.executedVolume) if order.HasField("executedVolume") else 0
        if executed <= 0:
            executed = int(deal.filledVolume)
        vwap = order.executionPrice if order.HasField("executionPrice") else deal.executionPrice
        send_ts, latency = self._timing(coid, recv_ts_ns)
        return ExecutionReport(
            client_order_id=coid,
            broker_order_id=int(order.orderId),
            position_id=position_id,
            state=OrderState.FILLED if et == model.ORDER_FILLED else OrderState.PARTIALLY_FILLED,
            filled_lots=self._lots(executed),
            fill_price=self._px(vwap),
            ts_ns=ms_to_ns(deal.executionTimestamp) if deal.executionTimestamp else ts_ns,
            send_ts_ns=send_ts,
            ack_latency_ms=latency,
            error=None,
            route=ExecutionRoute.OPENAPI,
            exec_id=f"oa:deal:{deal.dealId}",
        )

    def _closing_fill(self, ev: oa.ProtoOAExecutionEvent, ts_ns: int) -> ExecutionReport:
        order, deal = ev.order, ev.deal
        position_id = int(deal.positionId)
        detail = deal.closePositionDetail if deal.HasField("closePositionDetail") else None
        closed_volume = (
            int(detail.closedVolume)
            if detail is not None and detail.HasField("closedVolume")
            else int(deal.filledVolume)
        )
        full = (
            ev.HasField("position") and ev.position.positionStatus == model.POSITION_STATUS_CLOSED
        )
        if full:
            coid, state = self.origin_of(position_id), OrderState.CLOSED
        else:
            coid = uuid.uuid5(GATEWAY_NAMESPACE, f"order:{order.orderId}")
            state = OrderState.FILLED
        return ExecutionReport(
            client_order_id=coid,
            broker_order_id=int(order.orderId),
            position_id=position_id,
            state=state,
            filled_lots=self._lots(closed_volume),
            fill_price=self._px(deal.executionPrice) if deal.HasField("executionPrice") else None,
            ts_ns=ms_to_ns(deal.executionTimestamp) if deal.executionTimestamp else ts_ns,
            send_ts_ns=None,
            ack_latency_ms=None,
            error="SMART_STOP_OUT" if order.isStopOut else None,
            route=ExecutionRoute.OPENAPI,
            exec_id=f"oa:deal:{deal.dealId}",
        )

    def placement_rejected(
        self,
        client_msg_id: str | None,
        error_code: str,
        description: str,
        recv_ts_ns: int,
        *,
        order_id: int | None = None,
        position_id: int | None = None,
    ) -> ExecutionReport | None:
        """A placement refused by ``ProtoOAOrderErrorEvent`` or ``ProtoOAErrorRes``, correlated
        by the request's clientMsgId. Errors for cancel/close/amend are NOT mapped here: those
        requests raise instead."""
        if client_msg_id is None:
            return None
        coid = self._msg_to_order.get(client_msg_id)
        if coid is None:
            return None
        send_ts, latency = self._timing(coid, recv_ts_ns)
        return ExecutionReport(
            client_order_id=coid,
            broker_order_id=order_id,
            position_id=position_id,
            state=OrderState.REJECTED,
            filled_lots=Decimal(0),
            fill_price=None,
            ts_ns=recv_ts_ns,
            send_ts_ns=send_ts,
            ack_latency_ms=latency,
            error=f"{error_code}: {description}" if description else error_code,
            route=ExecutionRoute.OPENAPI,
            exec_id=f"oa:err:{client_msg_id}:{error_code}",
        )

    # ---------------------------------------------------------------- reconcile
    def position(self, p: model.ProtoOAPosition, unrealized: Decimal) -> Position:
        td = p.tradeData
        return Position(
            position_id=int(p.positionId),
            side=side_of(td.tradeSide),
            lots=self._lots(int(td.volume)),
            entry_price=self._px(p.price),
            sl=self._px(p.stopLoss) if p.HasField("stopLoss") and p.stopLoss > 0 else None,
            tp=self._px(p.takeProfit) if p.HasField("takeProfit") and p.takeProfit > 0 else None,
            unrealized_pnl=unrealized,
            opened_ts_ns=ms_to_ns(td.openTimestamp) if td.HasField("openTimestamp") else 0,
            strategy_id=td.comment or None,
            label=td.label or None,
        )

    def working_order(self, o: model.ProtoOAOrder) -> WorkingOrder | None:
        otype = _ORDER_TYPES.get(o.orderType)
        if otype is None or o.closingOrder:
            return None  # STOP_LOSS_TAKE_PROFIT legs live on the Position
        td = o.tradeData
        executed = int(o.executedVolume) if o.HasField("executedVolume") else 0
        remaining = int(td.volume) - executed
        if remaining <= 0:
            return None
        price: Decimal | None = None
        if otype is OrderType.LIMIT and o.HasField("limitPrice"):
            price = self._px(o.limitPrice)
        elif otype is OrderType.STOP and o.HasField("stopPrice"):
            price = self._px(o.stopPrice)
        ts_ms = o.utcLastUpdateTimestamp if o.HasField("utcLastUpdateTimestamp") else 0
        return WorkingOrder(
            broker_order_id=int(o.orderId),
            client_order_id=parse_client_order_id(o.clientOrderId),
            position_id=int(o.positionId) if o.HasField("positionId") else None,
            side=side_of(td.tradeSide),
            order_type=otype,
            lots=self._lots(remaining),
            price=price,
            sl=self._px(o.stopLoss) if o.HasField("stopLoss") and o.stopLoss > 0 else None,
            tp=self._px(o.takeProfit) if o.HasField("takeProfit") and o.takeProfit > 0 else None,
            state=OrderState.PARTIALLY_FILLED if executed > 0 else OrderState.ACCEPTED,
            ts_ns=ms_to_ns(ts_ms),
        )


def deal_to_contract(d: model.ProtoOADeal, *, digits: int, lot_size: int) -> Deal:
    """ProtoOADeal -> ``Deal`` (ADR-017). Money keeps the broker's sign (negative = charged)."""
    md = int(d.moneyDigits) if d.HasField("moneyDigits") else 2
    detail = d.closePositionDetail if d.HasField("closePositionDetail") else None
    dmd = int(detail.moneyDigits) if detail is not None and detail.HasField("moneyDigits") else md
    return Deal(
        deal_id=int(d.dealId),
        order_id=int(d.orderId),
        position_id=int(d.positionId),
        label=d.label or None,
        side=side_of(d.tradeSide),
        lots=lots_from_volume(int(d.filledVolume), lot_size),
        price=price_from_double(d.executionPrice, digits),
        ts_ns=ms_to_ns(int(d.executionTimestamp)),
        commission=money(int(d.commission), md) if d.HasField("commission") else Decimal(0),
        closes_position=detail is not None,
        gross_pnl=money(int(detail.grossProfit), dmd) if detail is not None else None,
        swap=money(int(detail.swap), dmd) if detail is not None else None,
    )


def unrealized_by_position(res: oa.ProtoOAGetPositionUnrealizedPnLRes) -> dict[int, Decimal]:
    return {
        int(u.positionId): money(u.netUnrealizedPnL, res.moneyDigits)
        for u in res.positionUnrealizedPnL
    }
