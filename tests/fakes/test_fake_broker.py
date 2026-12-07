"""Self-tests for the fake Open API broker (owner: qa-verifier, T1.18)."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from engine.contracts import (
    AccountState,
    BrokerGateway,
    ExecutionReport,
    LeverageTier,
    OrderState,
    OrderType,
    Side,
)
from engine.transport.errors import (
    BrokerError,
    ConnectionLost,
    NotConnected,
    OpenApiError,
    TradingNotPermitted,
)
from tests.fakes.factories import cid, make_intent, make_signal
from tests.fakes.fake_broker import (
    BrokerDisconnectedError,
    ConnectionLostError,
    DisconnectAt,
    FakeBroker,
    NotConnectedError,
    OrderScript,
    RateLimitedError,
    RejectVia,
    RequestRejectedError,
    TokenExpiredError,
)
from tests.fakes.specs import xauusd_spec

D = Decimal


async def ready(**kwargs: object) -> FakeBroker:
    broker = FakeBroker(**kwargs)  # type: ignore[arg-type]
    await broker.connect()
    await broker.reconcile()
    return broker


def states(reports: list[ExecutionReport]) -> list[OrderState]:
    return [r.state for r in reports]


# ------------------------------------------------------------------- basics


def test_implements_broker_gateway_protocol() -> None:
    assert isinstance(FakeBroker(), BrokerGateway)


def test_errors_are_the_real_gateway_types() -> None:
    """The order manager catches one exception set for both gateways (transport/errors)."""
    assert issubclass(NotConnectedError, NotConnected)
    assert issubclass(ConnectionLostError, ConnectionLost)
    assert not issubclass(NotConnectedError, ConnectionLost)  # nothing sent vs unknown
    for cls in (RequestRejectedError, TokenExpiredError, RateLimitedError):
        assert issubclass(cls, OpenApiError)
        assert issubclass(cls, BrokerError)
    err = RateLimitedError("place", "too many")
    assert (err.request, err.error_code) == ("place", "REQUEST_FREQUENCY_EXCEEDED")
    assert err.code == err.error_code
    assert TokenExpiredError("place").error_code == "CH_ACCESS_TOKEN_INVALID"


async def test_requests_require_a_connection() -> None:
    broker = FakeBroker()
    with pytest.raises(BrokerDisconnectedError):
        await broker.account_state()
    with pytest.raises(NotConnected):  # engine.transport.errors type: nothing was sent
        await broker.place(make_intent())


async def test_symbol_spec_and_expected_margin() -> None:
    broker = await ready()
    spec = await broker.symbol_spec("XAUUSD")
    assert spec.contract_size == D(100)
    # 0.01 lot x 100 oz x 2650.20 ask / leverage 100
    assert await broker.expected_margin(spec.symbol_id, D("0.01")) == D("26.50")
    with pytest.raises(RequestRejectedError) as exc:
        await broker.symbol_spec("EURUSD")
    assert exc.value.code == "SYMBOL_NOT_FOUND"


async def test_tiered_leverage_is_piecewise() -> None:
    tiers = [
        LeverageTier(notional_upto=D(10_000), leverage=500),
        LeverageTier(notional_upto=D(10) ** 12, leverage=100),
    ]
    broker = await ready(spec=xauusd_spec(tiers=tiers))
    # notional 26502: 10000/500 + 16502/100 = 20 + 165.02
    assert await broker.expected_margin(41, D("0.10")) == D("185.02")


# ------------------------------------------------------------------- fills


async def test_market_buy_fills_with_sl_tp_attached() -> None:
    broker = await ready()
    await broker.place(make_intent(Side.BUY, lots="0.01"))
    events = broker.drain_events()
    reports = [e for e in events if isinstance(e, ExecutionReport)]
    assert states(reports) == [OrderState.ACCEPTED, OrderState.FILLED]
    assert isinstance(events[-1], AccountState)
    acc, fill = reports
    assert acc.exec_id is not None
    assert acc.exec_id.startswith("oa:ORDER_ACCEPTED:")
    assert fill.exec_id is not None
    assert fill.exec_id.startswith("oa:deal:")
    assert fill.client_order_id == cid(1)
    assert (fill.filled_lots, fill.fill_price) == (D("0.01"), D("2650.20"))
    (pos,) = broker.positions_view()
    assert (pos.sl, pos.tp, pos.lots, pos.strategy_id) == (
        D("2640.00"),
        D("2670.00"),
        D("0.01"),
        "test",
    )
    assert fill.position_id == pos.position_id
    # commission 0.035 -> 0.04; unrealised at bid: -0.20 x 0.01 x 100
    acct = broker.account_view()
    assert acct.balance == D("124.96")
    assert acct.equity == D("124.76")
    assert acct.margin_used == D("26.50")


async def test_market_slippage_is_adverse() -> None:
    broker = await ready()
    broker.script_next(OrderScript(slippage=D("0.30")), OrderScript(slippage=D("0.30")))
    await broker.place(make_intent(Side.BUY, n=1))
    await broker.place(make_intent(Side.SELL, sl="2660.00", tp="2630.00", n=2))
    fills = [r for r in broker.drain_reports() if r.state is OrderState.FILLED]
    assert [f.fill_price for f in fills] == [D("2650.50"), D("2649.70")]


async def test_market_sltp_are_relative_to_the_actual_fill() -> None:
    """Open API: absolute SL/TP are not supported for MARKET orders; the gateway sends
    relativeStopLoss/relativeTakeProfit, so slippage shifts the absolute levels."""
    broker = await ready()
    broker.script_next(OrderScript(slippage=D("0.30")))
    await broker.place(make_intent(Side.BUY, sl="2640.00", tp="2670.00"))  # ref = ask 2650.20
    (pos,) = broker.positions_view()
    assert pos.entry_price == D("2650.50")
    assert (pos.sl, pos.tp) == (D("2640.30"), D("2670.30"))  # same distances from the fill


async def test_limit_rests_then_fills_only_when_price_reaches_it() -> None:
    broker = await ready()
    await broker.place(make_intent(Side.BUY, OrderType.LIMIT, limit_price="2649.00", sl="2640.00"))
    assert states(broker.drain_reports()) == [OrderState.ACCEPTED]
    assert len(broker.working_orders_view()) == 1
    broker.tick("2649.30", "2649.50", dt_ms=100)
    assert broker.drain_reports() == []
    broker.tick("2648.80", "2649.00", dt_ms=100)
    (fill,) = broker.drain_reports()
    assert (fill.state, fill.fill_price) == (OrderState.FILLED, D("2649.00"))
    assert broker.working_orders_view() == []


async def test_partial_fills_are_cumulative_and_sltp_cover_filled_volume() -> None:
    broker = await ready(balance=D(1000))
    broker.script_next(OrderScript(fills=(D("0.02"), D("0.03"))))
    await broker.place(make_intent(Side.BUY, OrderType.LIMIT, "0.05", limit_price="2649.00"))
    broker.drain_events()
    broker.tick("2648.80", "2649.00", dt_ms=100)
    (p1,) = broker.drain_reports()
    assert (p1.state, p1.filled_lots) == (OrderState.PARTIALLY_FILLED, D("0.02"))
    (pos,) = broker.positions_view()
    assert (pos.lots, pos.sl, pos.tp) == (D("0.02"), D("2640.00"), D("2670.00"))
    (wo,) = broker.working_orders_view()
    assert (wo.lots, wo.state) == (D("0.03"), OrderState.PARTIALLY_FILLED)

    broker.tick("2648.60", "2648.80", dt_ms=100)
    (p2,) = broker.drain_reports()
    assert (p2.state, p2.filled_lots) == (OrderState.FILLED, D("0.05"))
    assert p1.exec_id != p2.exec_id
    (pos,) = broker.positions_view()
    assert pos.lots == D("0.05")
    assert pos.sl == D("2640.00")
    # VWAP of 0.02 @ 2649.00 and 0.03 @ 2648.80
    assert p2.fill_price == D("2648.88")


async def test_partial_fill_then_cancel_leaves_a_protected_position() -> None:
    broker = await ready(balance=D(1000))
    broker.script_next(OrderScript(fills=(D("0.02"),)))
    await broker.place(make_intent(Side.BUY, OrderType.LIMIT, "0.05", limit_price="2649.00"))
    broker.tick("2648.80", "2649.00", dt_ms=100)
    broker.tick("2648.60", "2648.80", dt_ms=100)  # liquidity exhausted: no more fills
    (wo,) = broker.working_orders_view()
    await broker.cancel(wo.broker_order_id)
    last = broker.drain_reports()[-1]
    assert (last.state, last.filled_lots) == (OrderState.CANCELLED, D("0.02"))
    (pos,) = broker.positions_view()
    assert pos.lots == D("0.02")
    assert pos.sl is not None
    assert pos.tp is not None


async def test_market_partial_fill_remainder_is_cancelled_ioc() -> None:
    broker = await ready()
    broker.script_next(OrderScript(fills=(D("0.01"),)))
    await broker.place(make_intent(lots="0.03"))
    reports = broker.drain_reports()
    assert states(reports) == [
        OrderState.ACCEPTED,
        OrderState.PARTIALLY_FILLED,
        OrderState.CANCELLED,
    ]
    assert reports[-1].filled_lots == D("0.01")


async def test_stop_order_triggers_with_slippage() -> None:
    broker = await ready()
    broker.script_next(OrderScript(slippage=D("0.10")))
    await broker.place(
        make_intent(Side.BUY, OrderType.STOP, limit_price="2652.00", sl="2645.00", tp="2660.00")
    )
    broker.tick("2651.90", "2652.10", dt_ms=100)
    fill = broker.drain_reports()[-1]
    assert (fill.state, fill.fill_price) == (OrderState.FILLED, D("2652.20"))


# --------------------------------------------------------------- rejections


async def test_reject_via_execution_event() -> None:
    broker = await ready()
    broker.script_next(OrderScript(reject="NOT_ENOUGH_MONEY"))
    await broker.place(make_intent())
    (rep,) = broker.drain_reports()
    assert rep.state is OrderState.REJECTED
    assert rep.broker_order_id is None
    assert rep.client_order_id == cid(1)
    assert rep.error is not None
    assert rep.error.startswith("NOT_ENOUGH_MONEY")
    assert rep.exec_id is not None
    assert rep.exec_id.startswith(f"oa:ORDER_REJECTED:{cid(1)}:")


async def test_reject_via_order_error_is_keyed_by_client_msg_id() -> None:
    broker = await ready()
    broker.script_next(OrderScript(reject="TRADING_BAD_VOLUME", reject_via=RejectVia.ORDER_ERROR))
    await broker.place(make_intent())
    (rep,) = broker.drain_reports()
    assert rep.state is OrderState.REJECTED
    assert rep.exec_id == "oa:err:fake-msg-1:TRADING_BAD_VOLUME"


async def test_uncorrelated_order_error_delivers_nothing() -> None:
    broker = await ready()
    broker.script_next(
        OrderScript(reject="TRADING_BAD_STOPS", reject_via=RejectVia.ORDER_ERROR_UNCORRELATED)
    )
    await broker.place(make_intent())
    broker.advance(10_000)
    assert broker.drain_events() == []
    assert broker.uncorrelated_errors == [("fake-msg-1", "TRADING_BAD_STOPS")]
    assert await broker.reconcile() == ([], [])


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"lots": "0.015"}, "TRADING_BAD_VOLUME"),
        ({"lots": "0.001"}, "TRADING_BAD_VOLUME"),
        ({"lots": "51"}, "TRADING_BAD_VOLUME"),
        ({"sl": "2655.00"}, "TRADING_BAD_STOPS"),  # BUY with SL above the entry
        ({"tp": "2645.00"}, "TRADING_BAD_STOPS"),  # BUY with TP below the entry
        ({"lots": "0.05"}, "NOT_ENOUGH_MONEY"),  # 132.51 margin > 125 free
    ],
)
async def test_broker_side_validation(kwargs: dict[str, str], code: str) -> None:
    broker = await ready(local_validation=False)
    await broker.place(make_intent(**kwargs))  # type: ignore[arg-type]
    (rep,) = broker.drain_reports()
    assert rep.state is OrderState.REJECTED
    assert rep.error is not None
    assert rep.error.startswith(code)
    assert broker.positions_view() == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"lots": "0.015"},
        {"lots": "0.001"},
        {"lots": "51"},
        {"sl": "2655.00"},
        {"tp": "2645.00"},
        {"sl": "2640.005"},  # more decimals than the symbol's 2 digits
        {"sl": "2650.20"},  # BUY MARKET: SL exactly at the ask is refused (strict)
        {"tp": "2650.20"},  # BUY MARKET: TP exactly at the ask is refused (strict)
        {"lots": "0.0100001"},  # not an exact multiple of the step
    ],
)
async def test_gateway_refuses_invalid_orders_locally(kwargs: dict[str, str]) -> None:
    """Mirrors the real gateway: TradingNotPermitted, nothing sent, no resend violation."""
    broker = await ready()
    with pytest.raises(TradingNotPermitted):
        await broker.place(make_intent(**kwargs))  # type: ignore[arg-type]
    assert broker.received_intents == []
    assert broker.drain_events() == []
    assert "place" not in {name for _, name in broker.requests}
    await broker.place(make_intent())  # the same client_order_id, now valid: not a resend
    assert broker.violations == []


@pytest.mark.parametrize(
    ("order_type", "side", "kwargs"),
    [
        (OrderType.MARKET, Side.SELL, {"sl": "2660.00", "tp": "2650.00"}),  # TP at the bid
        (OrderType.MARKET, Side.SELL, {"sl": "2650.00", "tp": "2640.00"}),  # SL at the bid
        (OrderType.LIMIT, Side.BUY, {"limit_price": "2649.00", "sl": "2649.00"}),
        (OrderType.LIMIT, Side.SELL, {"limit_price": "2651.00", "tp": "2651.00"}),
    ],
)
async def test_sl_or_tp_at_the_reference_price_is_refused(
    order_type: OrderType, side: Side, kwargs: dict[str, str]
) -> None:
    """Strict inequalities, as in the real gateway: BUY sl < ref < tp, SELL tp < ref < sl;
    ref = limit price, or ask (BUY) / bid (SELL) for MARKET."""
    buy = {"sl": "2640.00", "tp": "2670.00"}
    defaults = buy if side is Side.BUY else {"sl": "2660.00", "tp": "2640.00"}
    broker = await ready()
    with pytest.raises(TradingNotPermitted):
        await broker.place(make_intent(side, order_type, **{**defaults, **kwargs}))  # type: ignore[arg-type]
    assert broker.received_intents == []


async def test_market_closed_rejects() -> None:
    broker = await ready()
    broker.market_open = False
    await broker.place(make_intent())
    (rep,) = broker.drain_reports()
    assert rep.error is not None
    assert rep.error.startswith("MARKET_CLOSED")


# ------------------------------------------------------ delays, order, duplicates


async def test_delayed_ack_arrives_after_fill_and_reconcile_sees_truth() -> None:
    broker = await ready()
    broker.script_next(OrderScript(ack_delay_ms=500, fill_delay_ms=0))
    await broker.place(make_intent())
    assert states(broker.drain_reports()) == [OrderState.FILLED]
    positions, _ = await broker.reconcile()
    assert len(positions) == 1
    broker.advance(499)
    assert broker.drain_reports() == []
    broker.advance(1)
    (ack,) = broker.drain_reports()
    assert ack.state is OrderState.ACCEPTED
    assert ack.ack_latency_ms == 500.0


async def test_reverse_reorders_within_a_batch() -> None:
    broker = await ready()
    broker.script_next(OrderScript(reorder="reverse"))
    await broker.place(make_intent())
    assert states(broker.drain_reports()) == [OrderState.FILLED, OrderState.ACCEPTED]


async def test_duplicate_delivers_same_exec_id_twice() -> None:
    broker = await ready()
    broker.script_next(OrderScript(duplicate=True))
    await broker.place(make_intent())
    reports = broker.drain_reports()
    ids = [r.exec_id for r in reports]
    assert len(ids) == 4
    assert len(set(ids)) == 2
    assert len(broker.positions_view()) == 1  # one fill on the broker side


async def test_redeliver_and_inject() -> None:
    broker = await ready()
    await broker.place(make_intent())
    fill = broker.drain_reports()[-1]
    assert fill.exec_id is not None
    broker.redeliver(fill.exec_id, delay_ms=100)
    assert broker.drain_reports() == []
    broker.advance(100)
    assert broker.drain_reports() == [fill]
    with pytest.raises(KeyError):
        broker.redeliver("oa:deal:999")


# ------------------------------------------------------------ disconnects


async def test_disconnect_before_broker_never_reaches_it() -> None:
    broker = await ready()
    broker.script_next(OrderScript(disconnect=DisconnectAt.BEFORE_BROKER))
    with pytest.raises(NotConnected):
        await broker.place(make_intent())
    assert broker.received_intents == []
    await broker.connect()
    assert await broker.reconcile() == ([], [])
    await broker.place(make_intent())  # same client_order_id, after reconcile: allowed
    assert broker.violations == []
    assert len(broker.positions_view()) == 1


async def test_disconnect_after_broker_raise_hides_a_real_fill() -> None:
    broker = await ready()
    broker.script_next(OrderScript(disconnect=DisconnectAt.AFTER_BROKER_RAISE))
    with pytest.raises(ConnectionLost):
        await broker.place(make_intent())
    assert broker.drain_events() == []
    assert {type(e) for e in broker.lost_events} >= {ExecutionReport}
    await broker.connect()
    positions, _ = await broker.reconcile()
    assert len(positions) == 1  # the broker filled it: a blind re-send would double up


@pytest.mark.parametrize(
    "where", [DisconnectAt.AFTER_BROKER_RAISE, DisconnectAt.AFTER_BROKER_SILENT]
)
async def test_lost_fill_is_attributed_to_its_intent_by_label(where: DisconnectAt) -> None:
    """ADR-014: Position.label = OrderIntent.label, so reconcile after a disconnect can tell
    the position came from the lost intent (and must not be re-sent, BRIEF §12)."""
    broker = await ready()
    pre = broker.seed_position(Side.BUY, "0.01", "2649.00", sl="2640.00", tp="2670.00")
    lost = make_intent(n=7)
    broker.script_next(OrderScript(disconnect=where))
    try:
        await broker.place(lost)
    except ConnectionLost:
        assert where is DisconnectAt.AFTER_BROKER_RAISE
    await broker.connect()
    positions, working = await broker.reconcile()
    by_label = {p.label: p for p in positions}
    assert lost.label in by_label
    match = by_label[lost.label]
    assert (match.lots, match.side, match.sl, match.tp) == (lost.lots, lost.side, lost.sl, lost.tp)
    assert next(p for p in positions if p.position_id == pre).label is None
    assert working == []


async def test_label_survives_partial_fills_and_working_orders_keep_client_id() -> None:
    broker = await ready(balance=D(1000))
    broker.script_next(OrderScript(fills=(D("0.02"),)))
    intent = make_intent(Side.BUY, OrderType.LIMIT, "0.05", limit_price="2649.00", n=3)
    await broker.place(intent)
    broker.tick("2648.80", "2649.00", dt_ms=100)
    positions, working = await broker.reconcile()
    assert [p.label for p in positions] == [intent.label]
    assert [w.client_order_id for w in working] == [intent.client_order_id]


async def test_minimum_commission_per_side() -> None:
    """ADR-014: cost per side = max(rate x lots, min_commission_per_side)."""
    broker = await ready(spec=xauusd_spec(min_commission_per_side=D("0.50")))
    await broker.place(make_intent(lots="0.01"))  # rate 3.50 x 0.01 = 0.035 < 0.50
    await broker.close_position(broker.positions_view()[0].position_id)
    assert [d.commission for d in broker.deals] == [D("0.50"), D("0.50")]
    assert broker.closed_trades[0].costs == D("1.00")


async def test_disconnect_after_broker_silent() -> None:
    broker = await ready()
    broker.script_next(OrderScript(disconnect=DisconnectAt.AFTER_BROKER_SILENT))
    await broker.place(make_intent())  # returns normally
    assert not broker.connected
    assert broker.drain_events() == []
    await broker.connect()
    positions, _ = await broker.reconcile()
    assert len(positions) == 1


async def test_naive_resend_is_flagged() -> None:
    broker = await ready()
    broker.script_next(OrderScript(disconnect=DisconnectAt.AFTER_BROKER_RAISE))
    with pytest.raises(ConnectionLost):
        await broker.place(make_intent())
    await broker.connect()
    await broker.place(make_intent())  # no reconcile, same client_order_id
    joined = " | ".join(broker.violations)
    assert "before reconcile" in joined
    assert "without reconcile" in joined
    assert "received client_order_id" in joined
    assert len(broker.positions_view()) == 2


async def test_resend_with_fresh_id_but_same_signal_is_flagged() -> None:
    broker = await ready()
    sig = make_signal()
    await broker.place(make_intent(n=1, signal=sig))
    await broker.place(make_intent(n=2, signal=sig))
    assert any("identical signal" in v for v in broker.violations)


async def test_events_are_lost_while_disconnected() -> None:
    broker = await ready()
    broker.script_next(OrderScript(ack_delay_ms=200, fill_delay_ms=200))
    await broker.place(make_intent())
    broker.disconnect()
    broker.advance(500)
    await broker.connect()
    assert broker.drain_events() == []
    assert len(broker.lost_events) >= 2


# ----------------------------------------------------------- auth and limits


async def test_token_expiry_and_refresh_on_connect() -> None:
    broker = await ready()
    broker.expire_token(after_requests=1)
    await broker.account_state()
    with pytest.raises(TokenExpiredError):
        await broker.account_state()
    with pytest.raises(OpenApiError, match="CH_ACCESS_TOKEN_INVALID"):
        await broker.place(make_intent())
    await broker.connect()  # re-auth with a refreshed token
    await broker.reconcile()
    await broker.account_state()


async def test_token_refresh_failure() -> None:
    broker = await ready()
    broker.expire_token()
    broker.refresh_fails = True
    with pytest.raises(TokenExpiredError):
        await broker.connect()


async def test_rate_limit_per_second_of_sim_time() -> None:
    broker = FakeBroker(rate_limit_per_s=5)
    await broker.connect()
    for _ in range(5):
        await broker.account_state()
    with pytest.raises(RateLimitedError):
        await broker.account_state()
    broker.advance(1_000)
    await broker.account_state()


# ---------------------------------------------------- broker-side SL/TP, stop-out


async def test_sl_trigger_closes_position_with_slippage() -> None:
    broker = await ready(sl_slippage=D("0.50"))
    await broker.place(make_intent(Side.BUY, sl="2640.00", tp="2670.00"))
    broker.drain_events()
    broker.tick("2639.90", "2640.10", dt_ms=100)
    closes = [r for r in broker.drain_reports() if r.state is OrderState.CLOSED]
    (close,) = closes
    assert close.client_order_id == cid(1)
    assert close.fill_price == D("2639.40")
    assert broker.positions_view() == []
    (trade,) = broker.closed_trades
    # (2639.40 - 2650.20) x 0.01 x 100 = -10.80 gross; costs 0.04 + 0.04
    assert (trade.pnl_gross, trade.costs, trade.pnl_net) == (D("-10.80"), D("0.08"), D("-10.88"))
    assert broker.deals[-1].reason == "sl"


async def test_tp_trigger_on_sell() -> None:
    broker = await ready()
    await broker.place(make_intent(Side.SELL, sl="2660.00", tp="2640.00"))
    broker.drain_events()
    broker.tick("2639.60", "2639.80", dt_ms=100)
    (close,) = [r for r in broker.drain_reports() if r.state is OrderState.CLOSED]
    assert close.fill_price == D("2639.80")  # gapped through the TP: filled at market
    assert broker.deals[-1].reason == "tp"


async def test_position_reported_without_sltp() -> None:
    broker = await ready()
    broker.script_next(OrderScript(attach_sltp=False))
    await broker.place(make_intent())
    positions, _ = await broker.reconcile()
    (pos,) = positions
    assert pos.sl is None
    assert pos.tp is None
    broker.tick("2600.00", "2600.20", dt_ms=100)  # far beyond the requested SL: nothing fires
    assert len(broker.positions_view()) == 1


async def test_strip_sltp_and_amend() -> None:
    broker = await ready()
    await broker.place(make_intent())
    (pos,) = broker.positions_view()
    broker.strip_sltp(pos.position_id)
    assert broker.positions_view()[0].sl is None
    with pytest.raises(RequestRejectedError) as exc:
        await broker.amend_sltp(pos.position_id, D("2655.00"), D("2670.00"))  # SL above bid
    assert exc.value.code == "TRADING_BAD_STOPS"
    broker.fail_next_amend = "TRADING_DISABLED"
    with pytest.raises(RequestRejectedError):
        await broker.amend_sltp(pos.position_id, D("2645.00"), D("2670.00"))
    await broker.amend_sltp(pos.position_id, D("2645.00"), D("2670.00"))
    assert broker.positions_view()[0].sl == D("2645.00")


async def test_smart_stop_out_closes_worst_position_partially() -> None:
    broker = await ready()
    await broker.place(make_intent(lots="0.04", sl="2600.00", tp="2700.00"))
    broker.drain_events()
    assert broker.account_view().margin_used == D("106.01")
    broker.tick("2632.00", "2632.20", dt_ms=100)
    (so,) = broker.stop_outs
    assert so.lots == D("0.01")
    assert so.margin_level_before < 50
    (pos,) = broker.positions_view()
    assert pos.lots == D("0.03")
    level = broker.margin_level()
    assert level is not None
    assert level >= 50
    stop_rep = [r for r in broker.drain_reports() if r.error == "SMART_STOP_OUT"]
    assert len(stop_rep) == 1
    assert stop_rep[0].state is OrderState.FILLED
    assert stop_rep[0].filled_lots == D("0.01")


async def test_margin_change_emits_account_and_can_stop_out() -> None:
    broker = await ready()
    await broker.place(make_intent(lots="0.04", sl="2600.00", tp="2700.00"))
    broker.drain_events()
    broker.set_leverage_tiers([LeverageTier(notional_upto=D(10) ** 12, leverage=20)])
    events = broker.drain_events()
    assert any(isinstance(e, AccountState) for e in events)
    assert broker.stop_outs  # 0.04 lot at 1:20 needs 530 margin on 125 equity
    level = broker.margin_level()
    assert level is None or level >= 50


async def test_adjust_balance_emits_account() -> None:
    broker = await ready()
    broker.adjust_balance("-5")
    (acct,) = broker.drain_events()
    assert isinstance(acct, AccountState)
    assert acct.balance == D(120)


# ------------------------------------------------------- expiry, cancel, close


async def test_broker_side_expiry_from_ttl() -> None:
    broker = await ready()
    await broker.place(
        make_intent(Side.BUY, OrderType.LIMIT, limit_price="2640.50", sl="2630.00", ttl_ms=1_000)
    )
    broker.drain_events()
    broker.advance(999)
    assert broker.drain_reports() == []
    broker.advance(1)
    (exp,) = broker.drain_reports()
    assert exp.state is OrderState.EXPIRED
    assert broker.working_orders_view() == []


async def test_cancel_of_a_filled_order_is_refused() -> None:
    broker = await ready()
    await broker.place(make_intent())
    fill = broker.drain_reports()[-1]
    assert fill.broker_order_id is not None
    with pytest.raises(RequestRejectedError) as exc:
        await broker.cancel(fill.broker_order_id)
    assert exc.value.code == "ORDER_NOT_FOUND"


async def test_close_position_partial_then_full() -> None:
    broker = await ready()
    await broker.place(make_intent(lots="0.03"))
    broker.drain_events()
    (pos,) = broker.positions_view()
    await broker.close_position(pos.position_id, D("0.01"))
    (part,) = broker.drain_reports()
    assert part.state is OrderState.FILLED
    assert part.client_order_id != cid(1)
    await broker.close_position(pos.position_id)
    (full,) = broker.drain_reports()
    assert (full.state, full.client_order_id, full.filled_lots) == (
        OrderState.CLOSED,
        cid(1),
        D("0.02"),
    )
    with pytest.raises(RequestRejectedError):
        await broker.close_position(pos.position_id)


async def test_one_closed_trade_per_fully_closed_position() -> None:
    """ADR-012: trade.closed is published once per fully closed position, so partial closes
    must not appear as separate trades (they would inflate loss streaks, BRIEF §5.2)."""
    broker = await ready()
    await broker.place(make_intent(lots="0.03"))
    (pos,) = broker.positions_view()
    await broker.close_position(pos.position_id, D("0.01"))
    assert broker.closed_trades == []
    broker.tick("2651.00", "2651.20", dt_ms=100)
    await broker.close_position(pos.position_id)
    (trade,) = broker.closed_trades
    assert trade.lots == D("0.03")
    # 0.01 closed at 2650.00 and 0.02 at 2651.00; entry 2650.20
    assert trade.exit == D("2650.67")
    assert trade.pnl_gross == D("-0.20") + D("1.60")
    assert trade.costs == D("0.10") + D("0.04") + D("0.07")  # open 0.105 -> 0.10 (half-even)
    assert trade.pnl_net == trade.pnl_gross - trade.costs


async def test_deals_since_reports_a_trade_made_while_disconnected() -> None:
    """ADR-017: deal history resolves an unknown outcome, including a trade that opened AND
    closed while the link was down (execution review X-1)."""
    broker = await ready()
    t0 = broker.now_ns
    broker.script_next(OrderScript(disconnect=DisconnectAt.AFTER_BROKER_SILENT))
    intent = make_intent(Side.BUY, sl="2640.00", tp="2670.00")
    await broker.place(intent)
    broker.tick("2639.00", "2639.20", dt_ms=100)  # SL hit while disconnected
    await broker.connect()
    positions, working = await broker.reconcile()
    assert (positions, working) == ([], [])  # reconcile alone cannot see it
    opening, closing = await broker.deals_since(t0)
    assert (opening.label, closing.label) == (intent.label, intent.label)
    assert opening.position_id == closing.position_id
    assert not opening.closes_position
    assert closing.closes_position
    assert opening.gross_pnl is None
    assert closing.gross_pnl is not None
    assert closing.gross_pnl < 0
    assert opening.commission == D("-0.04")  # negative = charged
    assert await broker.deals_since(closing.ts_ns + 1) == []


async def test_seeded_position_is_found_by_reconcile() -> None:
    broker = FakeBroker()
    pid = broker.seed_position(Side.SELL, "0.02", "2655.00", sl="2665.00", tp="2640.00")
    await broker.connect()
    positions, orders = await broker.reconcile()
    assert [p.position_id for p in positions] == [pid]
    assert orders == []
    assert positions[0].strategy_id is None


# ------------------------------------------------------------- streams, time


async def test_event_stream_iterates_and_ends_on_close() -> None:
    broker = await ready()
    await broker.place(make_intent())
    await broker.close()
    seen = [ev async for ev in broker.events()]
    assert len([e for e in seen if isinstance(e, ExecutionReport)]) == 2


async def test_tick_stream_and_disconnect_drop() -> None:
    broker = await ready()
    stream = broker.subscribe_ticks(41)
    t1 = broker.tick("2651.00", "2651.20", dt_ms=100)
    assert await asyncio.wait_for(anext(stream), 1) == t1
    broker.disconnect()
    broker.tick("2652.00", "2652.20", dt_ms=100)  # lost: not connected
    await broker.connect()
    t3 = broker.tick("2653.00", "2653.20", dt_ms=100)
    assert await asyncio.wait_for(anext(stream), 1) == t3


async def test_clock_skew_shifts_broker_timestamps() -> None:
    broker = await ready(clock_skew_ns=-250_000_000)
    t = broker.tick("2651.00", "2651.20", dt_ms=100)
    assert t.recv_ts_ns - t.ts_ns == 250_000_000


async def test_connect_after_close_opens_a_fresh_session_on_the_same_account() -> None:
    """An engine restart: Engine.stop() closes the client; the next connect() is a new
    session to the same broker account (state kept, fresh streams, reconcile required)."""
    broker = await ready()
    await broker.place(make_intent())
    old_events = broker.events()
    old_ticks = broker.subscribe_ticks(41)
    await broker.close()
    assert [e async for e in old_events] != []  # the old iterator ends (after its backlog)
    assert [t async for t in old_ticks] == []
    with pytest.raises(NotConnected):
        await broker.account_state()

    await broker.connect()
    assert broker.events() is not old_events
    await broker.place(make_intent(n=2))  # before reconcile: flagged
    assert any("before reconcile" in v for v in broker.violations)
    positions, _ = await broker.reconcile()
    assert len(positions) == 2
    new_ticks = broker.subscribe_ticks(41)
    t = broker.tick("2651.00", "2651.20", dt_ms=100)
    assert await asyncio.wait_for(anext(new_ticks), 1) == t
    assert any(isinstance(e, AccountState) for e in broker.drain_events())


async def test_time_cannot_go_backwards() -> None:
    broker = FakeBroker()
    with pytest.raises(ValueError, match="backwards"):
        broker.advance(-1)


async def test_floats_are_refused() -> None:
    broker = FakeBroker()
    with pytest.raises(TypeError):
        broker.tick(2650.0, 2650.2)  # type: ignore[arg-type]


async def _scenario(seed: int) -> list[object]:
    broker = await ready(seed=seed, random_slippage_max=D("0.50"))
    for i in range(1, 6):
        broker.script_next(
            OrderScript(reorder="shuffle", duplicate=i % 2 == 0, fills=(D("0.01"),) * 2)
        )
        await broker.place(make_intent(lots="0.02", n=i, sl="2600.00", tp="2700.00"))
        broker.tick(f"{2650 + i}.00", f"{2650 + i}.20", dt_ms=137)
    return [e.model_dump() for e in broker.drain_events()]


async def test_same_seed_same_events() -> None:
    assert await _scenario(7) == await _scenario(7)
    assert await _scenario(7) != await _scenario(8)
