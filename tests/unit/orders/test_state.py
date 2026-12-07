from __future__ import annotations

import itertools
from decimal import Decimal

import pytest

from engine.contracts import ExecutionReport, OrderState
from engine.orders.state import ManagedOrder, apply_report
from tests.fakes.factories import make_intent

D = Decimal


def rep(
    state: OrderState, filled: str = "0", price: str | None = None, **kw: object
) -> ExecutionReport:
    intent = make_intent()
    return ExecutionReport(
        client_order_id=intent.client_order_id,
        broker_order_id=kw.get("oid", 7),  # type: ignore[arg-type]
        position_id=kw.get("pid"),  # type: ignore[arg-type]
        state=state,
        filled_lots=D(filled),
        fill_price=None if price is None else D(price),
        ts_ns=1,
        send_ts_ns=None,
        ack_latency_ms=None,
        error=kw.get("error"),  # type: ignore[arg-type]
    )


def fresh() -> ManagedOrder:
    return ManagedOrder(intent=make_intent(), state=OrderState.SENT, outcome_unknown=True)


def test_happy_path_and_cumulative_fills() -> None:
    o = fresh()
    apply_report(o, rep(OrderState.ACCEPTED))
    assert (o.state, o.acked, o.outcome_unknown) == (OrderState.ACCEPTED, True, False)
    apply_report(o, rep(OrderState.PARTIALLY_FILLED, "0.01", "2650.10", pid=9))
    apply_report(o, rep(OrderState.FILLED, "0.02", "2650.15", pid=9))
    assert (o.state, o.filled_lots, o.fill_price, o.position_id) == (
        OrderState.FILLED,
        D("0.02"),
        D("2650.15"),
        9,
    )
    apply_report(o, rep(OrderState.CLOSED, "0.02", "2660.00", pid=9))
    assert o.state is OrderState.CLOSED
    assert o.history == [
        OrderState.ACCEPTED,
        OrderState.PARTIALLY_FILLED,
        OrderState.FILLED,
        OrderState.CLOSED,
    ]


def test_never_moves_backwards_under_any_order() -> None:
    reports = [
        rep(OrderState.ACCEPTED),
        rep(OrderState.PARTIALLY_FILLED, "0.01", "1"),
        rep(OrderState.FILLED, "0.02", "1"),
    ]
    for perm in itertools.permutations(reports):
        o = fresh()
        for r in perm:
            apply_report(o, r)
        assert o.state is OrderState.FILLED
        assert o.filled_lots == D("0.02")


def test_reject_only_before_ack_or_fill() -> None:
    o = fresh()
    apply_report(o, rep(OrderState.REJECTED, error="NOT_ENOUGH_MONEY"))
    assert (o.state, o.error) == (OrderState.REJECTED, "NOT_ENOUGH_MONEY")
    o2 = fresh()
    apply_report(o2, rep(OrderState.ACCEPTED))
    t = apply_report(o2, rep(OrderState.REJECTED))
    assert o2.state is OrderState.ACCEPTED
    assert t.note is not None


@pytest.mark.parametrize("end", [OrderState.CANCELLED, OrderState.EXPIRED])
def test_partial_then_cancel_keeps_fill_and_can_close(end: OrderState) -> None:
    o = fresh()
    apply_report(o, rep(OrderState.PARTIALLY_FILLED, "0.01", "1", pid=3))
    apply_report(o, rep(end, "0.01"))
    assert (o.state, o.filled_lots) == (end, D("0.01"))
    apply_report(o, rep(OrderState.FILLED, "0.02", "1"))  # late fill raises lots only
    assert (o.state, o.filled_lots) == (end, D("0.02"))
    apply_report(o, rep(OrderState.CLOSED, "0.02", "2", pid=3))
    assert o.state is OrderState.CLOSED


def test_closed_is_final() -> None:
    o = fresh()
    apply_report(o, rep(OrderState.CLOSED, "0.01", "1", pid=3))
    for s in (OrderState.ACCEPTED, OrderState.FILLED, OrderState.CANCELLED, OrderState.REJECTED):
        apply_report(o, rep(s, "0.01"))
        assert o.state is OrderState.CLOSED
