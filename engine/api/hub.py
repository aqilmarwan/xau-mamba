"""WebSocket fan-out: one bus subscription, many clients (CONTRACTS §7).

Message: ``{"type": <topic>, "ts_ns": int, "data": <model JSON>}``. ``tick`` and ``account``
are coalesced (latest wins) to at most ``tick_hz`` messages per second; every other topic
is forwarded immediately and in order. A client that cannot keep up is disconnected (it
re-syncs from ``GET /state`` on reconnect) rather than allowed to grow memory unbounded.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

from pydantic import BaseModel

from engine.bus import Bus
from engine.contracts import TOPIC_PAYLOAD, Topic

log = logging.getLogger(__name__)

CLIENT_QUEUE_MAX = 5000
_COALESCED = frozenset({Topic.TICK, Topic.ACCOUNT})


def envelope(topic: Topic, payload: BaseModel, now_ns: int | None = None) -> str:
    ts = getattr(payload, "ts_ns", None)
    if not isinstance(ts, int):
        ts = now_ns if now_ns is not None else time.time_ns()
    return f'{{"type":"{topic.value}","ts_ns":{ts},"data":{payload.model_dump_json()}}}'


class Client:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=CLIENT_QUEUE_MAX)
        self.overflowed = False

    def offer(self, msg: str) -> None:
        if self.overflowed:
            return
        try:
            self.queue.put_nowait(msg)
        except asyncio.QueueFull:
            self.overflowed = True
            # Drop everything and wake the sender so it can close the socket.
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)


class Hub:
    def __init__(
        self, bus: Bus, tick_hz: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._bus = bus
        self._interval = 1.0 / tick_hz
        self._clock = clock
        self.clients: set[Client] = set()
        self._pending: dict[Topic, BaseModel] = {}
        self._last_sent: dict[Topic, float] = {}

    def add(self) -> Client:
        c = Client()
        self.clients.add(c)
        return c

    def remove(self, c: Client) -> None:
        self.clients.discard(c)

    def _broadcast(self, msg: str) -> None:
        for c in tuple(self.clients):
            c.offer(msg)

    def on_event(self, topic: Topic, payload: BaseModel) -> None:
        if topic in _COALESCED:
            now = self._clock()
            if now - self._last_sent.get(topic, -1e9) >= self._interval:
                self._last_sent[topic] = now
                self._pending.pop(topic, None)
                self._broadcast(envelope(topic, payload))
            else:
                self._pending[topic] = payload
            return
        self._broadcast(envelope(topic, payload))

    def _flush_pending(self) -> None:
        for topic, payload in list(self._pending.items()):
            self._last_sent[topic] = self._clock()
            self._broadcast(envelope(topic, payload))
        self._pending.clear()

    async def run(self) -> None:
        with self._bus.subscribe(*TOPIC_PAYLOAD) as sub:
            flusher = asyncio.create_task(self._flusher())
            try:
                async for topic, payload in sub:
                    self.on_event(topic, payload)
            finally:
                flusher.cancel()

    async def _flusher(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            if self._pending:
                self._flush_pending()
