"""Latency recorder (BRIEF §6.2): publishes and aggregates ``LatencySample``s.

Stages used by the engine: ``signal_to_send`` and ``send_to_ack`` / ``send_to_fill``
(order manager), ``kill_to_flat`` (kill switch). ``run()`` also aggregates samples that other
components publish on the ``latency`` topic, so ``summary()`` covers everything.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from collections.abc import Callable
from typing import Final

from engine.bus import Bus
from engine.contracts import LatencySample, Topic

DEFAULT_WINDOW: Final = 1000


def percentile(values: list[float], p: float) -> float:
    s = sorted(values)
    return s[max(0, min(len(s) - 1, round(p / 100 * (len(s) - 1))))]


class LatencyRecorder:
    def __init__(
        self, bus: Bus, *, window: int = DEFAULT_WINDOW, clock_ns: Callable[[], int] = time.time_ns
    ) -> None:
        self._bus = bus
        self._clock = clock_ns
        self._samples: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=window))

    def record(self, stage: str, ms: float, ts_ns: int | None = None) -> LatencySample:
        """Publish a sample on ``latency`` (aggregated when it comes back through ``run``)."""
        sample = LatencySample(stage=stage, ms=max(0.0, ms), ts_ns=ts_ns or self._clock())
        self._bus.publish(Topic.LATENCY, sample)
        return sample

    def add(self, sample: LatencySample) -> None:
        self._samples[sample.stage].append(sample.ms)

    async def run(self) -> None:
        with self._bus.subscribe(Topic.LATENCY, maxsize=10_000) as sub:
            async for _topic, payload in sub:
                if isinstance(payload, LatencySample):
                    self.add(payload)

    def summary(self) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for stage, values in self._samples.items():
            v = list(values)
            if v:
                out[stage] = {
                    "n": float(len(v)),
                    "p50": percentile(v, 50),
                    "p95": percentile(v, 95),
                    "p99": percentile(v, 99),
                    "max": max(v),
                }
        return out
