from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from engine.contracts import (
    KillState,
    LatencySample,
    OrderType,
    RiskAction,
    RiskActionKind,
    RiskEvent,
    RiskEventKind,
    Side,
    Topic,
)
from engine.ops.kill_switch import KillSwitch, main, read_flag
from engine.ops.runlock import EngineRunning, RunLock, engine_running
from engine.orders.manager import SubmitResult
from tests.fakes.factories import make_intent
from tests.unit.orders.harness import Harness, make_harness


class Rig:
    def __init__(self, h: Harness, ks: KillSwitch, stopped: list[bool]) -> None:
        self.h, self.ks, self.stopped = h, ks, stopped


def make_switch(h: Harness, flag: Path, stopped: list[bool]) -> KillSwitch:
    return KillSwitch(
        flag,
        h.broker,
        h.om,
        h.bus,
        stop_strategy=lambda: stopped.append(True),
        request_reconcile=h.session.request_reconcile,
        on_connection_error=h.session.connection_error,
        clock_ns=lambda: h.broker.now_ns,
        flat_timeout_s=5.0,
        poll_s=0.01,
    )


async def start_watch(h: Harness, ks: KillSwitch, poll_s: float) -> asyncio.Task[None]:
    """Start watch() and wait until it has really subscribed to risk.action (no wall-clock
    guess: in the engine it runs from startup, here it must not miss the first message)."""
    before = h.bus.subscriber_count(Topic.RISK_ACTION)
    task = asyncio.create_task(ks.watch(poll_s=poll_s))
    await h.until(lambda: h.bus.subscriber_count(Topic.RISK_ACTION) > before)
    return task


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    h = await make_harness(tmp_path)
    stopped: list[bool] = []
    ks = make_switch(h, tmp_path / "KILLED", stopped)
    yield Rig(h, ks, stopped)
    await h.close()
    assert h.broker.violations == []


async def open_book(h: Harness) -> None:
    for n in (1, 2, 3):
        await h.om.submit(make_intent(n=n))
    for n in (4, 5):
        await h.om.submit(
            make_intent(
                Side.BUY, OrderType.LIMIT, limit_price="2600.00", sl="2590.00", tp="2620.00", n=n
            )
        )
    await h.until(
        lambda: len(h.broker.positions_view()) == 3 and len(h.broker.working_orders_view()) == 2
    )


async def test_kill_flattens_everything_under_two_seconds(rig: Rig, tmp_path: Path) -> None:
    h, ks = rig.h, rig.ks
    await open_book(h)
    result = await ks.trigger("trailing drawdown -40%", "risk")
    assert result.flat
    assert result.duration_ms < 2000  # BRIEF §10 phase 4: kill switch flattens in < 2 s
    assert h.broker.positions_view() == []
    assert h.broker.working_orders_view() == []
    assert read_flag(tmp_path / "KILLED") is not None
    assert rig.stopped == [True]
    assert await h.om.submit(make_intent(n=9)) is SubmitResult.REFUSED_BLOCKED
    kills = [k for k in h.of(Topic.KILL) if isinstance(k, KillState)]
    assert kills[-1].killed
    assert any(
        isinstance(s, LatencySample) and s.stage == "kill_to_flat" for s in h.of(Topic.LATENCY)
    )
    assert any(
        isinstance(e, RiskEvent) and e.kind is RiskEventKind.KILL_SWITCH
        for e in h.of(Topic.RISK_EVENT)
    )


async def test_concurrent_triggers_share_one_kill(rig: Rig) -> None:
    await open_book(rig.h)
    a, b = await asyncio.gather(rig.ks.trigger("a", "risk"), rig.ks.trigger("b", "dashboard"))
    assert a is b
    again = await rig.ks.trigger("c", "cli")
    assert again is a  # latched: the same result, no second flatten
    closes = [n for _, n in rig.h.broker.requests if n == "close_position"]
    assert len(closes) == 3  # one per position, no stacking


async def test_kill_survives_restart_and_flattens_on_startup(rig: Rig, tmp_path: Path) -> None:
    await rig.ks.trigger("hard loss -50%", "risk")
    # leftovers appear (e.g. crash mid-kill) and a new process starts with the flag present
    rig.h.broker.seed_position(Side.BUY, "0.01", "2650.00", sl="2640.00", tp="2670.00")
    rig.h.om.killed = False
    ks2 = make_switch(rig.h, tmp_path / "KILLED", [])
    assert ks2.killed
    assert rig.h.om.killed
    assert ks2.reason == "hard loss -50%"
    res = await ks2.enforce_on_startup()
    assert res is not None
    assert res.flat
    assert rig.h.broker.positions_view() == []


async def test_order_manager_kill_action_triggers_switch(rig: Rig) -> None:
    await open_book(rig.h)
    await rig.h.om.execute(RiskAction(kind=RiskActionKind.KILL, position_id=None, reason="dd"))
    assert rig.ks.killed
    assert rig.h.broker.positions_view() == []


async def test_watch_fires_on_bus_kill_and_on_cli_flag(rig: Rig, tmp_path: Path) -> None:
    await open_book(rig.h)
    task = await start_watch(rig.h, rig.ks, poll_s=0.01)
    try:
        rig.h.bus.publish(
            Topic.RISK_ACTION,
            RiskAction(kind=RiskActionKind.KILL, position_id=None, reason="manual: dashboard"),
        )
        await rig.h.until(lambda: rig.ks.killed and rig.h.broker.positions_view() == [])
    finally:
        task.cancel()
    # flag-file path: a second engine instance picks up a CLI kill
    h2 = await make_harness(tmp_path / "b")
    try:
        await h2.om.submit(make_intent())
        await h2.until(lambda: len(h2.broker.positions_view()) == 1)
        flag = tmp_path / "b" / "KILLED"
        ks2 = make_switch(h2, flag, [])
        t2 = asyncio.create_task(ks2.watch(poll_s=0.01))
        try:
            assert main(["--flag-file", str(flag), "kill", "--reason", "operator"]) == 0
            await h2.until(lambda: ks2.killed and h2.broker.positions_view() == [])
            assert "operator" in (ks2.reason or "")
        finally:
            t2.cancel()
    finally:
        await h2.close()


async def test_kill_completes_through_a_disconnect(rig: Rig) -> None:
    await open_book(rig.h)
    rig.h.broker.disconnect()  # the kill's first reconcile fails; the session reconnects
    result = await rig.ks.trigger("dd", "risk")
    assert result.flat
    assert rig.h.broker.positions_view() == []


# ---------------------------------------------------------------------- CLI + run lock


def test_cli_status_kill_reset(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    flag = tmp_path / "KILLED"
    assert main(["--flag-file", str(flag), "status"]) == 0
    assert json.loads(capsys.readouterr().out)["killed"] is False
    assert main(["--flag-file", str(flag), "kill", "--reason", "x"]) == 0
    assert read_flag(flag) is not None
    assert main(["--flag-file", str(flag), "reset"]) == 2  # needs explicit confirmation
    assert flag.exists()
    with RunLock(tmp_path / "engine.lock"):
        assert main(["--flag-file", str(flag), "reset", "--i-confirm-reset"]) == 3  # engine up
    assert flag.exists()
    assert main(["--flag-file", str(flag), "reset", "--i-confirm-reset"]) == 0
    assert not flag.exists()


def test_run_lock_is_exclusive(tmp_path: Path) -> None:
    p = tmp_path / "engine.lock"
    assert not engine_running(p)
    with RunLock(p) as lock:
        assert lock.held
        assert engine_running(p)
        with pytest.raises(EngineRunning):
            RunLock(p).acquire()
    assert not engine_running(p)


# ------------------------------------------------------------- latched trigger (lead Q1, Q4)


async def test_kill_is_latched_across_all_sources_concurrently(rig: Rig, tmp_path: Path) -> None:
    """Level-triggered risk KILLs, the dashboard echo on the bus and the flag file all at once
    -> exactly one flatten; every caller gets the SAME KillResult, now and later."""
    h, ks = rig.h, rig.ks
    await open_book(h)
    watch = await start_watch(h, ks, poll_s=0.005)
    kill = RiskAction(kind=RiskActionKind.KILL, position_id=None, reason="trailing dd")
    try:
        h.bus.publish(Topic.RISK_ACTION, kill)  # echo of the engine's own action
        results = await asyncio.gather(
            *(h.om.execute(kill) for _ in range(5)),  # level-triggered repeats
            ks.trigger("dashboard", "bus"),
            ks.trigger("flag", "flag_file"),
        )
        await h.until(lambda: h.broker.positions_view() == [])
        later = await ks.trigger("again", "risk")
    finally:
        watch.cancel()
    first = ks.last_result
    assert first is not None
    assert all(r is first for r in results[5:])
    assert later is first
    closes = [n for _, n in h.broker.requests if n == "close_position"]
    cancels = [n for _, n in h.broker.requests if n == "cancel"]
    assert (len(closes), len(cancels)) == (3, 2)  # one flatten, no stacking
    flags = [k for k in h.of(Topic.KILL) if isinstance(k, KillState) and k.killed]
    assert len(flags) == 1


async def test_submit_after_kill_starts_is_refused(rig: Rig) -> None:
    h = rig.h
    t = asyncio.create_task(rig.ks.trigger("dd", "risk"))
    await asyncio.sleep(0)  # trigger() has been entered: orders are blocked synchronously
    assert await h.om.submit(make_intent(n=7)) is SubmitResult.REFUSED_BLOCKED
    await t
    assert h.broker.received_intents == []


async def test_entry_racing_the_kill_ends_flat(rig: Rig) -> None:
    """An intent already on its way when the kill fires is flattened, not left behind."""
    from tests.fakes.fake_broker import OrderScript

    h = rig.h
    h.broker.script_next(OrderScript(ack_delay_ms=50, fill_delay_ms=50))
    assert await h.om.submit(make_intent(n=1)) is SubmitResult.SENT
    kill = asyncio.create_task(rig.ks.trigger("dd", "risk"))
    for _ in range(20):
        h.broker.advance(10)  # deliveries arrive while the kill is flattening
        await asyncio.sleep(0.01)
    res = await kill
    assert res.flat
    assert h.broker.positions_view() == []


# ------------------------------------------------------------- re-flatten while killed (X-3)


async def test_later_kill_flattens_exposure_that_appears_after_the_kill(rig: Rig) -> None:
    h, ks = rig.h, rig.ks
    first = await ks.trigger("dd", "risk")
    assert first.flat
    pid = h.broker.seed_position(Side.BUY, "0.01", "2650.00", sl="2640.00", tp="2670.00")
    again = await ks.trigger("dd", "risk")  # level-triggered repeat
    assert again is first  # still latched: same result, one flag, one notification
    await h.until(lambda: not any(p.position_id == pid for p in h.broker.positions_view()))
    assert any(
        isinstance(e, RiskEvent) and "appeared after the kill" in e.message
        for e in h.of(Topic.RISK_EVENT)
    )


async def test_watch_keeps_the_account_flat_while_killed(rig: Rig) -> None:
    h, ks = rig.h, rig.ks
    await ks.trigger("dd", "risk")
    ks._recheck_s = 0.01
    task = await start_watch(h, ks, poll_s=0.005)
    try:
        h.broker.seed_position(Side.SELL, "0.01", "2650.00", sl="2660.00", tp="2640.00")
        await h.until(lambda: h.broker.positions_view() == [])  # no trigger needed
    finally:
        task.cancel()


async def test_rechecks_are_throttled(rig: Rig) -> None:
    h, ks = rig.h, rig.ks
    ks._recheck_s = 3600.0  # one window for the whole test, however slow the machine is
    r0 = h.session.reconciles
    await ks.trigger("dd", "risk")
    await h.until(lambda: h.session.reconciles > r0)  # the kill's own post-kill reconcile
    await h.until(lambda: not h.session._reconcile_wanted.is_set())
    before = sum(1 for _, n in h.broker.requests if n == "reconcile")
    for _ in range(50):  # a burst of level-triggered KILLs inside one throttle window
        await ks.trigger("dd", "risk")
    await h.until(lambda: ks._recheck_task is not None and ks._recheck_task.done())
    after = sum(1 for _, n in h.broker.requests if n == "reconcile")
    assert after - before == 1  # exactly one broker check for the whole burst
