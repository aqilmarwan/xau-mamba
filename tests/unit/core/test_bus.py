from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from engine.bus import Bus, BusClosed
from engine.contracts import KillState, Tick, Topic
from tests.unit.contracts.samples import T0, TICK


def _tick(i: int) -> Tick:
    return Tick(ts_ns=T0 + i, recv_ts_ns=T0 + i, bid=D("2650") + i, ask=D("2651") + i)


async def test_publish_reaches_every_subscriber_in_order() -> None:
    bus = Bus()
    a, b = bus.subscribe(Topic.TICK), bus.subscribe(Topic.TICK)
    for i in range(3):
        bus.publish(Topic.TICK, _tick(i))
    for sub in (a, b):
        got = [await sub.get() for _ in range(3)]
        assert [p for _, p in got] == [_tick(i) for i in range(3)]


async def test_subscriber_only_gets_its_topics() -> None:
    bus = Bus()
    sub = bus.subscribe(Topic.KILL)
    bus.publish(Topic.TICK, TICK)
    bus.publish(Topic.KILL, KillState(killed=True, reason="x", ts_ns=T0))
    topic, payload = await asyncio.wait_for(sub.get(), 1)
    assert topic is Topic.KILL
    assert isinstance(payload, KillState)


def test_wrong_payload_type_raises() -> None:
    bus = Bus()
    with pytest.raises(TypeError, match="expects Tick"):
        bus.publish(Topic.TICK, KillState(killed=False, reason=None, ts_ns=T0))


async def test_lossy_topic_drops_oldest_when_full() -> None:
    bus = Bus()
    sub = bus.subscribe(Topic.TICK, maxsize=2)
    for i in range(5):
        bus.publish(Topic.TICK, _tick(i))
    assert sub.dropped == 3
    assert [(await sub.get())[1] for _ in range(2)] == [_tick(3), _tick(4)]


async def test_lossless_topic_never_drops() -> None:
    bus = Bus()
    sub = bus.subscribe(Topic.KILL, maxsize=1)  # maxsize ignored for lossless topics
    for i in range(500):
        bus.publish(Topic.KILL, KillState(killed=False, reason=str(i), ts_ns=T0))
    assert sub.dropped == 0
    assert [(await sub.get())[1].reason for _ in range(500)] == [str(i) for i in range(500)]  # type: ignore[attr-defined]


async def test_mixed_subscription_is_lossless() -> None:
    bus = Bus()
    sub = bus.subscribe(Topic.TICK, Topic.KILL, maxsize=1)
    for i in range(10):
        bus.publish(Topic.TICK, _tick(i))
    assert sub.dropped == 0


async def test_close_ends_iteration_and_unsubscribes() -> None:
    bus = Bus()
    sub = bus.subscribe(Topic.TICK)
    assert bus.subscriber_count(Topic.TICK) == 1

    async def consume() -> list[Tick]:
        return [p async for _, p in sub]  # type: ignore[misc]

    task = asyncio.create_task(consume())
    bus.publish(Topic.TICK, TICK)
    await asyncio.sleep(0)
    sub.close()
    assert await asyncio.wait_for(task, 1) == [TICK]
    assert bus.subscriber_count(Topic.TICK) == 0
    bus.publish(Topic.TICK, TICK)  # no subscribers: fine


async def test_close_wakes_a_full_lossy_queue() -> None:
    bus = Bus()
    sub = bus.subscribe(Topic.TICK, maxsize=1)
    bus.publish(Topic.TICK, TICK)
    sub.close()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(sub.get(), 1)


def test_context_manager_unsubscribes() -> None:
    bus = Bus()
    with bus.subscribe(Topic.TICK):
        assert bus.subscriber_count(Topic.TICK) == 1
    assert bus.subscriber_count(Topic.TICK) == 0


async def test_bus_close_ends_all_subscriptions_and_rejects_publish() -> None:
    bus = Bus()
    sub = bus.subscribe(Topic.ACCOUNT)
    bus.close()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(sub.get(), 1)
    with pytest.raises(BusClosed):
        bus.publish(Topic.TICK, TICK)


def test_subscribe_validation() -> None:
    bus = Bus()
    with pytest.raises(ValueError, match="at least one topic"):
        bus.subscribe()
    with pytest.raises(ValueError, match="maxsize"):
        bus.subscribe(Topic.TICK, maxsize=0)
