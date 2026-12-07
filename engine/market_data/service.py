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
import time
from collections.abc import Callable, Sequence

from engine.bus import Bus
from engine.contracts import Bar, BrokerGateway, SymbolSpec, Tick, Topic
from engine.market_data.bars import BarBuilder
from engine.market_data.recorder import TickRecorder
from engine.market_data.spec_archive import SpecArchive
from engine.transport.errors import BrokerError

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
        resubscribe_s: float = 0.5,
        spec_archive: SpecArchive | None = None,
        clock_ns: Callable[[], int] = time.time_ns,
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
        self._stopped = False
        self._resubscribe_s = resubscribe_s
        self.spec_archive = spec_archive
        self._clock = clock_ns
        self._archive(spec)

    def update_spec(self, spec: SymbolSpec) -> None:
        """Adopt a refreshed spec (call on every periodic ``symbol_spec()`` refresh); a changed
        spec is snapshotted next to the ticks for research."""
        self.spec = spec
        self._archive(spec)

    def _archive(self, spec: SymbolSpec) -> None:
        if self.spec_archive is None:
            return
        try:
            self.spec_archive.record(spec, self._clock())
        except OSError:
            log.exception("could not write the spec snapshot")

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

    def stop(self) -> None:
        """Do not re-subscribe when the current tick stream ends (``run`` then returns)."""
        self._stopped = True

    async def run(self) -> None:
        """Consume the gateway's tick stream; re-subscribe whenever it ends (the gateway
        replaced its session) until ``stop()`` or cancellation. Flushes the recorder on exit."""
        flusher = (
            asyncio.create_task(self.recorder.flush_loop()) if self.recorder is not None else None
        )
        try:
            while not self._stopped:
                try:
                    async for tick in self._gw.subscribe_ticks(self.spec.symbol_id):
                        self.handle(tick)
                except (BrokerError, ConnectionError) as e:
                    log.warning("tick subscription failed: %r", e)
                if self._stopped:
                    break
                log.warning("tick stream ended; re-subscribing")
                await asyncio.sleep(self._resubscribe_s)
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
