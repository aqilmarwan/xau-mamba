"""Wire-level fake cTrader broker for gateway tests: real frames, scripted broker behaviour.

Values here are TEST FIXTURES (XAUUSD-like), not broker facts. Builders produce the protobuf
events a real server would push, so tests drive fills/closes/rejections explicitly.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from google.protobuf.message import Message

from engine.transport.proto import OpenApiMessages_pb2 as oa
from engine.transport.proto import OpenApiModelMessages_pb2 as model
from tests.unit.transport.fake_server import FakeOpenApiServer, Reply

ACCOUNT = 4242
SYMBOL_ID = 41
LOT_SIZE = 10_000  # cents of units per lot = 100 oz
DAY = 86_400
HOUR = 3_600


def weekday_intervals() -> list[tuple[int, int]]:
    """Sun 23:00 -> Fri 22:00 with a 22:00-23:00 daily break (seconds from Sunday 00:00)."""
    return [(d * DAY + 23 * HOUR, (d + 1) * DAY + 22 * HOUR) for d in range(5)]


def xau_symbol(**over: object) -> model.ProtoOASymbol:
    sym = model.ProtoOASymbol(
        symbolId=SYMBOL_ID,
        digits=2,
        pipPosition=1,
        lotSize=LOT_SIZE,
        minVolume=100,
        stepVolume=100,
        maxVolume=500_000,
        commissionType=model.USD_PER_LOT,
        preciseTradingCommissionRate=350_000_000,  # 3.50 USD per lot per side
        preciseMinCommission=10_000_000,  # 0.10
        scheduleTimeZone="UTC",
        leverageId=7,
        tradingMode=model.ENABLED,
    )
    for s, e in weekday_intervals():
        sym.schedule.add(startSecond=s, endSecond=e)
    for k, v in over.items():
        setattr(sym, k, v)
    return sym


@dataclass
class WireBroker:
    server: FakeOpenApiServer
    scope: int = model.SCOPE_TRADE
    balance_cents: int = 12_500
    symbol: model.ProtoOASymbol = field(default_factory=xau_symbol)
    positions: list[model.ProtoOAPosition] = field(default_factory=list)
    orders: list[model.ProtoOAOrder] = field(default_factory=list)
    upnl_cents: dict[int, int] = field(default_factory=dict)
    auto_accept: bool = True
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1000))

    def install(self) -> None:
        h = self.server.handlers
        h[oa.ProtoOAGetAccountListByAccessTokenReq] = self._accounts
        h[oa.ProtoOASymbolsListReq] = self._symbols
        h[oa.ProtoOASymbolByIdReq] = lambda _m, cid: [
            (oa.ProtoOASymbolByIdRes(ctidTraderAccountId=ACCOUNT, symbol=[self.symbol]), cid)
        ]
        h[oa.ProtoOAAssetListReq] = self._assets
        h[oa.ProtoOATraderReq] = self._trader
        h[oa.ProtoOAGetDynamicLeverageByIDReq] = self._leverage
        h[oa.ProtoOASubscribeSpotsReq] = lambda _m, cid: [
            (oa.ProtoOASubscribeSpotsRes(ctidTraderAccountId=ACCOUNT), cid)
        ]
        h[oa.ProtoOAReconcileReq] = lambda _m, cid: [
            (
                oa.ProtoOAReconcileRes(
                    ctidTraderAccountId=ACCOUNT, position=self.positions, order=self.orders
                ),
                cid,
            )
        ]
        h[oa.ProtoOAGetPositionUnrealizedPnLReq] = self._pnl
        h[oa.ProtoOAExpectedMarginReq] = self._margin
        h[oa.ProtoOANewOrderReq] = self._new_order
        h[oa.ProtoOACancelOrderReq] = self._cancel
        h[oa.ProtoOAAmendPositionSLTPReq] = self._amend
        h[oa.ProtoOAClosePositionReq] = lambda _m, cid: [
            (
                oa.ProtoOAExecutionEvent(
                    ctidTraderAccountId=ACCOUNT,
                    executionType=model.ORDER_ACCEPTED,
                    order=self.order(9999, closing=True),
                ),
                cid,
            )
        ]

    # ---------------------------------------------------------------- handlers
    def _accounts(self, _m: Message, cid: str | None) -> Reply:
        res = oa.ProtoOAGetAccountListByAccessTokenRes(accessToken="x", permissionScope=self.scope)
        res.ctidTraderAccount.add(ctidTraderAccountId=ACCOUNT, isLive=False, traderLogin=777)
        return [(res, cid)]

    def _symbols(self, _m: Message, cid: str | None) -> Reply:
        res = oa.ProtoOASymbolsListRes(ctidTraderAccountId=ACCOUNT)
        res.symbol.add(symbolId=SYMBOL_ID, symbolName="XAUUSD", baseAssetId=1, quoteAssetId=2)
        res.symbol.add(symbolId=1, symbolName="EURUSD", baseAssetId=3, quoteAssetId=2)
        return [(res, cid)]

    def _assets(self, _m: Message, cid: str | None) -> Reply:
        res = oa.ProtoOAAssetListRes(ctidTraderAccountId=ACCOUNT)
        res.asset.add(assetId=1, name="XAU")
        res.asset.add(assetId=2, name="USD")
        return [(res, cid)]

    def _trader(self, _m: Message, cid: str | None) -> Reply:
        trader = model.ProtoOATrader(
            ctidTraderAccountId=ACCOUNT,
            balance=self.balance_cents,
            depositAssetId=2,
            leverageInCents=50_000,
            moneyDigits=2,
        )
        return [(oa.ProtoOATraderRes(ctidTraderAccountId=ACCOUNT, trader=trader), cid)]

    def _leverage(self, _m: Message, cid: str | None) -> Reply:
        lev = model.ProtoOADynamicLeverage(leverageId=7)
        lev.tiers.add(volume=100_000_000, leverage=500)  # up to 1,000,000.00 USD
        lev.tiers.add(volume=500_000_000, leverage=200)
        return [
            (oa.ProtoOAGetDynamicLeverageByIDRes(ctidTraderAccountId=ACCOUNT, leverage=lev), cid)
        ]

    def _pnl(self, _m: Message, cid: str | None) -> Reply:
        res = oa.ProtoOAGetPositionUnrealizedPnLRes(ctidTraderAccountId=ACCOUNT, moneyDigits=2)
        for pid, cents in self.upnl_cents.items():
            res.positionUnrealizedPnL.add(
                positionId=pid, grossUnrealizedPnL=cents, netUnrealizedPnL=cents
            )
        return [(res, cid)]

    def _margin(self, m: Message, cid: str | None) -> Reply:
        res = oa.ProtoOAExpectedMarginRes(ctidTraderAccountId=ACCOUNT, moneyDigits=2)
        for v in m.volume:  # type: ignore[attr-defined]
            res.margin.add(volume=v, buyMargin=v * 53, sellMargin=v * 52)
        return [(res, cid)]

    def _new_order(self, m: Message, cid: str | None) -> Reply | None:
        if not self.auto_accept:
            return None
        req = m
        order = self.order(
            next(self._ids),
            client_order_id=req.clientOrderId,  # type: ignore[attr-defined]
            order_type=req.orderType,  # type: ignore[attr-defined]
            side=req.tradeSide,  # type: ignore[attr-defined]
            volume=req.volume,  # type: ignore[attr-defined]
            position_id=next(self._ids),
        )
        return [
            (
                oa.ProtoOAExecutionEvent(
                    ctidTraderAccountId=ACCOUNT, executionType=model.ORDER_ACCEPTED, order=order
                ),
                cid,
            )
        ]

    def _cancel(self, m: Message, cid: str | None) -> Reply:
        oid = m.orderId  # type: ignore[attr-defined]
        if not any(o.orderId == oid for o in self.orders):
            return [
                (
                    oa.ProtoOAOrderErrorEvent(
                        ctidTraderAccountId=ACCOUNT, errorCode="ORDER_NOT_FOUND", orderId=oid
                    ),
                    cid,
                )
            ]
        order = self.order(oid, executed=0)
        return [
            (
                oa.ProtoOAExecutionEvent(
                    ctidTraderAccountId=ACCOUNT, executionType=model.ORDER_CANCELLED, order=order
                ),
                cid,
            )
        ]

    def _amend(self, m: Message, cid: str | None) -> Reply:
        if m.stopLoss <= 0:  # type: ignore[attr-defined]
            return [(oa.ProtoOAErrorRes(errorCode="TRADING_BAD_STOPS", description="x"), cid)]
        return [
            (
                oa.ProtoOAExecutionEvent(
                    ctidTraderAccountId=ACCOUNT,
                    executionType=model.ORDER_REPLACED,
                    order=self.order(5555),
                ),
                cid,
            )
        ]

    # ---------------------------------------------------------------- builders
    @staticmethod
    def order(
        order_id: int,
        *,
        client_order_id: str = "",
        order_type: int = model.LIMIT,
        side: int = model.BUY,
        volume: int = 100,
        executed: int = 0,
        position_id: int | None = None,
        closing: bool = False,
        ts_ms: int = 1_796_000_000_000,
        price: float | None = None,
        limit_price: float | None = None,
        stop_out: bool = False,
    ) -> model.ProtoOAOrder:
        o = model.ProtoOAOrder(
            orderId=order_id,
            tradeData=model.ProtoOATradeData(symbolId=SYMBOL_ID, volume=volume, tradeSide=side),
            orderType=order_type,
            orderStatus=model.ORDER_STATUS_ACCEPTED,
            executedVolume=executed,
            utcLastUpdateTimestamp=ts_ms,
            closingOrder=closing,
            clientOrderId=client_order_id,
            isStopOut=stop_out,
        )
        if position_id is not None:
            o.positionId = position_id
        if price is not None:
            o.executionPrice = price
        if limit_price is not None:
            o.limitPrice = limit_price
        return o

    @staticmethod
    def deal(
        deal_id: int,
        order_id: int,
        position_id: int,
        *,
        volume: int = 100,
        price: float = 2650.5,
        side: int = model.BUY,
        closed_volume: int | None = None,
        ts_ms: int = 1_796_000_000_500,
    ) -> model.ProtoOADeal:
        d = model.ProtoOADeal(
            dealId=deal_id,
            orderId=order_id,
            positionId=position_id,
            volume=volume,
            filledVolume=volume,
            symbolId=SYMBOL_ID,
            createTimestamp=ts_ms,
            executionTimestamp=ts_ms,
            executionPrice=price,
            tradeSide=side,
            dealStatus=model.FILLED,
        )
        if closed_volume is not None:
            d.closePositionDetail.CopyFrom(
                model.ProtoOAClosePositionDetail(
                    entryPrice=2650.0,
                    grossProfit=50,
                    swap=0,
                    commission=-7,
                    balance=12_543,
                    closedVolume=closed_volume,
                    moneyDigits=2,
                )
            )
        return d

    @staticmethod
    def position(
        position_id: int,
        *,
        volume: int = 100,
        side: int = model.BUY,
        price: float = 2650.5,
        sl: float | None = 2640.0,
        tp: float | None = 2670.0,
        status: int = model.POSITION_STATUS_OPEN,
        used_margin: int = 530,
        comment: str = "momentum_v1",
        label: str = "",
    ) -> model.ProtoOAPosition:
        p = model.ProtoOAPosition(
            positionId=position_id,
            tradeData=model.ProtoOATradeData(
                symbolId=SYMBOL_ID,
                volume=volume,
                tradeSide=side,
                openTimestamp=1_796_000_000_000,
                comment=comment,
                label=label,
            ),
            positionStatus=status,
            swap=0,
            price=price,
            usedMargin=used_margin,
            moneyDigits=2,
        )
        if sl is not None:
            p.stopLoss = sl
        if tp is not None:
            p.takeProfit = tp
        return p

    @staticmethod
    def spot(bid: int | None, ask: int | None, ts_ms: int | None = None) -> oa.ProtoOASpotEvent:
        ev = oa.ProtoOASpotEvent(ctidTraderAccountId=ACCOUNT, symbolId=SYMBOL_ID)
        if bid is not None:
            ev.bid = bid
        if ask is not None:
            ev.ask = ask
        if ts_ms is not None:
            ev.timestamp = ts_ms
        return ev
