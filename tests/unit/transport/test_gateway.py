from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import AsyncIterator, Callable
from decimal import Decimal
from pathlib import Path

import pytest
from google.protobuf.message import Message
from pydantic import SecretStr

from engine.auth.credentials import OpenApiCredentials
from engine.auth.tokens import TokenManager, TokenStore
from engine.contracts import (
    AccountState,
    BrokerGateway,
    ExecutionReport,
    OrderIntent,
    OrderState,
    OrderType,
    Side,
    Signal,
    Tick,
)
from engine.transport.client import ClientSettings
from engine.transport.errors import NotConnected, OpenApiError, TradingNotPermitted
from engine.transport.execution import GATEWAY_NAMESPACE
from engine.transport.gateway import OpenApiGateway
from engine.transport.proto import OpenApiMessages_pb2 as oa
from engine.transport.proto import OpenApiModelMessages_pb2 as model
from tests.unit.transport.fake_broker_wire import ACCOUNT, SYMBOL_ID, WireBroker
from tests.unit.transport.fake_server import FakeOpenApiServer

NOW = dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.UTC)  # Wednesday noon
D = Decimal
NOW_NS = int(NOW.timestamp()) * 10**9


def creds() -> OpenApiCredentials:
    return OpenApiCredentials(
        host="demo.ctraderapi.com",
        port=5035,
        client_id="cid",
        client_secret=SecretStr("s"),
        access_token=SecretStr("a"),
        refresh_token=SecretStr("r"),
        account_id=None,
    )


async def wait_until(pred: Callable[[], bool], timeout_s: float = 10.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not pred():  # noqa: ASYNC110 - polls arbitrary test predicates
            await asyncio.sleep(0.005)


@pytest.fixture
async def broker() -> AsyncIterator[WireBroker]:
    srv = FakeOpenApiServer()
    wb = WireBroker(srv)
    wb.install()
    await srv.start()
    yield wb
    await srv.close()


def make_gateway(wb: WireBroker, tmp_path: Path) -> OpenApiGateway:
    settings = ClientSettings(
        "127.0.0.1",
        wb.server.port,
        use_tls=False,
        request_timeout_s=2.0,
        initial_backoff_s=0.01,
        max_backoff_s=0.05,
    )
    c = creds()
    return OpenApiGateway(
        settings,
        c,
        TokenManager(c, TokenStore(tmp_path / "tokens.json")),
        symbol="XAUUSD",
        clock_ns=lambda: NOW_NS,
    )


@pytest.fixture
async def gw(broker: WireBroker, tmp_path: Path) -> AsyncIterator[OpenApiGateway]:
    g = make_gateway(broker, tmp_path)
    await g.connect()
    yield g
    await g.close()


def pts(price: str) -> int:
    """Price -> Open API 1e-5 integer points."""
    return int(Decimal(price) * 100_000)


async def quote(broker: WireBroker, gw: OpenApiGateway, bid: str, ask: str) -> Tick:
    await broker.server.push(broker.spot(pts(bid), pts(ask), ts_ms=1_796_000_000_000))
    await wait_until(lambda: gw.last_tick is not None and gw.last_tick.bid == Decimal(bid))
    assert gw.last_tick is not None
    return gw.last_tick


def intent(
    order_type: OrderType = OrderType.LIMIT,
    side: Side = Side.BUY,
    lots: str = "0.01",
    price: str | None = "2640.00",
    sl: str = "2630.00",
    tp: str = "2660.00",
    ttl_ms: int = 30_000,
) -> OrderIntent:
    sig = Signal(
        strategy_id="momentum_v1",
        ts_ns=NOW_NS,
        side=side,
        order_type=order_type,
        limit_price=Decimal(price) if price is not None else None,
        sl=Decimal(sl),
        tp=Decimal(tp),
        ttl_ms=ttl_ms,
        confidence=0.5,
        reason="test",
    )
    return OrderIntent(
        client_order_id=uuid.uuid4(),
        signal=sig,
        side=side,
        order_type=order_type,
        lots=Decimal(lots),
        limit_price=sig.limit_price,
        sl=sig.sl,
        tp=sig.tp,
        ttl_ms=ttl_ms,
        label="xau-exec",
    )


def sent(broker: WireBroker, cls: type[Message]) -> list[Message]:
    return [m for m, _ in broker.server.received if isinstance(m, cls)]


async def next_report(it: AsyncIterator[ExecutionReport | AccountState]) -> ExecutionReport:
    async with asyncio.timeout(10):
        while True:
            ev = await anext(it)
            if isinstance(ev, ExecutionReport):
                return ev


# ---------------------------------------------------------------------- connect / spec


async def test_is_a_broker_gateway(gw: OpenApiGateway) -> None:
    assert isinstance(gw, BrokerGateway)


async def test_spec_built_from_broker_data(gw: OpenApiGateway) -> None:
    spec = await gw.symbol_spec("XAUUSD")
    assert spec.symbol_id == SYMBOL_ID
    assert spec.contract_size == Decimal(100)
    assert (spec.min_lots, spec.step_lots, spec.max_lots) == (
        Decimal("0.01"),
        Decimal("0.01"),
        Decimal(50),
    )
    assert spec.commission_per_lot_side == Decimal("3.5")
    assert [(t.notional_upto, t.leverage) for t in spec.leverage_tiers] == [
        (Decimal(1_000_000), 500),
        (Decimal(10) ** 15, 200),
    ]
    assert spec.schedule[0].start_s == 23 * 3600
    assert gw.account_id == ACCOUNT
    assert gw.can_trade
    with pytest.raises(ValueError, match="configured for XAUUSD"):
        await gw.symbol_spec("EURUSD")


async def test_spots_subscribed_with_timestamps(broker: WireBroker, gw: OpenApiGateway) -> None:
    subs = sent(broker, oa.ProtoOASubscribeSpotsReq)
    assert len(subs) == 1
    assert subs[0].subscribeToSpotTimestamp  # type: ignore[attr-defined]


# ---------------------------------------------------------------------- ticks


async def test_tick_stream_merges_partial_spots(broker: WireBroker, gw: OpenApiGateway) -> None:
    it = gw.subscribe_ticks(SYMBOL_ID)
    await broker.server.push(broker.spot(pts("2650.00"), None, 1_796_000_000_000))  # no ask yet
    await broker.server.push(broker.spot(None, pts("2650.30"), 1_796_000_000_100))
    await broker.server.push(broker.spot(pts("2650.10"), None, 1_796_000_000_200))
    async with asyncio.timeout(10):
        t1 = await anext(it)
        t2 = await anext(it)
    assert (t1.bid, t1.ask) == (Decimal("2650.00"), Decimal("2650.30"))
    assert t1.ts_ns == 1_796_000_000_100 * 10**6
    assert (t2.bid, t2.ask) == (Decimal("2650.10"), Decimal("2650.30"))


async def test_crossed_quote_is_skipped(broker: WireBroker, gw: OpenApiGateway) -> None:
    await broker.server.push(broker.spot(pts("2650.50"), pts("2650.00")))  # crossed
    await broker.server.push(broker.spot(pts("2650.00"), pts("2650.20")))
    await wait_until(lambda: gw.last_tick is not None)
    assert gw.crossed_quotes == 1
    assert gw.last_tick is not None
    assert gw.last_tick.ask == Decimal("2650.20")


# ---------------------------------------------------------------------- placing orders


async def test_limit_order_wire_format(broker: WireBroker, gw: OpenApiGateway) -> None:
    it = gw.events()
    i = intent()
    await gw.place(i)
    rep = await next_report(it)
    req = sent(broker, oa.ProtoOANewOrderReq)[0]
    assert req.orderType == model.LIMIT  # type: ignore[attr-defined]
    assert req.tradeSide == model.BUY  # type: ignore[attr-defined]
    assert req.volume == 100  # type: ignore[attr-defined]
    assert req.limitPrice == 2640.0  # type: ignore[attr-defined]
    assert (req.stopLoss, req.takeProfit) == (2630.0, 2660.0)  # type: ignore[attr-defined]
    assert req.timeInForce == model.GOOD_TILL_DATE  # type: ignore[attr-defined]
    assert req.expirationTimestamp == NOW_NS // 10**6 + 30_000  # type: ignore[attr-defined]
    assert req.clientOrderId == str(i.client_order_id)  # type: ignore[attr-defined]
    assert req.comment == "momentum_v1"  # type: ignore[attr-defined]
    assert req.label == "xau-exec"  # type: ignore[attr-defined]
    assert not req.HasField("relativeStopLoss")
    assert rep.state is OrderState.ACCEPTED
    assert rep.client_order_id == i.client_order_id
    assert rep.exec_id is not None
    assert rep.exec_id.startswith("oa:ORDER_ACCEPTED:")
    assert rep.ack_latency_ms is not None


async def test_market_order_uses_relative_sltp_from_quote(
    broker: WireBroker, gw: OpenApiGateway
) -> None:
    await quote(broker, gw, "2650.00", "2650.20")
    await gw.place(intent(OrderType.MARKET, price=None, sl="2640.20", tp="2670.70"))
    await wait_until(lambda: len(sent(broker, oa.ProtoOANewOrderReq)) == 1)
    req = sent(broker, oa.ProtoOANewOrderReq)[0]
    assert req.orderType == model.MARKET  # type: ignore[attr-defined]
    assert req.relativeStopLoss == 1_000_000  # 10.00  # type: ignore[attr-defined]
    assert req.relativeTakeProfit == 2_050_000  # 20.50  # type: ignore[attr-defined]
    assert not req.HasField("stopLoss")
    assert not req.HasField("expirationTimestamp")


async def test_sell_market_uses_bid(broker: WireBroker, gw: OpenApiGateway) -> None:
    await quote(broker, gw, "2650.00", "2650.20")
    await gw.place(intent(OrderType.MARKET, Side.SELL, price=None, sl="2655.00", tp="2640.00"))
    await wait_until(lambda: len(sent(broker, oa.ProtoOANewOrderReq)) == 1)
    req = sent(broker, oa.ProtoOANewOrderReq)[0]
    assert req.relativeStopLoss == 500_000  # type: ignore[attr-defined]
    assert req.relativeTakeProfit == 1_000_000  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"sl": "2645.00"}, "BUY needs"),  # SL above the limit price
        ({"tp": "2635.00"}, "BUY needs"),
        ({"side": Side.SELL, "sl": "2630.00", "tp": "2650.00"}, "SELL needs"),
        ({"lots": "0.015"}, "volume"),
        ({"lots": "51"}, "outside"),
        ({"price": "2640.005"}, "decimals"),
    ],
)
async def test_local_refusals_send_nothing(
    broker: WireBroker, gw: OpenApiGateway, kwargs: dict[str, object], match: str
) -> None:
    with pytest.raises(TradingNotPermitted, match=match):
        await gw.place(intent(**kwargs))  # type: ignore[arg-type]
    assert sent(broker, oa.ProtoOANewOrderReq) == []


async def test_market_without_quote_is_refused(broker: WireBroker, gw: OpenApiGateway) -> None:
    with pytest.raises(TradingNotPermitted, match="no quote"):
        await gw.place(intent(OrderType.MARKET, price=None))
    assert sent(broker, oa.ProtoOANewOrderReq) == []


async def test_view_only_token_cannot_place(broker: WireBroker, tmp_path: Path) -> None:
    broker.scope = model.SCOPE_VIEW
    g = make_gateway(broker, tmp_path)
    await g.connect()
    try:
        assert not g.can_trade
        with pytest.raises(TradingNotPermitted, match="SCOPE_VIEW"):
            await g.place(intent())
        assert sent(broker, oa.ProtoOANewOrderReq) == []
    finally:
        await g.close()


async def test_place_when_disconnected_raises_not_connected(
    broker: WireBroker, tmp_path: Path
) -> None:
    g = make_gateway(broker, tmp_path)
    with pytest.raises(NotConnected):
        await g.place(intent())


# ---------------------------------------------------------------------- execution events


async def test_fills_partial_then_full_and_dedupe(broker: WireBroker, gw: OpenApiGateway) -> None:
    it = gw.events()
    i = intent()
    await gw.place(i)
    acc = await next_report(it)
    oid, pid = acc.broker_order_id, acc.position_id
    assert oid is not None
    assert pid is not None
    coid = str(i.client_order_id)
    part = oa.ProtoOAExecutionEvent(
        ctidTraderAccountId=ACCOUNT,
        executionType=model.ORDER_PARTIAL_FILL,
        order=broker.order(
            oid, client_order_id=coid, volume=200, executed=100, position_id=pid, price=2640.0
        ),
        deal=broker.deal(1, oid, pid, price=2640.0),
    )
    await broker.server.push(part)
    await broker.server.push(part)  # duplicate delivery
    full = oa.ProtoOAExecutionEvent(
        ctidTraderAccountId=ACCOUNT,
        executionType=model.ORDER_FILLED,
        order=broker.order(
            oid, client_order_id=coid, volume=200, executed=200, position_id=pid, price=2640.05
        ),
        deal=broker.deal(2, oid, pid, price=2640.1),
    )
    await broker.server.push(full)
    r1 = await next_report(it)
    r2 = await next_report(it)
    assert (r1.state, r1.filled_lots, r1.fill_price) == (
        OrderState.PARTIALLY_FILLED,
        Decimal("0.01"),
        Decimal("2640.00"),
    )
    assert r1.exec_id == "oa:deal:1"
    assert (r2.state, r2.filled_lots, r2.fill_price) == (
        OrderState.FILLED,
        Decimal("0.02"),
        Decimal("2640.05"),  # VWAP from order.executionPrice
    )
    assert r2.exec_id == "oa:deal:2"
    assert r1.ack_latency_ms is None  # only the first report carries ack latency


async def test_full_close_reports_closed_with_opening_id(
    broker: WireBroker, gw: OpenApiGateway
) -> None:
    it = gw.events()
    i = intent()
    await gw.place(i)
    acc = await next_report(it)
    oid, pid = acc.broker_order_id, acc.position_id
    assert oid is not None
    assert pid is not None
    close = oa.ProtoOAExecutionEvent(
        ctidTraderAccountId=ACCOUNT,
        executionType=model.ORDER_FILLED,
        order=broker.order(777, side=model.SELL, executed=100, position_id=pid, closing=True),
        deal=broker.deal(9, 777, pid, side=model.SELL, price=2660.0, closed_volume=100),
        position=broker.position(pid, status=model.POSITION_STATUS_CLOSED),
    )
    await broker.server.push(close)
    r = await next_report(it)
    assert r.state is OrderState.CLOSED
    assert r.client_order_id == i.client_order_id
    assert r.position_id == pid
    assert r.fill_price == Decimal("2660.00")
    assert r.filled_lots == Decimal("0.01")
    assert r.error is None


async def test_partial_close_and_stop_out(broker: WireBroker, gw: OpenApiGateway) -> None:
    it = gw.events()
    pos_id = 31337  # opened outside this process: no known origin
    partial = oa.ProtoOAExecutionEvent(
        ctidTraderAccountId=ACCOUNT,
        executionType=model.ORDER_FILLED,
        order=broker.order(
            800, side=model.SELL, executed=100, position_id=pos_id, closing=True, stop_out=True
        ),
        deal=broker.deal(10, 800, pos_id, side=model.SELL, closed_volume=100),
        position=broker.position(pos_id, volume=100),
    )
    await broker.server.push(partial)
    r = await next_report(it)
    assert r.state is OrderState.FILLED
    assert r.client_order_id == uuid.uuid5(GATEWAY_NAMESPACE, "order:800")
    assert r.error == "SMART_STOP_OUT"
    full = oa.ProtoOAExecutionEvent(
        ctidTraderAccountId=ACCOUNT,
        executionType=model.ORDER_FILLED,
        order=broker.order(801, side=model.SELL, executed=100, position_id=pos_id, closing=True),
        deal=broker.deal(11, 801, pos_id, side=model.SELL, closed_volume=100),
        position=broker.position(pos_id, status=model.POSITION_STATUS_CLOSED),
    )
    await broker.server.push(full)
    r2 = await next_report(it)
    assert r2.state is OrderState.CLOSED
    assert r2.client_order_id == uuid.uuid5(GATEWAY_NAMESPACE, f"position:{pos_id}")


async def test_order_error_event_becomes_rejected(broker: WireBroker, gw: OpenApiGateway) -> None:
    def reject(_m: Message, cid: str | None) -> list[tuple[Message, str | None]]:
        return [
            (
                oa.ProtoOAOrderErrorEvent(
                    ctidTraderAccountId=ACCOUNT, errorCode="NOT_ENOUGH_MONEY", description="margin"
                ),
                cid,
            )
        ]

    broker.server.handlers[oa.ProtoOANewOrderReq] = reject
    it = gw.events()
    i = intent()
    await gw.place(i)
    r = await next_report(it)
    assert r.state is OrderState.REJECTED
    assert r.client_order_id == i.client_order_id
    assert r.error == "NOT_ENOUGH_MONEY: margin"
    assert r.exec_id is not None
    assert r.exec_id.startswith("oa:err:")
    assert r.exec_id.endswith(":NOT_ENOUGH_MONEY")


async def test_error_res_for_placement_becomes_rejected(
    broker: WireBroker, gw: OpenApiGateway
) -> None:
    broker.server.handlers[oa.ProtoOANewOrderReq] = lambda _m, cid: [
        (oa.ProtoOAErrorRes(errorCode="TRADING_BAD_VOLUME", description="v"), cid)
    ]
    it = gw.events()
    i = intent()
    await gw.place(i)
    r = await next_report(it)
    assert (r.state, r.error) == (OrderState.REJECTED, "TRADING_BAD_VOLUME: v")


async def test_rejected_execution_event(broker: WireBroker, gw: OpenApiGateway) -> None:
    it = gw.events()
    i = intent()

    def reject(m: Message, cid: str | None) -> list[tuple[Message, str | None]]:
        order = broker.order(0, client_order_id=m.clientOrderId)  # type: ignore[attr-defined]
        ev = oa.ProtoOAExecutionEvent(
            ctidTraderAccountId=ACCOUNT,
            executionType=model.ORDER_REJECTED,
            order=order,
            errorCode="MARKET_CLOSED",
        )
        return [(ev, cid)]

    broker.server.handlers[oa.ProtoOANewOrderReq] = reject
    await gw.place(i)
    r = await next_report(it)
    assert (r.state, r.error, r.broker_order_id) == (OrderState.REJECTED, "MARKET_CLOSED", None)
    assert r.exec_id is not None
    assert r.exec_id.startswith(f"oa:ORDER_REJECTED:{i.client_order_id}:")


# ---------------------------------------------------------------------- requests that raise


async def test_cancel_success_and_not_found(broker: WireBroker, gw: OpenApiGateway) -> None:
    broker.orders.append(broker.order(4444, client_order_id=str(uuid.uuid4())))
    it = gw.events()
    await gw.cancel(4444)
    r = await next_report(it)
    assert (r.state, r.broker_order_id) == (OrderState.CANCELLED, 4444)
    with pytest.raises(OpenApiError) as ei:
        await gw.cancel(1)
    assert ei.value.error_code == "ORDER_NOT_FOUND"


async def test_amend_sltp_wire_and_error(broker: WireBroker, gw: OpenApiGateway) -> None:
    await gw.amend_sltp(55, Decimal("2645.00"), Decimal("2675.50"))
    req = sent(broker, oa.ProtoOAAmendPositionSLTPReq)[0]
    assert (req.positionId, req.stopLoss, req.takeProfit) == (55, 2645.0, 2675.5)  # type: ignore[attr-defined]
    with pytest.raises(TradingNotPermitted):
        await gw.amend_sltp(55, Decimal(0), Decimal(1))
    broker.server.handlers[oa.ProtoOAAmendPositionSLTPReq] = lambda _m, cid: [
        (oa.ProtoOAErrorRes(errorCode="TRADING_BAD_STOPS", description="x"), cid)
    ]
    with pytest.raises(OpenApiError, match="TRADING_BAD_STOPS"):
        await gw.amend_sltp(55, Decimal("2645.00"), Decimal("2675.50"))


async def test_close_position_full_uses_broker_volume(
    broker: WireBroker, gw: OpenApiGateway
) -> None:
    broker.positions.append(broker.position(77, volume=300))
    await gw.close_position(77)
    req = sent(broker, oa.ProtoOAClosePositionReq)[0]
    assert (req.positionId, req.volume) == (77, 300)  # type: ignore[attr-defined]
    await gw.close_position(77, Decimal("0.01"))
    assert sent(broker, oa.ProtoOAClosePositionReq)[1].volume == 100  # type: ignore[attr-defined]
    with pytest.raises(OpenApiError, match="POSITION_NOT_FOUND"):
        await gw.close_position(78)


# ---------------------------------------------------------------------- reconcile / account


async def test_reconcile_maps_positions_and_orders(broker: WireBroker, gw: OpenApiGateway) -> None:
    coid = uuid.uuid4()
    broker.positions += [
        broker.position(1, sl=None, tp=None),
        broker.position(2, side=model.SELL, price=2651.25, label="xau-exec:abc"),
    ]
    broker.upnl_cents = {1: -150, 2: 75}
    broker.orders += [
        broker.order(10, client_order_id=str(coid), limit_price=2600.0, volume=200, executed=100),
        broker.order(11, order_type=model.STOP_LOSS_TAKE_PROFIT, position_id=2),
        broker.order(12, client_order_id="not-a-uuid", limit_price=2601.0),
    ]
    positions, orders = await gw.reconcile()
    p1, p2 = sorted(positions, key=lambda p: p.position_id)
    assert (p1.sl, p1.tp) == (None, None)  # unprotected: risk raises UNPROTECTED_POSITION
    assert p1.unrealized_pnl == Decimal("-1.50")
    assert (p2.side, p2.entry_price, p2.sl, p2.tp) == (
        Side.SELL,
        Decimal("2651.25"),
        Decimal("2640.00"),
        Decimal("2670.00"),
    )
    assert p2.strategy_id == "momentum_v1"
    assert p2.label == "xau-exec:abc"
    assert p1.label is None
    assert [o.broker_order_id for o in orders] == [10, 12]
    o10 = orders[0]
    assert (o10.client_order_id, o10.lots, o10.price, o10.state) == (
        coid,
        Decimal("0.01"),
        Decimal("2600.00"),
        OrderState.PARTIALLY_FILLED,
    )
    assert orders[1].client_order_id is None


async def test_account_state_from_broker_with_placeholder_baselines(
    broker: WireBroker, gw: OpenApiGateway
) -> None:
    broker.positions.append(broker.position(1, used_margin=530))
    broker.upnl_cents = {1: 250}
    st = await gw.account_state()
    assert st.balance == Decimal("125.00")
    assert st.equity == Decimal("127.50")
    assert st.margin_used == Decimal("5.30")
    assert st.free_margin == Decimal("122.20")
    assert st.margin_level_pct is not None
    assert st.margin_level_pct.quantize(Decimal("0.01")) == Decimal("2405.66")
    # baselines are the portfolio's job; the gateway only fills placeholders
    assert st.start_capital == st.day_start_equity == st.peak_equity == st.equity


async def test_account_state_emitted_after_fill(broker: WireBroker, gw: OpenApiGateway) -> None:
    it = gw.events()
    fill = oa.ProtoOAExecutionEvent(
        ctidTraderAccountId=ACCOUNT,
        executionType=model.ORDER_FILLED,
        order=broker.order(1, executed=100, position_id=2, client_order_id=str(uuid.uuid4())),
        deal=broker.deal(3, 1, 2),
    )
    await broker.server.push(fill)
    seen: list[object] = []
    async with asyncio.timeout(10):
        while not any(isinstance(x, AccountState) for x in seen):
            seen.append(await anext(it))
    assert isinstance(seen[0], ExecutionReport)


async def test_expected_margin_is_the_larger_side(gw: OpenApiGateway) -> None:
    m = await gw.expected_margin(SYMBOL_ID, Decimal("0.01"))
    assert m == Decimal("53.00")  # fake: buy = volume*53 cents, sell = volume*52 cents
    with pytest.raises(ValueError, match="unknown symbol"):
        await gw.expected_margin(1, Decimal("0.01"))


# ---------------------------------------------------------------------- reconnect


async def test_reconnect_reloads_spec_and_resubscribes(
    broker: WireBroker, gw: OpenApiGateway
) -> None:
    await broker.server.drop_all()
    await wait_until(lambda: len(sent(broker, oa.ProtoOASubscribeSpotsReq)) == 2)
    await wait_until(lambda: gw.connected)
    assert len(sent(broker, oa.ProtoOASymbolByIdReq)) == 2
    assert len(sent(broker, oa.ProtoOAAccountAuthReq)) == 2


async def test_close_ends_streams(broker: WireBroker, tmp_path: Path) -> None:
    g = make_gateway(broker, tmp_path)
    await g.connect()
    ticks = g.subscribe_ticks(SYMBOL_ID)
    events = g.events()
    await g.close()
    async with asyncio.timeout(10):
        assert [t async for t in ticks] == []
        assert [e async for e in events] == []


async def test_overlong_label_is_refused_not_truncated(
    broker: WireBroker, gw: OpenApiGateway
) -> None:
    i = intent().model_copy(update={"label": "x" * 101})
    with pytest.raises(TradingNotPermitted, match="label"):
        await gw.place(i)
    assert sent(broker, oa.ProtoOANewOrderReq) == []


async def test_spec_carries_min_commission(gw: OpenApiGateway) -> None:
    spec = await gw.symbol_spec("XAUUSD")
    assert spec.min_commission_per_side == Decimal("0.1")


# ---------------------------------------------------------------------- deal history (ADR-017)


def wire_deal(
    broker: WireBroker,
    deal_id: int,
    ts_ms: int,
    *,
    closing: bool = False,
    symbol: int = SYMBOL_ID,
    status: int = model.FILLED,
) -> model.ProtoOADeal:
    d = broker.deal(deal_id, 500 + deal_id, 77, ts_ms=ts_ms, closed_volume=100 if closing else None)
    d.symbolId = symbol
    d.dealStatus = status
    d.commission = -4  # 0.04 charged
    d.moneyDigits = 2
    d.label = "momentum_v1:abc"
    return d


@pytest.mark.parametrize("truncate", ["newest", "oldest"])
async def test_deals_since_maps_filters_and_pages(
    broker: WireBroker, gw: OpenApiGateway, truncate: str
) -> None:
    now_ms = NOW_NS // 10**6
    deals = [wire_deal(broker, i, now_ms - 10_000 + i * 100) for i in range(1, 6)]
    deals.append(wire_deal(broker, 6, now_ms - 5_000, closing=True))
    deals.append(wire_deal(broker, 7, now_ms - 4_000, symbol=1))  # other symbol
    deals.append(wire_deal(broker, 8, now_ms - 3_000, status=model.REJECTED))

    def serve(m: Message, cid: str | None) -> list[tuple[Message, str | None]]:
        rows = [d for d in deals if m.fromTimestamp <= d.executionTimestamp <= m.toTimestamp]  # type: ignore[attr-defined]
        rows.sort(key=lambda d: d.executionTimestamp)
        page = rows[-3:] if truncate == "newest" else rows[:3]  # either end, undocumented
        res = oa.ProtoOADealListRes(ctidTraderAccountId=ACCOUNT, deal=page, hasMore=len(rows) > 3)
        return [(res, cid)]

    broker.server.handlers[oa.ProtoOADealListReq] = serve
    out = await gw.deals_since((now_ms - 60_000) * 10**6)
    assert [d.deal_id for d in out] == [1, 2, 3, 4, 5, 6]  # chronological, filtered
    first, closing = out[0], out[-1]
    assert (first.lots, first.price, first.commission) == (D("0.01"), D("2650.50"), D("-0.04"))
    assert first.label == "momentum_v1:abc"
    assert not first.closes_position
    assert first.gross_pnl is None
    assert closing.closes_position
    assert (closing.gross_pnl, closing.swap) == (D("0.50"), D("0.00"))
    assert len(sent(broker, oa.ProtoOADealListReq)) > 1  # paged


async def test_deals_since_splits_into_week_windows(broker: WireBroker, gw: OpenApiGateway) -> None:
    broker.server.handlers[oa.ProtoOADealListReq] = lambda _m, cid: [
        (oa.ProtoOADealListRes(ctidTraderAccountId=ACCOUNT, hasMore=False), cid)
    ]
    await gw.deals_since(NOW_NS - 20 * 86_400 * 10**9)
    reqs = sent(broker, oa.ProtoOADealListReq)
    assert len(reqs) == 3
    assert all(r.toTimestamp - r.fromTimestamp <= 7 * 86_400_000 for r in reqs)  # type: ignore[attr-defined]


async def test_symbol_spec_refetches_every_call(broker: WireBroker, gw: OpenApiGateway) -> None:
    n0 = len(sent(broker, oa.ProtoOASymbolByIdReq))
    s1 = await gw.symbol_spec("XAUUSD")
    broker.symbol.maxVolume = 1_000_000  # the broker changes a limit
    broker.symbol.preciseTradingCommissionRate = 400_000_000
    s2 = await gw.symbol_spec("XAUUSD")
    assert len(sent(broker, oa.ProtoOASymbolByIdReq)) == n0 + 2
    assert (s1.max_lots, s2.max_lots) == (D(50), D(100))
    assert s2.commission_per_lot_side == D(4)


async def test_symbol_spec_cached_while_disconnected(broker: WireBroker, tmp_path: Path) -> None:
    g = make_gateway(broker, tmp_path)
    with pytest.raises(NotConnected):
        await g.symbol_spec("XAUUSD")  # nothing loaded yet
    await g.connect()
    first = await g.symbol_spec("XAUUSD")
    await g.close()
    assert await g.symbol_spec("XAUUSD") == first
