"""Order manager + portfolio + session wired to the QA fake broker (test harness)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from engine.bus import Bus, Subscription
from engine.config import ReconnectConfig
from engine.contracts import ExecutionReport, Topic
from engine.orders.manager import OrderManager, OrderManagerConfig
from engine.portfolio.baseline import EquityBaseline
from engine.portfolio.portfolio import Portfolio
from engine.portfolio.session import BrokerSession
from tests.fakes.fake_broker import FakeBroker


@dataclass
class Harness:
    broker: FakeBroker
    bus: Bus
    om: OrderManager
    pf: Portfolio
    session: BrokerSession
    sub: Subscription
    seen: list[tuple[Topic, object]] = field(default_factory=list)

    def collect(self) -> list[tuple[Topic, object]]:
        while True:
            try:
                item = self.sub._queue.get_nowait()
            except asyncio.QueueEmpty:
                return self.seen
            if item is None:
                return self.seen
            self.seen.append(item)

    def of(self, topic: Topic) -> list[object]:
        return [p for t, p in self.collect() if t is topic]

    def reports(self) -> list[ExecutionReport]:
        return [p for p in self.of(Topic.ORDER_REPORT) if isinstance(p, ExecutionReport)]

    async def settle(self, rounds: int = 3, real_s: float = 0.2) -> None:
        """Let the pump, debounced reconciles and reconnects run."""
        for _ in range(rounds):
            await asyncio.sleep(real_s / rounds)

    async def until(self, pred: Callable[[], bool], timeout_s: float = 10.0) -> None:
        async with asyncio.timeout(timeout_s):
            while not pred():  # noqa: ASYNC110 - polls test predicates
                await asyncio.sleep(0.01)

    async def close(self) -> None:
        self.sub.close()
        await self.session.stop()


async def make_harness(
    tmp_path: Path,
    before_start: Callable[[FakeBroker], object] | None = None,
    account_refresh_s: float = 3600.0,
    **broker_kw: object,
) -> Harness:
    broker = FakeBroker(**broker_kw)  # type: ignore[arg-type]
    if before_start is not None:
        before_start(broker)
    bus = Bus()
    sub = bus.subscribe(*Topic, maxsize=100_000)
    om = OrderManager(
        broker,
        bus,
        clock_ns=lambda: broker.now_ns,
        config=OrderManagerConfig(ack_timeout_s=2.0, lost_grace_s=1.0, timer_interval_s=3600),
    )
    pf = Portfolio(
        bus,
        spec=broker.spec,
        baseline=EquityBaseline(1, lambda: broker.spec.schedule, tmp_path / "baseline.json"),
        clock_ns=lambda: broker.now_ns,
        vanish_grace_s=1.0,
    )
    session = BrokerSession(
        broker,
        om,
        pf,
        bus,
        reconnect=ReconnectConfig(initial_backoff_s=0.01, max_backoff_s=0.02, jitter=0.0),
        clock_ns=lambda: broker.now_ns,
        account_refresh_s=account_refresh_s,
    )
    await session.start()
    return Harness(broker, bus, om, pf, session, sub)
