from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from decimal import Decimal

import pytest

from engine.bus import Bus
from engine.contracts import (
    ConnectionState,
    ConnectionStatus,
    ExecutionReport,
    KillState,
    LatencySample,
    OrderState,
    RiskEvent,
    RiskEventKind,
    Severity,
    Topic,
)
from engine.ops.alerts import Alert, AlertRouter, Notifier, notification_script
from engine.ops.latency import LatencyRecorder, percentile


async def until(pred: Callable[[], bool], timeout_s: float = 10.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not pred():  # noqa: ASYNC110 - polls test predicates
            await asyncio.sleep(0.005)


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def test_script_escapes_quotes_and_backslashes() -> None:
    s = notification_script('ti"tle', 'say "hi" \\ now\nplease', sound=True)
    assert s == (
        'display notification "say \\"hi\\" \\\\ now please" with title "ti\\"tle" '
        'sound name "Basso"'
    )


async def test_notify_is_non_blocking_dedupes_and_drops_when_full() -> None:
    clk = Clock()
    sent: list[Alert] = []

    async def runner(a: Alert) -> None:
        sent.append(a)

    n = Notifier(enabled=True, maxsize=2, dedupe_s=30, runner=runner, clock=clk)
    assert n.notify("a")
    assert not n.notify("a")  # duplicate within 30 s
    assert n.notify("b", critical=True)
    assert not n.notify("c")  # queue full: dropped, never blocks
    assert n.dropped == 1
    clk.t = 31
    task = asyncio.create_task(n.run())
    await until(lambda: len(sent) == 2)
    assert [a.message for a in sent] == ["a", "b"]
    assert sent[1].critical
    assert n.notify("a")  # dedupe window passed
    await until(lambda: n.sent == 3)
    task.cancel()
    assert n.sent == 3


async def test_runner_failure_is_contained() -> None:
    async def boom(_a: Alert) -> None:
        raise OSError("no osascript")

    n = Notifier(enabled=True, runner=boom)
    n.notify("x")
    task = asyncio.create_task(n.run())
    await until(lambda: n.failed == 1)
    task.cancel()


def test_disabled_notifier_only_logs() -> None:
    n = Notifier(enabled=False)
    assert not n.notify("x")


def test_router_maps_bus_events() -> None:
    sent: list[tuple[str, bool]] = []

    class Spy(Notifier):
        def notify(self, message: str, *, critical: bool = False, title: str | None = None) -> bool:
            sent.append((message, critical))
            return True

    r = AlertRouter(Bus(), Spy(enabled=False))
    r.handle(Topic.KILL, KillState(killed=True, reason="dd", ts_ns=1))
    r.handle(
        Topic.RISK_EVENT,
        RiskEvent(kind=RiskEventKind.MARGIN_WARN, severity=Severity.WARN, ts_ns=1, message="m"),
    )
    r.handle(
        Topic.RISK_EVENT,
        RiskEvent(kind=RiskEventKind.SPREAD_BLOCK, severity=Severity.INFO, ts_ns=1, message="i"),
    )
    r.handle(Topic.CONNECTION, ConnectionStatus(state=ConnectionState.CONNECTED, ts_ns=1))
    r.handle(Topic.CONNECTION, ConnectionStatus(state=ConnectionState.RECONNECTING, ts_ns=2))
    r.handle(Topic.CONNECTION, ConnectionStatus(state=ConnectionState.RECONNECTING, ts_ns=3))
    r.handle(Topic.CONNECTION, ConnectionStatus(state=ConnectionState.CONNECTED, ts_ns=4))
    assert sent == [
        ("KILL SWITCH: dd", True),
        ("MARGIN_WARN: m", False),
        ("broker link reconnecting (openapi)", False),
        ("broker link restored (openapi)", False),
    ]


def test_percentile() -> None:
    assert percentile([1.0, 2.0, 3.0, 4.0, 5.0], 50) == 3.0
    assert percentile([5.0], 99) == 5.0


async def test_latency_recorder_publishes_and_aggregates() -> None:
    bus = Bus()
    rec = LatencyRecorder(bus, clock_ns=lambda: 7)
    task = asyncio.create_task(rec.run())
    await until(lambda: bus.subscriber_count(Topic.LATENCY) == 1)
    for ms in range(1, 101):
        rec.record("send_to_ack", float(ms))
    bus.publish(Topic.LATENCY, LatencySample(stage="kill_to_flat", ms=12.0, ts_ns=1))
    await until(lambda: "kill_to_flat" in rec.summary())
    task.cancel()
    s = rec.summary()
    assert s["send_to_ack"]["n"] == 100
    assert s["send_to_ack"]["p50"] == pytest.approx(51, abs=1)
    assert s["send_to_ack"]["p99"] >= 99
    assert s["kill_to_flat"]["max"] == 12.0


def test_router_notifies_rejections_once_via_the_risk_event() -> None:
    sent: list[str] = []

    class Spy(Notifier):
        def notify(self, message: str, *, critical: bool = False, title: str | None = None) -> bool:
            sent.append(message)
            return True

    r = AlertRouter(Bus(), Spy(enabled=False))
    rep = ExecutionReport(
        client_order_id=uuid.uuid4(),
        broker_order_id=None,
        position_id=None,
        state=OrderState.REJECTED,
        filled_lots=Decimal(0),
        fill_price=None,
        ts_ns=1,
        send_ts_ns=None,
        ack_latency_ms=None,
        error="NOT_ENOUGH_MONEY",
    )
    r.handle(Topic.ORDER_REPORT, rep)  # the raw report no longer notifies
    r.handle(
        Topic.RISK_EVENT,
        RiskEvent(kind=RiskEventKind.ORDER_REJECTED, severity=Severity.WARN, ts_ns=1, message="x"),
    )
    assert sent == ["ORDER_REJECTED: x"]
