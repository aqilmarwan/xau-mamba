"""Fault-injection E2E suite (owner: qa-verifier, T2.9). BRIEF §11 fault injection, §5, §6.1,
§12. Every test drives the real engine (``engine.main``) against the fake Open API broker
through ``tests/fault/harness.py``.

The suite was written ``xfail(strict=True)`` before main.py existed; T2.1-T2.4 have landed
and every scenario passes against the real engine, so the markers are gone. A failure here
is a real regression: report it to the owner.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from engine.contracts import ClosedWindow, OrderState, OrderType, RiskEventKind, Side
from engine.orders.manager import make_label
from tests.fakes.fake_broker import DisconnectAt, OrderScript
from tests.fakes.specs import xauusd_spec
from tests.fault.harness import (
    STRATEGY_ID,
    FaultHarness,
    kill_flag,
    labels,
    received_per_signal,
)

D = Decimal
HOUR_S = 3600


@pytest.fixture
async def h(tmp_path: Path):  # type: ignore[no-untyped-def]
    harness = FaultHarness(tmp_path)
    await harness.start()
    try:
        yield harness
    finally:
        await harness.stop()


# ================================================================ disconnect mid-order


@pytest.mark.parametrize(
    "where",
    [DisconnectAt.BEFORE_BROKER, DisconnectAt.AFTER_BROKER_RAISE, DisconnectAt.AFTER_BROKER_SILENT],
)
async def test_disconnect_mid_order_reconnects_reconciles_and_never_duplicates(
    h: FaultHarness, where: DisconnectAt
) -> None:
    """BRIEF §6.1/§12: never resend after a timeout without reconciling first. After the
    reconnect the broker is the truth: a fill that happened during the outage is attributed to
    its intent by label (ADR-014), never placed twice."""
    h.broker.script_next(OrderScript(disconnect=where))
    sig = h.signal(Side.BUY)
    await h.wait_until(lambda: h.broker.connected and h.engine.session.ready, timeout_s=10)
    await h.run_for(3)  # long enough for ack timeouts, reconciles and any (wrong) resend

    h.assert_no_violations()
    assert all(n <= 1 for n in received_per_signal(h).values()), received_per_signal(h)
    assert h.broker.reconcile_count >= 2  # startup + after the reconnect
    om = {o.intent.signal: o for o in h.engine.order_manager.orders.values()}
    order = om[sig]
    positions = h.broker.positions_view()
    if where is DisconnectAt.BEFORE_BROKER:
        # Nothing reached the broker: at most one (re)placement, never two.
        assert len(positions) <= 1
    else:
        # The broker filled it during the outage: exactly one position, attributed by label.
        assert len(positions) == 1
        assert labels(positions) == {order.intent.label}
        assert order.state in (OrderState.FILLED, OrderState.PARTIALLY_FILLED)
        assert order.position_id == positions[0].position_id
        assert not order.outcome_unknown


async def test_duplicate_and_out_of_order_reports_do_not_double_count(h: FaultHarness) -> None:
    """BRIEF §11: duplicate execution events. exec_id dedupe (CONTRACTS §3)."""
    h.broker.script_next(OrderScript(duplicate=True, reorder="reverse"))
    sig = h.signal(Side.BUY)
    await h.run_for(2)
    order = next(o for o in h.engine.order_manager.orders.values() if o.intent.signal == sig)
    assert order.state is OrderState.FILLED
    assert order.filled_lots == h.broker.positions_view()[0].lots
    h.assert_no_violations()


# ======================================================================== stale data


async def test_stale_data_blocks_new_orders_and_alerts(h: FaultHarness) -> None:
    """BRIEF §5.4: no tick for stale_after_s -> place no new orders and alert."""
    await h.run_for(6, ticks=False)  # > stale_after_seconds (5 s) with no tick
    before = h.placed()
    sig = h.signal(Side.BUY)
    await h.run_for(1, ticks=False)
    assert h.placed() == before
    d = h.decision_for(sig)
    assert d is None or not d.approved
    assert RiskEventKind.STALE_DATA in h.event_kinds()

    # Positive control: once ticks resume, the same kind of signal is executed.
    await h.run_for(1)
    h.signal(Side.BUY)
    await h.wait_until(lambda: h.placed() == before + 1, timeout_s=5)


# ======================================================================== daily limit


async def test_daily_limit_flattens_and_blocks_until_next_day(h: FaultHarness) -> None:
    """BRIEF §5.2: -25% of start-of-day equity -> close everything, no new entries."""
    h.signal(Side.BUY)
    await h.wait_until(lambda: len(h.broker.positions_view()) == 1, timeout_s=5)
    h.broker.adjust_balance("-35")  # equity 125 -> ~90: -28% of day start
    await h.wait_until(h.flat, timeout_s=5)
    assert RiskEventKind.DAILY_LIMIT in h.event_kinds()

    placed = h.placed()
    sig = h.signal(Side.BUY)
    await h.run_for(2)
    assert h.placed() == placed
    d = h.decision_for(sig)
    assert d is not None
    assert not d.approved
    h.assert_no_violations()


# ======================================================================== kill switch


async def test_kill_switch_flattens_in_under_2s_and_survives_restart(tmp_path: Path) -> None:
    """BRIEF §5.2 kill switch: cancel all pending, close all at market, stop the strategy loop,
    write a persistent flag; restart needs a manual reset. BRIEF §10 Phase 4: flat in < 2 s."""
    h = FaultHarness(tmp_path)
    # OUR position (attributable label, C-10), in profit with SL at breakeven, so a LIMIT add
    # is allowed (BRIEF §5.1 add-on rule).
    pid = h.broker.seed_position(
        Side.BUY,
        "0.01",
        "1995.00",
        sl="1995.00",
        tp="2010.00",
        strategy_id=STRATEGY_ID,
        label=make_label(STRATEGY_ID, uuid.uuid4()),
    )
    await h.start()
    try:
        h.signal(Side.BUY, OrderType.LIMIT, limit_offset=D(20))  # rests: a working order
        await h.wait_until(lambda: bool(h.broker.working_orders_view()), timeout_s=5)
        assert pid in {p.position_id for p in h.broker.positions_view()}

        await h.engine.kill("fault-suite: dashboard kill")
        elapsed = await h.wait_until(h.flat, timeout_s=2.0)
        assert elapsed < 2.0
        assert h.engine.killed
        assert any(k.killed for k in h.kills)
        assert kill_flag(h).exists()

        await h.restart()
        assert h.engine.killed, "the persistent kill flag must survive a restart"
        placed = h.placed()
        h.signal(Side.BUY)
        await h.run_for(2)
        assert h.placed() == placed
        h.assert_no_violations()
    finally:
        await h.stop()


async def test_kill_flag_file_triggers_the_kill_switch(h: FaultHarness) -> None:
    """BRIEF §5.2: a flag file is one of the kill triggers."""
    h.signal(Side.BUY)
    await h.wait_until(lambda: len(h.broker.positions_view()) == 1, timeout_s=5)
    kill_flag(h).parent.mkdir(parents=True, exist_ok=True)
    kill_flag(h).write_text("fault suite\n")
    elapsed = await h.wait_until(h.flat, timeout_s=3.0)  # 1 s flag poll + < 2 s flatten
    assert elapsed < 3.0
    assert h.engine.killed


# ======================================================================== clock skew


async def test_small_clock_skew_does_not_block_trading(tmp_path: Path) -> None:
    """BRIEF §11 clock skew: broker timestamps 300 ms off the local clock must not make fresh
    ticks look stale (staleness uses the local receive time)."""
    h = FaultHarness(tmp_path, clock_skew_ns=-300_000_000)
    await h.start()
    try:
        h.signal(Side.BUY)
        await h.wait_until(lambda: h.placed() == 1, timeout_s=5)
        trading = len(h.events)  # the startup STALE_DATA (no tick yet) is not about skew
        await h.run_for(7)  # longer than stale_after_seconds with skewed broker timestamps
        later = {e.kind for e in h.events[trading:]}
        assert RiskEventKind.STALE_DATA not in later
    finally:
        await h.stop()


async def test_large_clock_skew_is_caught_by_preflight(tmp_path: Path) -> None:
    """BRIEF §11 pre-flight: 'clock in sync'. A broker clock 10 minutes off must be reported
    and the strategy loop must not trade."""
    h = FaultHarness(tmp_path, clock_skew_ns=600 * 10**9)
    await h.start()
    try:
        assert any("clock" in e.lower() for e in h.engine.preflight_errors)
        h.signal(Side.BUY)
        await h.run_for(2)
        assert h.placed() == 0
    finally:
        await h.stop()


# ======================================================================== rate limit


async def test_rate_limit_pressure_still_flattens_without_duplicates(tmp_path: Path) -> None:
    """BRIEF §3 rate limits: REQUEST_FREQUENCY_EXCEEDED during a kill must be retried until
    flat, without duplicate closes and without crashing the engine."""
    h = FaultHarness(tmp_path, rate_limit_per_s=3)
    for i in range(3):
        h.broker.seed_position(
            Side.BUY, "0.01", f"{1995 + i}.00", sl=f"{1985 + i}.00", tp=f"{2010 + i}.00"
        )
    await h.start()
    try:
        await h.engine.kill("fault-suite: rate-limit pressure")
        await h.wait_until(h.flat, timeout_s=10)
        closes = [d for d in h.broker.deals if d.kind == "close"]
        assert len(closes) == 3, closes
        h.assert_no_violations()
    finally:
        await h.stop()


async def test_signal_burst_respects_the_order_throttle(h: FaultHarness) -> None:
    """BRIEF §5.2: max 10 new orders per minute."""
    for _ in range(30):
        h.signal(Side.BUY, OrderType.LIMIT, limit_offset=D(50), ttl_ms=1_000)
        await h.run_for(0.1)
    approved = [d for d in h.decisions if d.approved]
    assert len(approved) <= 10
    assert h.placed() <= 10
    h.assert_no_violations()


# ======================================================================== restart


async def test_restart_mid_loss_streak_keeps_the_streak(tmp_path: Path) -> None:
    """BRIEF §5.2 + findings A6: L, L before the daily break; restart; L after the reopen ->
    the 30-minute cooldown fires, because main.py reloads recent closed trades from storage."""
    h = FaultHarness(tmp_path)
    await h.start()
    try:

        async def lose_one() -> None:
            n = len(h.broker.closed_trades)
            h.signal(Side.BUY, sl_distance=D(2))
            await h.wait_until(lambda: len(h.broker.positions_view()) == 1, timeout_s=5)
            h.set_price(h.bid - D(3))  # through the SL: broker-side stop
            await h.wait_until(lambda: len(h.broker.closed_trades) == n + 1, timeout_s=5)
            h.set_price(h.bid + D(3))
            await h.run_for(1)

        await lose_one()
        await lose_one()
        # Down over the daily break (22:00-23:00 UTC): resume at 23:15, trading day D+1.
        await h.restart(clock_jump_s=11 * HOUR_S + 15 * 60 - 30)
        await lose_one()
        assert RiskEventKind.COOLDOWN in h.event_kinds()
        placed = h.placed()
        sig = h.signal(Side.BUY)
        await h.run_for(2)
        assert h.placed() == placed
        d = h.decision_for(sig)
        assert d is not None
        assert not d.approved
    finally:
        await h.stop()


async def test_unprotected_position_found_at_startup_is_repaired_or_closed(
    tmp_path: Path,
) -> None:
    """BRIEF §5.1 'no naked orders, ever' / ADR-006: a position the broker reports without
    SL/TP is protected again (amend) or closed, and no entry is made meanwhile."""
    h = FaultHarness(tmp_path)
    h.broker.seed_position(Side.BUY, "0.01", "1995.00")  # no SL, no TP
    await h.start()
    try:
        await h.run_for(3)
        positions = h.broker.positions_view()
        assert all(p.sl is not None and p.tp is not None for p in positions)
        assert RiskEventKind.UNPROTECTED_POSITION in h.event_kinds()
    finally:
        await h.stop()


# ======================================================================== ADR-015 gate seed


async def test_without_a_gate_seed_every_signal_is_shadow_and_an_alert_says_why(
    tmp_path: Path,
) -> None:
    """ADR-015 / BRIEF §5.5: with no qualifying backtest run nothing is seeded, every signal is
    a shadow signal (never evaluated, never sent) and an alert explains why (review R-4)."""
    h = FaultHarness(tmp_path, seed_gate=False)  # empty mapping -> production loader, no runs
    await h.start()
    try:
        for _ in range(3):
            h.signal(Side.BUY)
            await h.run_for(0.5)
        assert h.placed() == 0
        assert not any(d.approved for d in h.decisions)
        status = [g for g in h.gates if g.strategy_id == STRATEGY_ID]
        assert status
        assert not status[-1].enabled
        assert status[-1].seeded_trades == 0
        assert any("seed" in e.message.lower() for e in h.events), [e.message for e in h.events]
    finally:
        await h.stop()


async def test_with_a_gate_seed_the_strategy_executes(h: FaultHarness) -> None:
    """ADR-015: seeded from after-cost OOS walk-forward trades, the strategy may execute and
    GateStatus reports how many window trades are seeds."""
    h.signal(Side.BUY)
    await h.wait_until(lambda: h.placed() == 1, timeout_s=5)
    status = [g for g in h.gates if g.strategy_id == STRATEGY_ID]
    assert status
    assert status[-1].enabled
    assert status[-1].seeded_trades > 0


# ======================================================================== ADR-016 holidays


async def test_holiday_close_blocks_entries_and_flattens_before_it(tmp_path: Path) -> None:
    """ADR-016 / BRIEF §5.4 (review R-3): an irregular close from ProtoOAHoliday is treated like
    the weekly close: entries blocked in the buffer before it, positions flattened
    friday_flatten_minutes_before_close (30) before it."""
    from tests.fakes.fake_broker import FakeBroker
    from tests.fakes.specs import WEDNESDAY_NOON_NS

    start = WEDNESDAY_NOON_NS + 40 * 60 * 10**9  # holiday starts 40 min after the run starts
    spec = xauusd_spec().model_copy(
        update={
            "holidays": [
                ClosedWindow(name="QA holiday", start_ns=start, end_ns=start + 24 * 3600 * 10**9)
            ]
        }
    )
    broker = FakeBroker(spec, balance=D(125), bid=D("2000.00"), ask=D("2000.20"))
    h = FaultHarness(tmp_path, broker=broker)
    await h.start()
    try:
        h.signal(Side.BUY)
        await h.wait_until(lambda: len(h.broker.positions_view()) == 1, timeout_s=5)
        # Jump to 25 min before the holiday: inside the 30-min flatten window.
        h.broker.advance(15 * 60 * 1000 - 1_000)
        await h.wait_until(h.flat, timeout_s=5)
        placed = h.placed()
        sig = h.signal(Side.BUY)
        await h.run_for(1)
        assert h.placed() == placed
        d = h.decision_for(sig)
        assert d is not None
        assert not d.approved
    finally:
        await h.stop()


# ======================================================== main.py review: H-1, M-1, feed


async def test_h1_resting_limit_entry_blocks_a_second_entry_and_is_cancelled_on_daily_lock(
    h: FaultHarness,
) -> None:
    """risk-engine main.py review H-1; ADR-011 'a working entry order blocks adds; CANCEL_ALL
    fires on a daily lock'; BRIEF §5.2 daily limit closes EVERYTHING (pending orders too)."""
    first = h.signal(Side.BUY, OrderType.LIMIT, limit_offset=D(20))  # rests: not marketable
    await h.wait_until(lambda: bool(h.broker.working_orders_view()), timeout_s=5)
    order = next(o for o in h.engine.order_manager.orders.values() if o.intent.signal == first)
    await h.wait_until(lambda: order.state is OrderState.ACCEPTED, timeout_s=5)
    assert h.broker.positions_view() == []

    placed = h.placed()
    second = h.signal(Side.BUY)
    await h.wait_until(lambda: h.decision_for(second) is not None, timeout_s=5)
    d = h.decision_for(second)
    assert d is not None
    assert not d.approved
    assert d.checks["no_working_entry"] is False
    await h.run_for(1)
    assert h.placed() == placed

    h.broker.adjust_balance("-35")  # -28% of day start equity: daily lock
    await h.wait_until(h.flat, timeout_s=5)
    assert RiskEventKind.DAILY_LIMIT in h.event_kinds()
    assert order.state is OrderState.CANCELLED
    assert h.broker.positions_view() == []  # cancelled, never filled
    h.assert_no_violations()


async def test_m1_watchdog_kills_when_risk_checks_keep_failing(h: FaultHarness) -> None:
    """risk-engine main.py review M-1: the BRIEF §5 controls must never go silently offline.
    If check_limits keeps raising, a critical alert fires and the kill switch flattens the
    account within ~3-4 loop periods (loop_timer_s = 1 s)."""
    h.signal(Side.BUY)
    await h.wait_until(lambda: len(h.broker.positions_view()) == 1, timeout_s=5)

    def broken(*_a: object, **_k: object) -> object:
        raise RuntimeError("qa: risk checks broken")

    h.engine.risk.check_limits = broken
    period = h.app.engine.runtime.loop_timer_s
    elapsed = await h.wait_until(lambda: h.engine.killed and h.flat(), timeout_s=6 * period)
    assert elapsed <= 5 * period, elapsed
    assert any(k.killed for k in h.kills)
    # The switch publishes its CRITICAL event once the flatten is done.
    await h.wait_until(
        lambda: any(
            e.kind is RiskEventKind.KILL_SWITCH and e.severity.value == "critical" for e in h.events
        ),
        timeout_s=2,
    )
    assert kill_flag(h).exists()
    h.assert_no_violations()


async def test_silent_feed_raises_a_critical_stale_alert_and_never_arms(tmp_path: Path) -> None:
    """BRIEF §5.4 stale data / §11 pre-flight: no tick at all after start -> no STALE_DATA
    noise before the first-tick timeout, then ONE critical STALE_DATA alert; nothing traded."""
    timeout_s = 2.0
    h = FaultHarness(tmp_path, engine_overrides={"preflight": {"first_tick_timeout_s": timeout_s}})
    await h.start(ticks=False)
    try:
        await h.run_for(timeout_s - 1.0, ticks=False)
        assert RiskEventKind.STALE_DATA not in h.event_kinds()  # no startup noise
        h.signal(Side.BUY)
        await h.wait_until(
            lambda: any(e.kind is RiskEventKind.STALE_DATA for e in h.events),
            timeout_s=timeout_s + 2,
            ticks=False,
        )
        stale = [e for e in h.events if e.kind is RiskEventKind.STALE_DATA]
        assert stale[0].severity.value == "critical"
        assert any("tick" in e.lower() for e in h.engine.preflight_errors)
        assert h.placed() == 0
    finally:
        await h.stop()


async def test_m1_watchdog_kills_when_risk_checks_never_succeed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """risk-engine findings §8, M-1 residual (fixed in 930b789): check_limits raising from
    the very first call must not leave the §5 controls silently offline. A position open at
    startup (no kill, no close, no margin guard otherwise) is flattened by the watchdog's
    kill within a few loop periods of the session being ready with an account."""
    from engine.risk.engine import DefaultRiskEngine

    def broken(*_a: object, **_k: object) -> object:
        raise RuntimeError("qa: risk checks broken from start")

    monkeypatch.setattr(DefaultRiskEngine, "check_limits", broken)
    h = FaultHarness(tmp_path)
    h.broker.seed_position(Side.BUY, "0.01", "1995.00", sl="1990.00", tp="2010.00")
    await h.start()
    try:
        period = h.app.engine.runtime.loop_timer_s
        await h.wait_until(lambda: h.engine.killed and h.flat(), timeout_s=8 * period)
        await h.wait_until(
            lambda: any(
                e.kind is RiskEventKind.KILL_SWITCH and e.severity.value == "critical"
                for e in h.events
            ),
            timeout_s=2,
        )
        assert kill_flag(h).exists()
        assert h.placed() == 0
        h.assert_no_violations()
    finally:
        await h.stop()


async def test_c10_unattributed_position_at_startup_blocks_arming(tmp_path: Path) -> None:
    """BRIEF §11 pre-flight 'reconciliation clean' (checklist C-10): a position the engine
    cannot attribute (e.g. opened by hand in cTrader) found by the startup reconcile raises a
    CRITICAL RECONCILE_MISMATCH and a pre-flight error, and the strategy loop never arms.
    Control: the same position carrying our label arms normally (kill-switch test above)."""
    h = FaultHarness(tmp_path)
    h.broker.seed_position(Side.BUY, "0.01", "1995.00", sl="1990.00", tp="2010.00")  # foreign
    await h.start()
    try:
        await h.run_for(1)
        mismatch = [e for e in h.events if e.kind is RiskEventKind.RECONCILE_MISMATCH]
        assert mismatch
        assert mismatch[0].severity.value == "critical"
        assert h.engine.preflight_errors
        h.signal(Side.BUY)
        await h.run_for(1.5)
        assert h.placed() == 0
    finally:
        await h.stop()
