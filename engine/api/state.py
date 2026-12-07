"""In-memory view of the latest bus state, served by ``GET /state`` and the latency summary."""

from __future__ import annotations

import logging
import time
from collections import deque
from decimal import Decimal

import numpy as np
from pydantic import BaseModel

from engine.api.models import LatencyPercentiles, LatencySummary, StateResponse
from engine.bus import Bus
from engine.contracts import (
    AccountState,
    ConnectionState,
    ConnectionStatus,
    GateStatus,
    KillState,
    LatencySample,
    Link,
    MarketState,
    PositionsSnapshot,
    Tick,
    Topic,
)

log = logging.getLogger(__name__)

LATENCY_WINDOW = 2000

_STATE_TOPICS = (
    Topic.TICK,
    Topic.ACCOUNT,
    Topic.POSITIONS,
    Topic.CONNECTION,
    Topic.GATE,
    Topic.KILL,
    Topic.LATENCY,
)


def percentiles(values: list[float]) -> LatencyPercentiles:
    arr = np.asarray(values, dtype=float)
    p50, p95, p99 = (float(x) for x in np.percentile(arr, [50, 95, 99]))
    return LatencyPercentiles(n=len(values), p50=p50, p95=p95, p99=p99)


class StateTracker:
    def __init__(self, stale_after_s: float) -> None:
        self.stale_after_s = stale_after_s
        self.account: AccountState | None = None
        self.snapshot = PositionsSnapshot(ts_ns=0, positions=[], working_orders=[])
        self.last_tick: Tick | None = None
        self._last_tick_mono: float | None = None
        self.connections: dict[Link, ConnectionStatus] = {}
        self.gate: dict[str, GateStatus] = {}
        self.kill = KillState(killed=False, reason=None, ts_ns=0)
        self.latency: dict[str, deque[float]] = {}

    def seed_latency(self, stage: str, values_newest_first: list[float]) -> None:
        d = self.latency.setdefault(stage, deque(maxlen=LATENCY_WINDOW))
        d.extend(reversed(values_newest_first[:LATENCY_WINDOW]))

    def apply(self, topic: Topic, payload: BaseModel) -> None:
        match payload:
            case Tick():
                self.last_tick = payload
                self._last_tick_mono = time.monotonic()
            case AccountState():
                self.account = payload
            case PositionsSnapshot():
                self.snapshot = payload
            case ConnectionStatus():
                self.connections[payload.link] = payload
            case GateStatus():
                self.gate[payload.strategy_id] = payload
            case KillState():
                self.kill = payload
            case LatencySample():
                self.latency.setdefault(payload.stage, deque(maxlen=LATENCY_WINDOW)).append(
                    payload.ms
                )
            case _:
                pass

    def market(self) -> MarketState:
        age = None if self._last_tick_mono is None else time.monotonic() - self._last_tick_mono
        api = self.connections.get(Link.OPENAPI)
        return MarketState(
            last_tick=self.last_tick,
            spread=self.last_tick.spread if self.last_tick else Decimal(0),
            stale=age is None or age > self.stale_after_s,
            connected=api is not None and api.state is ConnectionState.CONNECTED,
        )

    def response(self) -> StateResponse:
        return StateResponse(
            ts_ns=time.time_ns(),
            account=self.account,
            positions=self.snapshot.positions,
            working_orders=self.snapshot.working_orders,
            market=self.market(),
            gate=sorted(self.gate.values(), key=lambda g: g.strategy_id),
            connections=sorted(self.connections.values(), key=lambda c: c.link.value),
            kill=self.kill,
        )

    def latency_summary(self) -> LatencySummary:
        return LatencySummary(
            stages={s: percentiles(list(v)) for s, v in sorted(self.latency.items()) if v}
        )

    async def run(self, bus: Bus) -> None:
        """Consume the bus until it closes or the task is cancelled."""
        with bus.subscribe(*_STATE_TOPICS) as sub:
            async for topic, payload in sub:
                try:
                    self.apply(topic, payload)
                except Exception:
                    log.exception("state tracker failed on %s", topic)
