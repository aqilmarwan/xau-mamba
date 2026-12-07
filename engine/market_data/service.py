"""Market-data service: gateway ticks -> bus ``tick`` / ``bar`` + tick recorder (T2 wiring).

Owner of ``subscribe_ticks`` for the engine. For every tick, in this order:
1. synchronous listeners (lossless, in-process: e.g. the strategy loop and risk
   ``check_limits``), called inline; they must be fast and must not raise;
2. ``tick`` on the bus (lossy topic, for the dashboard);
3. the shared ``BarBuilder`` (strict=False: out-of-order ticks are dropped and counted); every
   closed bar goes to the bar listeners and then to ``bar`` on the bus;
4. the ``TickRecorder`` buffer (flushed to Parquet in the background).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Sequence

from engine.bus import Bus
from engine.contracts import Bar, BrokerGateway, SymbolSpec, Tick, Topic
from engine.market_data.bars import BarBuilder
from engine.market_data.recorder import TickRecorder

log = logging.getLogger(__name__)


class MarketDataService:
    def __init__(
        self,
        gateway: BrokerGateway,
        bus: Bus,
        *,
        spec: SymbolSpec,
        timeframes: Sequence[str],
        recorder: TickRecorder | None = None,
    ) -> None:
        self._gw = gateway
        self._bus = bus
        self.spec = spec
        self.bars = BarBuilder(tuple(timeframes), strict=False)
        self.recorder = recorder
        self._tick_listeners: list[Callable[[Tick], None]] = []
        self._bar_listeners: list[Callable[[Bar], None]] = []
        self.last_tick: Tick | None = None
        self.ticks = 0

    def on_tick(self, fn: Callable[[Tick], None]) -> None:
        self._tick_listeners.append(fn)

    def on_bar(self, fn: Callable[[Bar], None]) -> None:
        self._bar_listeners.append(fn)

    def handle(self, tick: Tick) -> list[Bar]:
        """Process one tick (public for replay and tests). Returns the bars it closed."""
        self.last_tick = tick
        self.ticks += 1
        for fn in self._tick_listeners:
            try:
                fn(tick)
            except Exception:
                log.exception("tick listener failed")
        self._bus.publish(Topic.TICK, tick)
        closed = self.bars.update(tick)
        for bar in closed:
            for fb in self._bar_listeners:
                try:
                    fb(bar)
                except Exception:
                    log.exception("bar listener failed")
            self._bus.publish(Topic.BAR, bar)
        if self.recorder is not None:
            self.recorder.add(tick)
        return closed

    async def run(self) -> None:
        """Consume the gateway's tick stream until it ends (gateway closed) or cancellation."""
        flusher = (
            asyncio.create_task(self.recorder.flush_loop()) if self.recorder is not None else None
        )
        try:
            async for tick in self._gw.subscribe_ticks(self.spec.symbol_id):
                self.handle(tick)
        finally:
            if flusher is not None:
                flusher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await flusher
            if self.recorder is not None:
                try:
                    await self.recorder.flush()
                except Exception:
                    log.exception("final tick flush failed")
