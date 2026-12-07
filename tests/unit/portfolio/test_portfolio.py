from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

import pytest

from engine.contracts import (
    AccountState,
    ClosedTrade,
    ConnectionState,
    ConnectionStatus,
    OrderState,
    PositionsSnapshot,
    RiskEvent,
    RiskEventKind,
    Severity,
    Side,
    Topic,
)
from tests.fakes.factories import make_intent
from tests.unit.orders.harness import Harness, make_harness

D = Decimal


@pytest.fixture
async def h(tmp_path: Path) -> AsyncIterator[Harness]:
    harness = await make_harness(tmp_path)
    yield harness
    await harness.close()


def mismatches(h: Harness) -> list[RiskEvent]:
    return [
        e
        for e in h.of(Topic.RISK_EVENT)
        if isinstance(e, RiskEvent) and e.kind is RiskEventKind.RECONCILE_MISMATCH
    ]


async def test_startup_publishes_positions_account_and_connection(h: Harness) -> None:
    assert h.session.ready
    snaps = [p for p in h.of(Topic.POSITIONS) if isinstance(p, PositionsSnapshot)]
    accounts = [a for a in h.of(Topic.ACCOUNT) if isinstance(a, AccountState)]
    conns = [c for c in h.of(Topic.CONNECTION) if isinstance(c, ConnectionStatus)]
    assert snaps
    assert accounts
    assert accounts[-1].start_capital == D(125)
    assert conns[-1].state is ConnectionState.CONNECTED


async def test_startup_adopts_existing_positions_without_mismatch(tmp_path: Path) -> None:
    def seed(broker: object) -> None:
        broker.seed_position(Side.BUY, "0.01", "2650.00", sl="2640.00", tp="2670.00")  # type: ignore[attr-defined]

    h = await make_harness(tmp_path, before_start=seed)
    try:
        assert len(h.pf.positions) == 1  # adopted by the startup reconcile
        done = h.session.reconciles
        h.session.request_reconcile("again")
        await h.until(lambda: h.session.reconciles > done)  # the check really ran
        assert mismatches(h) == []
    finally:
        await h.close()


async def test_sl_hit_publishes_closed_trade_with_costs(h: Harness) -> None:
    intent = make_intent(sl="2640.00", tp="2670.00")
    await h.om.submit(intent)
    await h.until(lambda: len(h.pf.positions) == 1)
    entry = h.pf.positions[0].entry_price
    h.broker.tick("2639.50", "2639.70", dt_ms=500)  # through the SL
    await h.until(lambda: any(isinstance(t, ClosedTrade) for t in h.of(Topic.TRADE_CLOSED)))
    trade = next(t for t in h.of(Topic.TRADE_CLOSED) if isinstance(t, ClosedTrade))
    assert trade.side is Side.BUY
    assert trade.lots == D("0.01")
    assert trade.entry == entry
    assert trade.exit <= D("2640.00")
    expected_gross = (trade.exit - entry) * D("0.01") * h.pf.spec.contract_size
    assert trade.pnl_gross == expected_gross
    charged = sum(d.commission for d in h.broker.deals if d.position_id == trade.position_id)
    assert trade.costs == charged  # exact, from the deal history (ADR-017 / X-5)
    assert trade.pnl_net == trade.pnl_gross - trade.costs
    assert h.om.orders[intent.client_order_id].state is OrderState.CLOSED
    assert h.pf.recent_closed_trades() == [trade]
    await h.until(lambda: h.pf.positions == [])


async def test_closed_trade_published_once(h: Harness) -> None:
    from tests.fakes.fake_broker import OrderScript

    h.broker.script_next(OrderScript(duplicate=True))
    await h.om.submit(make_intent())
    await h.until(lambda: len(h.pf.positions) == 1)
    h.broker.tick("2639.50", "2639.70", dt_ms=500)
    await h.until(lambda: any(isinstance(t, ClosedTrade) for t in h.of(Topic.TRADE_CLOSED)))
    await h.until(lambda: h.pf.positions == [])  # the duplicate deliveries were processed too
    assert len([t for t in h.of(Topic.TRADE_CLOSED) if isinstance(t, ClosedTrade)]) == 1


async def test_foreign_position_is_a_critical_mismatch(h: Harness) -> None:
    h.broker.seed_position(Side.SELL, "0.02", "2650.00", sl="2660.00", tp="2640.00", label="manual")
    h.session.request_reconcile("test")
    await h.until(lambda: bool(mismatches(h)))
    assert mismatches(h)[0].severity is Severity.CRITICAL


async def test_position_vanished_while_events_lost_is_flagged_after_grace(h: Harness) -> None:
    await h.om.submit(make_intent())
    await h.until(lambda: len(h.pf.positions) == 1)
    h.broker.disconnect()  # the CLOSED report will be lost
    h.broker.tick("2639.50", "2639.70", dt_ms=500)  # SL hit while disconnected
    h.session.connection_error(ConnectionError("test drop"))
    await h.until(lambda: h.session.ready)
    assert len(h.pf.positions) == 1  # kept during the grace period: the report may be late
    h.broker.advance(1_500)
    h.session.request_reconcile("again")
    await h.until(lambda: bool(mismatches(h)))
    ev = mismatches(h)[-1]
    assert ev.severity is Severity.WARN
    assert "vanished" in ev.message
    assert h.pf.positions == []
    assert h.broker.lost_events


async def test_baseline_persists_start_capital_and_peak(h: Harness, tmp_path: Path) -> None:
    acc = h.pf.account
    assert acc is not None
    h.broker.adjust_balance("25")  # equity 150 -> new peak
    await h.until(lambda: h.pf.account is not None and h.pf.account.equity == D(150))
    h.broker.adjust_balance("-50")
    await h.until(lambda: h.pf.account is not None and h.pf.account.equity == D(100))
    assert h.pf.account is not None
    assert (h.pf.account.start_capital, h.pf.account.peak_equity) == (D(125), D(150))
    assert (tmp_path / "baseline.json").is_file()


async def test_disconnect_marks_not_ready_and_reconnect_reconciles(h: Harness) -> None:
    before = h.session.reconciles
    h.broker.disconnect()
    h.session.connection_error(ConnectionError("drop"))
    assert not h.om.ready
    await h.until(lambda: h.session.ready)
    assert h.session.reconciles > before
    assert h.session.reconnects >= 1
    states = [c.state for c in h.of(Topic.CONNECTION) if isinstance(c, ConnectionStatus)]
    assert ConnectionState.RECONNECTING in states
    assert states[-1] is ConnectionState.CONNECTED


async def test_trade_opened_and_closed_between_snapshots_is_recorded(h: Harness) -> None:
    """A fast SL hit before any refresh must still produce exactly one ClosedTrade."""
    intent = make_intent(sl="2640.00", tp="2670.00")
    await h.om.submit(intent)
    h.broker.tick("2639.50", "2639.70", dt_ms=1)  # SL hit before the pump/refresh ran
    await h.until(lambda: any(isinstance(t, ClosedTrade) for t in h.of(Topic.TRADE_CLOSED)))
    trades = [t for t in h.of(Topic.TRADE_CLOSED) if isinstance(t, ClosedTrade)]
    assert len(trades) == 1
    assert trades[0].strategy_id == intent.signal.strategy_id
    assert trades[0].pnl_gross < 0


async def test_account_stays_fresh_while_flat(tmp_path: Path) -> None:
    """Risk refuses entries on a stale account: refresh it even with no positions."""
    h = await make_harness(tmp_path, account_refresh_s=0.02)
    try:
        assert h.pf.positions == []

        def accounts() -> int:
            return len([a for a in h.of(Topic.ACCOUNT) if isinstance(a, AccountState)])

        before = accounts()
        await h.until(lambda: accounts() >= before + 3)
        assert h.pf.positions == []
    finally:
        await h.close()


# ------------------------------------------------------------- costs (X-5)


async def test_split_fills_pay_the_minimum_per_deal(tmp_path: Path) -> None:
    from tests.fakes.fake_broker import OrderScript
    from tests.fakes.specs import xauusd_spec

    spec = xauusd_spec().model_copy(update={"min_commission_per_side": D("0.50")})
    h = await make_harness(tmp_path, spec=spec)
    try:
        h.broker.script_next(OrderScript(fills=(D("0.01"), D("0.01"))))
        from engine.contracts import OrderType

        i1 = make_intent(Side.BUY, OrderType.LIMIT, lots="0.02", limit_price="2649.00")
        await h.om.submit(i1)
        h.broker.tick("2648.80", "2649.00", dt_ms=100)
        h.broker.tick("2648.80", "2649.00", dt_ms=100)
        await h.until(lambda: h.om.orders[i1.client_order_id].filled_lots == D("0.02"))
        await h.until(lambda: len(h.pf.positions) == 1)
        h.broker.tick("2639.50", "2639.70", dt_ms=500)  # SL closes 0.02 in one deal
        await h.until(lambda: any(isinstance(t, ClosedTrade) for t in h.of(Topic.TRADE_CLOSED)))
        trade = next(t for t in h.of(Topic.TRADE_CLOSED) if isinstance(t, ClosedTrade))
        assert trade.costs == D("1.50")  # 3 deals x the 0.50 minimum, not 2 x
    finally:
        await h.close()


def test_trade_from_deals_signs_and_fallbacks() -> None:
    from engine.contracts import Deal
    from engine.portfolio.portfolio import trade_from_deals

    est = ClosedTrade(
        position_id=1, strategy_id="s", side=Side.BUY, lots=D("0.02"), entry=D("2650"),
        exit=D("2640"), pnl_gross=D("-20"), costs=D("0.14"), pnl_net=D("-20.14"),
        opened_ts_ns=1, closed_ts_ns=9,
    )  # fmt: skip

    def deal(i: int, closing: bool, lots: str, px: str, comm: str, **kw: object) -> Deal:
        return Deal(
            deal_id=i, order_id=i, position_id=1, label="x", side=Side.BUY, lots=D(lots),
            price=D(px), ts_ns=i, commission=D(comm), closes_position=closing, **kw,  # type: ignore[arg-type]
        )  # fmt: skip

    deals = [
        deal(2, False, "0.01", "2650.00", "-0.50"),
        deal(3, False, "0.01", "2650.20", "-0.50"),
        deal(5, True, "0.02", "2640.00", "-0.50", gross_pnl=D("-20.20"), swap=D("-0.30")),
    ]
    t = trade_from_deals(est, deals, 2)
    assert t is not None
    assert (t.entry, t.exit, t.pnl_gross) == (D("2650.10"), D("2640.00"), D("-20.20"))
    assert t.costs == D("1.80")  # 3 x 0.50 commission + 0.30 swap, positive = charged
    assert t.pnl_net == D("-22.00")
    assert (t.opened_ts_ns, t.closed_ts_ns) == (2, 5)
    assert trade_from_deals(est, deals[:2], 2) is None  # no closing deal: keep estimate


async def test_session_follows_a_replaced_gateway_session(h: Harness) -> None:
    """The gateway closes and opens a fresh session (new event stream): the pump notices the
    ended stream, the session reconnects + reconciles, and reports keep flowing."""
    r0 = h.session.reconnects
    await h.broker.close()
    await h.until(lambda: h.session.reconnects > r0 and h.session.ready)
    intent = make_intent(n=5)
    from engine.orders.manager import SubmitResult

    assert await h.om.submit(intent) is SubmitResult.SENT
    await h.until(lambda: h.om.orders[intent.client_order_id].state is OrderState.FILLED)
