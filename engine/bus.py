"""In-process asyncio pub/sub (CONTRACTS §6).

- ``publish`` is synchronous and never blocks the event loop, so a slow consumer can never
  delay order handling.
- Every published payload is type-checked against ``TOPIC_PAYLOAD``; a wrong type is a bug
  and raises immediately.
- Lossy topics (tick, bar, latency) use bounded queues that drop the oldest item when full.
  All other topics (orders, risk, account, ...) are lossless: their queues are unbounded,
  because silently dropping an execution report or a risk action is never acceptable.
  Drops are counted per subscription and exposed for monitoring.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Final

from pydantic import BaseModel

from engine.contracts.topics import LOSSY_TOPICS, TOPIC_PAYLOAD, Topic

DEFAULT_LOSSY_MAXSIZE: Final = 1024


class BusClosed(Exception):
    """Raised when publishing to a closed bus."""


class Subscription:
    """An async iterator over the payloads of one or more topics."""

    def __init__(self, bus: Bus, topics: frozenset[Topic], maxsize: int) -> None:
        self._bus = bus
        self.topics = topics
        self._lossy = topics <= LOSSY_TOPICS
        self._queue: asyncio.Queue[tuple[Topic, BaseModel] | None] = asyncio.Queue(
            maxsize=maxsize if self._lossy else 0
        )
        self.dropped = 0
        self._closed = False

    def _offer(self, topic: Topic, payload: BaseModel) -> None:
        if self._closed:
            return
        if self._lossy and self._queue.full():
            self._queue.get_nowait()
            self.dropped += 1
        self._queue.put_nowait((topic, payload))

    async def get(self) -> tuple[Topic, BaseModel]:
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._bus._unsubscribe(self)
        # Wake a pending consumer. Bypass maxsize: the sentinel must always fit.
        if self._lossy and self._queue.full():
            self._queue.get_nowait()
        self._queue.put_nowait(None)

    def __aiter__(self) -> AsyncIterator[tuple[Topic, BaseModel]]:
        return self

    async def __anext__(self) -> tuple[Topic, BaseModel]:
        return await self.get()

    def __enter__(self) -> Subscription:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class Bus:
    def __init__(self) -> None:
        self._subs: dict[Topic, list[Subscription]] = {t: [] for t in Topic}
        self._closed = False

    def subscribe(self, *topics: Topic, maxsize: int = DEFAULT_LOSSY_MAXSIZE) -> Subscription:
        """Subscribe to ``topics``. ``maxsize`` applies only when every topic is lossy."""
        if not topics:
            raise ValueError("subscribe() needs at least one topic")
        if maxsize < 1:
            raise ValueError("maxsize must be >= 1")
        sub = Subscription(self, frozenset(topics), maxsize)
        for t in sub.topics:
            self._subs[t].append(sub)
        return sub

    def publish(self, topic: Topic, payload: BaseModel) -> None:
        if self._closed:
            raise BusClosed(f"bus closed; cannot publish {topic}")
        expected = TOPIC_PAYLOAD[topic]
        if not isinstance(payload, expected):
            raise TypeError(
                f"topic {topic!s} expects {expected.__name__}, got {type(payload).__name__}"
            )
        for sub in tuple(self._subs[topic]):
            sub._offer(topic, payload)

    def subscriber_count(self, topic: Topic) -> int:
        return len(self._subs[topic])

    def close(self) -> None:
        """Close the bus and end every subscription."""
        self._closed = True
        for subs in self._subs.values():
            for sub in tuple(subs):
                sub.close()

    def _unsubscribe(self, sub: Subscription) -> None:
        for t in sub.topics:
            if sub in self._subs[t]:
                self._subs[t].remove(sub)
