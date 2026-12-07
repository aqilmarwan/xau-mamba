from __future__ import annotations

import asyncio
from pathlib import Path

from engine.bus import Bus
from engine.contracts import Bar, Tick, Topic
from engine.market_data.recorder import TickRecorder
from engine.market_data.service import MarketDataService
from engine.storage.parquet_store import read_ticks
from tests.fakes.fake_broker import FakeBroker


async def test_ticks_bars_listeners_and_recorder(tmp_path: Path) -> None:
    broker = FakeBroker()
    await broker.connect()
    bus = Bus()
    sub = bus.subscribe(Topic.TICK, Topic.BAR, maxsize=10_000)
    rec = TickRecorder(tmp_path, "XAUUSD", lambda: broker.spec.schedule, flush_every_s=3600)
    svc = MarketDataService(broker, bus, spec=broker.spec, timeframes=["5s"], recorder=rec)
    seen_ticks: list[Tick] = []
    seen_bars: list[Bar] = []
    svc.on_tick(seen_ticks.append)
    svc.on_bar(seen_bars.append)

    def boom(_t: Tick) -> None:
        raise RuntimeError("listener bug must not stop market data")

    svc.on_tick(boom)
    task = asyncio.create_task(svc.run())
    await asyncio.sleep(0)
    for i in range(12):
        broker.tick(f"2650.{i:02d}", f"2650.{i + 20:02d}", dt_ms=1000)
        await asyncio.sleep(0)
    await asyncio.sleep(0.01)
    svc.stop()
    await broker.close()  # ends the tick stream -> run() returns after a final flush
    await asyncio.wait_for(task, 10)
    assert len(seen_ticks) == 12
    assert len(seen_bars) == 2  # 5 s bars closed by ticks at 5 s and 10 s
    topics = []
    while not sub._queue.empty():
        item = sub._queue.get_nowait()
        if item is not None:
            topics.append(item[0])
    assert topics.count(Topic.TICK) == 12
    assert topics.count(Topic.BAR) == 2
    assert svc.last_tick == seen_ticks[-1]
    assert len(read_ticks(tmp_path, "XAUUSD")) == 12  # flushed on exit


async def test_resubscribes_when_the_stream_ends(tmp_path: Path) -> None:
    """A gateway that replaces its session ends the old tick stream: keep consuming."""
    broker = FakeBroker()
    await broker.connect()
    svc = MarketDataService(broker, Bus(), spec=broker.spec, timeframes=["5s"], resubscribe_s=0.01)
    task = asyncio.create_task(svc.run())
    await asyncio.sleep(0)
    broker.tick("2650.00", "2650.20", dt_ms=100)
    await broker.close()  # old stream ends
    await broker.connect()  # fresh session, new streams
    async with asyncio.timeout(10):
        while svc.ticks < 2:
            broker.tick("2650.10", "2650.30", dt_ms=100)
            await asyncio.sleep(0.01)
    svc.stop()
    await broker.close()
    await asyncio.wait_for(task, 10)
