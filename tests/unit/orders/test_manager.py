from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

import pytest

from engine.contracts import (
    LatencySample,
    OrderState,
    OrderType,
    RiskAction,
    RiskActionKind,
    RiskEvent,
    RiskEventKind,
    Side,
    Topic,
)
from engine.orders.manager import SubmitResult, make_label
from tests.fakes.factories import make_intent
from tests.fakes.fake_broker import DisconnectAt, OrderScript, RejectVia
from tests.unit.orders.harness import Harness, make_harness

D = Decimal


@pytest.fixture
async def h(tmp_path: Path) -> AsyncIterator[Harness]:
    harness = await make_harness(tmp_path)
    yield harness
    await harness.close()
    assert harness.broker.violations == []  # BRIEF §6.1/§12: no resend without reconcile


def states(h: Harness, n: int = 1) -> list[OrderState]:
    coid = make_intent(n=n).client_order_id
    return [r.state for r in h.reports() if r.client_order_id == coid]


def test_make_label_is_unique_and_short() -> None:
    i = make_intent()
    label = make_label("momentum_v1" * 10, i.client_order_id)
    assert len(label) <= 100
    assert i.client_order_id.hex in label


# ---------------------------------------------------------------------- happy path


async def test_market_order_fills_and_portfolio_sees_it(h: Harness) -> None:
    intent = make_intent()
    assert await h.om.submit(intent) is SubmitResult.SENT
    await h.until(lambda: len(h.pf.positions) == 1)
    order = h.om.orders[intent.client_order_id]
    assert order.state is OrderState.FILLED
    assert order.filled_lots == D("0.01")
    pos = h.pf.positions[0]
    assert pos.label == intent.label
    assert (pos.sl, pos.tp) == (intent.sl, intent.tp)
    assert OrderState.FILLED in states(h)
    assert any(i == intent for i in h.of(Topic.ORDER_INTENT))
    stages = {s.stage for s in h.of(Topic.LATENCY) if isinstance(s, LatencySample)}
    assert {"signal_to_send", "send_to_fill"} <= stages


async def test_duplicate_client_id_and_identical_signal_are_never_resent(h: Harness) -> None:
    intent = make_intent()
    assert await h.om.submit(intent) is SubmitResult.SENT
    assert await h.om.submit(intent) is SubmitResult.DUPLICATE
    clone = intent.model_copy(update={"client_order_id": make_intent(n=99).client_order_id})
    assert await h.om.submit(clone) is SubmitResult.DUPLICATE  # same Signal
    assert h.broker.received_count[intent.client_order_id] == 1
    assert len(h.broker.received_intents) == 1


async def test_label_collision_refused(h: Harness) -> None:
    a = make_intent(n=1)
    b = make_intent(n=2).model_copy(update={"label": a.label})
    assert await h.om.submit(a) is SubmitResult.SENT
    assert await h.om.submit(b) is SubmitResult.REFUSED_LOCAL
    assert len(h.broker.received_intents) == 1


async def test_local_gateway_refusal_is_reported(h: Harness) -> None:
    bad = make_intent(sl="2660.00", tp="2670.00")  # BUY with SL above the ask
    assert await h.om.submit(bad) is SubmitResult.REFUSED_LOCAL
    rej = [r for r in h.reports() if r.client_order_id == bad.client_order_id]
    assert rej[-1].state is OrderState.REJECTED
    assert rej[-1].error is not None
    assert rej[-1].error.startswith("REFUSED_LOCAL")
    assert h.broker.received_intents == []


async def test_blocked_entries_and_expiry(h: Harness) -> None:
    await h.om.execute(
        RiskAction(kind=RiskActionKind.BLOCK_ENTRIES, position_id=None, reason="spread")
    )
    assert await h.om.submit(make_intent(n=1)) is SubmitResult.REFUSED_BLOCKED
    h.broker.advance(6_000)  # block expires unless the action is repeated
    assert await h.om.submit(make_intent(n=2)) is SubmitResult.SENT


# ---------------------------------------------------------------------- unknown outcomes


async def test_disconnect_before_broker_nothing_sent_then_recovers(h: Harness) -> None:
    h.broker.script_next(OrderScript(disconnect=DisconnectAt.BEFORE_BROKER))
    i1 = make_intent(n=1)
    assert await h.om.submit(i1) is SubmitResult.NOT_CONNECTED
    assert h.broker.received_intents == []
    await h.until(lambda: h.session.ready)
    assert await h.om.submit(make_intent(n=2)) is SubmitResult.SENT


@pytest.mark.parametrize(
    "mode", [DisconnectAt.AFTER_BROKER_RAISE, DisconnectAt.AFTER_BROKER_SILENT]
)
async def test_outcome_unknown_is_resolved_by_label_never_resent(
    h: Harness, mode: DisconnectAt
) -> None:
    h.broker.script_next(OrderScript(disconnect=mode))
    i1 = make_intent(n=1)
    first = await h.om.submit(i1)
    if mode is DisconnectAt.AFTER_BROKER_SILENT:
        assert first is SubmitResult.SENT  # place() returned, but no ack will ever come
        h.broker.advance(2_500)
        await h.om.check_timers()  # ack timeout -> outcome unknown
    else:
        assert first is SubmitResult.OUTCOME_UNKNOWN
    order = h.om.orders[i1.client_order_id]
    assert order.outcome_unknown or not h.session.ready
    # while unresolved nothing new may be sent
    blocked = await h.om.submit(make_intent(n=2))
    assert blocked in (SubmitResult.REFUSED_BLOCKED, SubmitResult.NOT_CONNECTED)
    await h.until(lambda: h.session.ready and not order.outcome_unknown, 5)
    assert order.state is OrderState.FILLED  # attributed to the broker position by label
    assert order.position_id == h.pf.positions[0].position_id
    assert h.broker.received_count[i1.client_order_id] == 1


async def test_uncorrelated_rejection_is_declared_lost_after_two_reconciles(h: Harness) -> None:
    h.broker.script_next(
        OrderScript(reject="NOT_ENOUGH_MONEY", reject_via=RejectVia.ORDER_ERROR_UNCORRELATED)
    )
    i1 = make_intent(n=1)
    assert await h.om.submit(i1) is SubmitResult.SENT
    h.broker.advance(2_500)
    await h.om.check_timers()
    order = h.om.orders[i1.client_order_id]
    assert order.outcome_unknown
    await h.until(lambda: order.missed_reconciles >= 1)
    h.broker.advance(1_500)  # past lost_grace_s
    await h.until(lambda: order.state is OrderState.REJECTED, 5)
    assert order.error == "LOST_AFTER_RECONCILE"
    assert h.broker.received_count[i1.client_order_id] == 1
    assert await h.om.submit(make_intent(n=2)) is SubmitResult.SENT


@pytest.mark.parametrize("via", [RejectVia.EXECUTION_EVENT, RejectVia.ORDER_ERROR])
async def test_broker_rejection(h: Harness, via: RejectVia) -> None:
    h.broker.script_next(OrderScript(reject="NOT_ENOUGH_MONEY", reject_via=via))
    i1 = make_intent()
    await h.om.submit(i1)
    await h.until(lambda: h.om.orders[i1.client_order_id].state is OrderState.REJECTED)
    assert "NOT_ENOUGH_MONEY" in (h.om.orders[i1.client_order_id].error or "")


# ---------------------------------------------------------------------- delivery quirks


async def test_duplicated_and_reordered_events(h: Harness) -> None:
    h.broker.script_next(
        OrderScript(duplicate=True, reorder="reverse", fills=(D("0.01"), D("0.01")))
    )
    i1 = make_intent(lots="0.02")
    await h.om.submit(i1)
    await h.until(lambda: h.om.orders[i1.client_order_id].state is OrderState.FILLED)
    reps = [r for r in h.reports() if r.client_order_id == i1.client_order_id]
    ids = [r.exec_id for r in reps]
    assert len(ids) == len(set(ids))  # duplicates dropped before publishing
    assert h.om.orders[i1.client_order_id].filled_lots == D("0.02")


async def test_limit_partial_fills_then_ttl_backstop(tmp_path: Path) -> None:
    h = await make_harness(tmp_path, broker_side_expiry=False)
    try:
        h.broker.script_next(OrderScript(fills=(D("0.01"),)))
        i1 = make_intent(
            Side.BUY, OrderType.LIMIT, lots="0.03", limit_price="2649.00", ttl_ms=5_000
        )
        await h.om.submit(i1)
        h.broker.tick("2648.80", "2649.00", dt_ms=100)  # one chunk fills
        order = h.om.orders[i1.client_order_id]
        await h.until(lambda: order.state is OrderState.PARTIALLY_FILLED)
        assert order.filled_lots == D("0.01")
        h.broker.advance(6_500)  # past ttl + grace; broker does not expire it
        await h.om.check_timers()
        await h.until(lambda: order.state is OrderState.CANCELLED)
        assert order.filled_lots == D("0.01")  # the filled part stays a protected position
        await h.until(lambda: len(h.pf.positions) == 1)
        assert h.pf.positions[0].sl == i1.sl
    finally:
        await h.close()


# ---------------------------------------------------------------------- protection & actions


async def test_unprotected_position_is_repaired_from_intent(h: Harness) -> None:
    h.broker.script_next(OrderScript(attach_sltp=False))
    i1 = make_intent()
    await h.om.submit(i1)
    await h.until(
        lambda: any(
            isinstance(e, RiskEvent) and e.kind is RiskEventKind.UNPROTECTED_POSITION
            for e in h.of(Topic.RISK_EVENT)
        )
    )
    await h.until(lambda: h.broker.positions_view()[0].sl == i1.sl)
    assert h.broker.positions_view()[0].tp == i1.tp


async def test_unknown_unprotected_position_is_closed(h: Harness) -> None:
    pid = h.broker.seed_position(Side.BUY, "0.01", "2650.00")  # foreign, no SL/TP
    h.session.request_reconcile("test")
    await h.until(lambda: not any(p.position_id == pid for p in h.broker.positions_view()))
    kinds = {e.kind for e in h.of(Topic.RISK_EVENT) if isinstance(e, RiskEvent)}
    assert {RiskEventKind.RECONCILE_MISMATCH, RiskEventKind.UNPROTECTED_POSITION} <= kinds


async def test_close_all_is_idempotent(h: Harness) -> None:
    for n in (1, 2):
        await h.om.submit(make_intent(n=n))
    await h.until(lambda: len(h.pf.positions) == 2)
    action = RiskAction(kind=RiskActionKind.CLOSE_ALL, position_id=None, reason="daily limit")
    await h.om.execute(action)
    await h.om.execute(action)  # level-triggered repeat: no extra requests
    closes = [name for _, name in h.broker.requests if name == "close_position"]
    assert len(closes) == 2
    await h.until(lambda: h.broker.positions_view() == [] and h.pf.positions == [])


async def test_cancel_all(h: Harness) -> None:
    i1 = make_intent(Side.BUY, OrderType.LIMIT, limit_price="2600.00", sl="2590.00", tp="2620.00")
    await h.om.submit(i1)
    await h.until(lambda: h.om.orders[i1.client_order_id].state is OrderState.ACCEPTED)
    await h.om.execute(RiskAction(kind=RiskActionKind.CANCEL_ALL, position_id=None, reason="x"))
    await h.until(lambda: h.om.orders[i1.client_order_id].state is OrderState.CANCELLED)
    assert h.broker.working_orders_view() == []


async def test_kill_action_without_switch_blocks(h: Harness) -> None:
    await h.om.execute(RiskAction(kind=RiskActionKind.KILL, position_id=None, reason="dd"))
    assert h.om.killed
    assert await h.om.submit(make_intent()) is SubmitResult.REFUSED_BLOCKED


# ------------------------------------------------------------- in-flight entries (risk wiring)


async def test_in_flight_entries_until_acknowledged(h: Harness) -> None:
    h.broker.script_next(OrderScript(ack_delay_ms=500))
    i1 = make_intent(Side.BUY, OrderType.LIMIT, limit_price="2600.00", sl="2590.00", tp="2620.00")
    await h.om.submit(i1)
    placeholders = h.om.in_flight_entries()
    assert len(placeholders) == 1
    w = placeholders[0]
    assert (w.broker_order_id, w.client_order_id, w.state, w.lots) == (
        0,
        i1.client_order_id,
        OrderState.SENT,
        i1.lots,
    )
    h.broker.advance(600)
    await h.until(lambda: h.om.orders[i1.client_order_id].state is OrderState.ACCEPTED)
    assert h.om.in_flight_entries() == []


async def test_cancel_in_flight_entry_on_acknowledgement(h: Harness) -> None:
    h.broker.script_next(OrderScript(ack_delay_ms=500))
    i1 = make_intent(Side.BUY, OrderType.LIMIT, limit_price="2600.00", sl="2590.00", tp="2620.00")
    await h.om.submit(i1)
    await h.om.execute(RiskAction(kind=RiskActionKind.CANCEL_ALL, position_id=None, reason="lock"))
    order = h.om.orders[i1.client_order_id]
    assert order.cancel_on_ack

    def progressed() -> bool:
        h.broker.advance(100)  # the fake delays ACCEPTED and CANCELLED deliveries alike
        return order.state is OrderState.CANCELLED

    await h.until(progressed)
    assert h.broker.working_orders_view() == []


# ------------------------------------------------------------- deal-history resolution (ADR-017)


async def test_trade_opened_and_closed_during_outage_is_resolved_from_deals(h: Harness) -> None:
    from engine.contracts import ClosedTrade

    h.broker.script_next(OrderScript(disconnect=DisconnectAt.AFTER_BROKER_SILENT))
    i1 = make_intent(n=1, sl="2640.00", tp="2670.00")
    assert await h.om.submit(i1) is SubmitResult.SENT
    h.broker.tick("2639.50", "2639.70", dt_ms=500)  # SL hit while we are disconnected
    h.broker.advance(2_500)
    await h.om.check_timers()  # no ack -> outcome unknown -> reconcile + deals
    order = h.om.orders[i1.client_order_id]
    await h.until(lambda: order.state is OrderState.CLOSED)
    assert order.error is None  # not LOST
    await h.until(lambda: any(isinstance(t, ClosedTrade) for t in h.of(Topic.TRADE_CLOSED)))
    trades = [t for t in h.of(Topic.TRADE_CLOSED) if isinstance(t, ClosedTrade)]
    assert len(trades) == 1
    assert trades[0].pnl_net < 0
    assert h.broker.received_count[i1.client_order_id] == 1  # never re-sent
    nxt = make_intent(n=2, sl="2630.00", tp="2650.00")  # valid around the new price
    assert await h.om.submit(nxt) is SubmitResult.SENT  # unblocked


async def test_refused_deal_history_falls_back_to_lost_rule(h: Harness) -> None:
    from engine.transport.errors import OpenApiError

    async def refuse(_ts: int) -> list[object]:
        raise OpenApiError("ProtoOADealListReq", "CH_ACCESS_TOKEN_INVALID")

    h.broker.deals_since = refuse  # type: ignore[assignment,method-assign]
    h.broker.script_next(OrderScript(reject="X", reject_via=RejectVia.ORDER_ERROR_UNCORRELATED))
    i1 = make_intent(n=1)
    await h.om.submit(i1)
    h.broker.advance(2_500)
    await h.om.check_timers()
    order = h.om.orders[i1.client_order_id]
    await h.until(lambda: order.missed_reconciles >= 1)
    h.broker.advance(1_500)
    await h.until(lambda: order.state is OrderState.REJECTED)
    assert order.error == "LOST_AFTER_RECONCILE"


# ------------------------------------------------------------- ORDER_REJECTED risk events (Wave 3)


def rejected_events(h: Harness) -> list[RiskEvent]:
    return [
        e
        for e in h.of(Topic.RISK_EVENT)
        if isinstance(e, RiskEvent) and e.kind is RiskEventKind.ORDER_REJECTED
    ]


async def test_broker_rejection_publishes_one_order_rejected_event(h: Harness) -> None:
    # duplicated delivery AND two channels (execution event + correlated order error)
    h.broker.script_next(OrderScript(reject="NOT_ENOUGH_MONEY", duplicate=True))
    i1 = make_intent()
    await h.om.submit(i1)
    await h.until(lambda: h.om.orders[i1.client_order_id].state is OrderState.REJECTED)
    await h.until(lambda: bool(rejected_events(h)))
    evs = rejected_events(h)
    assert len(evs) == 1
    from engine.contracts import Severity

    assert evs[0].severity is Severity.WARN
    assert str(i1.client_order_id) in evs[0].message
    assert "NOT_ENOUGH_MONEY" in evs[0].message


async def test_local_refusal_and_not_connected_each_publish_one_warning(h: Harness) -> None:
    from engine.contracts import Severity

    bad = make_intent(n=1, sl="2660.00", tp="2670.00")  # refused by the gateway, never sent
    assert await h.om.submit(bad) is SubmitResult.REFUSED_LOCAL
    assert await h.om.submit(bad) is SubmitResult.DUPLICATE  # no second event
    h.broker.script_next(OrderScript(disconnect=DisconnectAt.BEFORE_BROKER))
    i2 = make_intent(n=2)
    assert await h.om.submit(i2) is SubmitResult.NOT_CONNECTED
    evs = rejected_events(h)
    assert len(evs) == 2
    assert all(e.severity is Severity.WARN for e in evs)
    assert str(bad.client_order_id) in evs[0].message
    assert "NOT_CONNECTED" in evs[1].message


async def test_lost_order_is_a_critical_rejection(h: Harness) -> None:
    from engine.contracts import Severity

    h.broker.script_next(OrderScript(reject="X", reject_via=RejectVia.ORDER_ERROR_UNCORRELATED))
    i1 = make_intent(n=1)
    await h.om.submit(i1)
    h.broker.advance(2_500)
    await h.om.check_timers()
    order = h.om.orders[i1.client_order_id]
    await h.until(lambda: order.missed_reconciles >= 1)
    h.broker.advance(1_500)
    await h.until(lambda: order.state is OrderState.REJECTED)
    evs = rejected_events(h)
    assert len(evs) == 1
    assert evs[0].severity is Severity.CRITICAL
    assert "LOST_AFTER_RECONCILE" in evs[0].message


async def test_cancelled_and_expired_orders_publish_no_rejection(tmp_path: Path) -> None:
    h = await make_harness(tmp_path)
    try:
        far = dict(limit_price="2600.00", sl="2590.00", tp="2620.00")
        i1 = make_intent(Side.BUY, OrderType.LIMIT, n=1, **far)  # type: ignore[arg-type]
        i2 = make_intent(Side.BUY, OrderType.LIMIT, n=2, ttl_ms=1_000, **far)  # type: ignore[arg-type]
        await h.om.submit(i1)
        await h.om.submit(i2)
        await h.until(lambda: h.om.orders[i1.client_order_id].state is OrderState.ACCEPTED)
        await h.om.cancel_order(h.om.orders[i1.client_order_id].broker_order_id or 0, "test")
        h.broker.advance(2_000)  # broker-side GTD expiry of i2
        await h.until(lambda: h.om.orders[i1.client_order_id].state is OrderState.CANCELLED)
        await h.until(lambda: h.om.orders[i2.client_order_id].state is OrderState.EXPIRED)
        assert rejected_events(h) == []
    finally:
        await h.close()
