"""Failing tests for docs/reviews/execution_review.md findings (owner: qa-verifier, T2.11).

Each test is ``xfail(strict=True)`` with the finding id and owner until the owner fixes it;
the marker is then removed. Uses broker-connectivity's component harness (order manager +
portfolio + session wired to the fake broker), i.e. the real execution code.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from engine.contracts import ClosedTrade, OrderState, RiskAction, RiskActionKind, Side, Topic
from engine.ops.kill_switch import KillSwitch
from engine.orders.manager import SubmitResult
from tests.fakes.factories import make_intent
from tests.fakes.fake_broker import DisconnectAt, OrderScript
from tests.unit.orders.harness import Harness, make_harness

# ------------------------------------------------------------------------------- X-1


@pytest.mark.xfail(
    strict=True, reason="X-1 (lead contract + broker-connectivity): no deal history on reconcile"
)
async def test_x1_trade_opened_and_closed_during_an_outage_is_not_declared_lost(
    tmp_path: Path,
) -> None:
    """BRIEF §5.2 (loss streak), §5.5 (after-cost Sharpe), §7 (live vs backtest). A MARKET
    order fills and its SL closes it while the link is down. Reconcile then shows neither a
    working order nor a position, so the order is declared LOST_AFTER_RECONCILE, although it
    traded and lost money, and no trade.closed is published: the cooldown and the Sharpe
    gate never see that loss."""
    h = await make_harness(tmp_path)
    try:
        h.broker.script_next(OrderScript(disconnect=DisconnectAt.AFTER_BROKER_SILENT))
        intent = make_intent(Side.BUY, n=1, sl="2640.00", tp="2670.00")
        assert await h.om.submit(intent) is SubmitResult.SENT
        h.broker.tick("2639.00", "2639.20", dt_ms=100)  # SL hit at the broker, link down
        assert len(h.broker.closed_trades) == 1  # it really traded (and lost)

        h.broker.advance(2_500)
        await h.om.check_timers()  # no ack -> outcome unknown -> reconcile
        order = h.om.orders[intent.client_order_id]
        await h.until(lambda: order.missed_reconciles >= 1 or order.terminal, 5)
        h.broker.advance(1_500)
        h.session.request_reconcile("qa: second look")
        await h.until(lambda: order.terminal, 5)

        assert order.error != "LOST_AFTER_RECONCILE", "it filled and closed at the broker"
        assert order.state is OrderState.CLOSED
        closed = [t for t in h.of(Topic.TRADE_CLOSED) if isinstance(t, ClosedTrade)]
        assert len(closed) == 1
        assert closed[0].pnl_net < 0
    finally:
        await h.close()
    assert h.broker.violations == []


# ------------------------------------------------------------------------------- X-3


def _switch(h: Harness, flag: Path) -> KillSwitch:
    return KillSwitch(
        flag,
        h.broker,
        h.om,
        h.bus,
        request_reconcile=h.session.request_reconcile,
        on_connection_error=h.session.connection_error,
        clock_ns=lambda: h.broker.now_ns,
        flat_timeout_s=5.0,
        poll_s=0.01,
    )


@pytest.mark.xfail(strict=True, reason="X-3 (broker-connectivity): kill latch never re-flattens")
async def test_x3_later_kill_actions_flatten_exposure_that_appears_after_the_kill(
    tmp_path: Path,
) -> None:
    """BRIEF §5.2 kill switch: close all positions; ADR-011: actions are level-triggered so
    the executor retries. After a completed kill the risk engine keeps emitting KILL, but the
    switch returns its cached result and never flattens again, so exposure that shows up
    later (a late fill the kill could not see, or a position opened outside the engine) stays
    open while the engine reports itself killed."""
    h = await make_harness(tmp_path)
    try:
        ks = _switch(h, tmp_path / "KILLED")
        await h.om.submit(make_intent(n=1))
        await h.until(lambda: len(h.broker.positions_view()) == 1)
        first = await ks.trigger("trailing drawdown", "risk")
        assert first.flat

        h.broker.seed_position(Side.BUY, "0.01", "2650.00", sl="2640.00", tp="2670.00")
        await h.om.execute(RiskAction(kind=RiskActionKind.KILL, position_id=None, reason="again"))
        await h.until(lambda: not h.broker.positions_view(), 1)
    finally:
        await h.close()
