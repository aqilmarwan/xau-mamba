"""Tick recorder: buffered Parquet writes (CONTRACTS §8 layout) with gap detection.

- ``add(tick)`` is synchronous and cheap (append to a buffer); it never blocks the loop.
- ``flush()`` writes the buffer through ``engine.storage.parquet_store.write_ticks`` in a
  worker thread. ``run()`` flushes every ``flush_every_s`` or when ``max_buffer`` ticks are
  waiting, and once more on exit, so a clean stop loses nothing.
- A **gap** is an interval longer than ``gap_alert_s`` between two consecutive ticks while the
  market was open for the whole interval (weekly schedule). Gaps are logged, reported to
  ``on_gap`` and appended to ``<ticks_dir>/<SYMBOL>/gaps.jsonl`` for data-quality checks.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from engine.contracts import SessionInterval, Tick
from engine.market_data.schedule import open_throughout
from engine.storage.parquet_store import write_ticks

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Gap:
    start_ns: int  # last tick before the gap
    end_ns: int  # first tick after the gap
    seconds: float


class TickRecorder:
    def __init__(
        self,
        ticks_dir: Path,
        symbol: str,
        schedule: Callable[[], Sequence[SessionInterval]],
        *,
        gap_alert_s: float = 5.0,
        flush_every_s: float = 10.0,
        max_buffer: int = 20_000,
        on_gap: Callable[[Gap], None] | None = None,
    ) -> None:
        self.ticks_dir = ticks_dir
        self.symbol = symbol
        self._schedule = schedule
        self._gap_ns = int(gap_alert_s * 1e9)
        self._flush_every_s = flush_every_s
        self._max_buffer = max_buffer
        self._on_gap = on_gap
        self._buf: list[Tick] = []
        self._last_ts: int | None = None
        self._flush_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self.gaps: list[Gap] = []
        self.written = 0
        self.files: list[Path] = []

    def add(self, tick: Tick) -> None:
        prev = self._last_ts
        if (
            prev is not None
            and tick.ts_ns - prev > self._gap_ns
            and open_throughout(self._schedule(), prev, tick.ts_ns)
        ):
            self._record_gap(Gap(prev, tick.ts_ns, (tick.ts_ns - prev) / 1e9))
        if prev is None or tick.ts_ns >= prev:
            self._last_ts = tick.ts_ns
        self._buf.append(tick)
        if len(self._buf) >= self._max_buffer:
            self._wake.set()

    def _record_gap(self, gap: Gap) -> None:
        self.gaps.append(gap)
        log.warning("tick gap %.1f s while market open (%s)", gap.seconds, self.symbol)
        if self._on_gap is not None:
            try:
                self._on_gap(gap)
            except Exception:
                log.exception("on_gap callback failed")
        path = self.ticks_dir / self.symbol / "gaps.jsonl"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(gap)) + "\n")
        except OSError:
            log.exception("could not append gap record")

    @property
    def buffered(self) -> int:
        return len(self._buf)

    async def flush(self) -> list[Path]:
        async with self._flush_lock:
            if not self._buf:
                return []
            batch, self._buf = self._buf, []
            try:
                files = await asyncio.to_thread(write_ticks, self.ticks_dir, self.symbol, batch)
            except Exception:
                self._buf = batch + self._buf  # keep the data for the next attempt
                raise
            self.written += len(batch)
            self.files.extend(files)
            return files

    async def run(self, ticks: AsyncIterator[Tick]) -> None:
        """Record ``ticks`` until the iterator ends or the task is cancelled."""
        flusher = asyncio.create_task(self.flush_loop())
        try:
            async for tick in ticks:
                self.add(tick)
        finally:
            flusher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await flusher
            await self.flush()

    async def flush_loop(self) -> None:
        """Periodic flusher for callers that feed ``add()`` themselves (see ``run``)."""
        while True:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._flush_every_s):
                    await self._wake.wait()
            self._wake.clear()
            try:
                await self.flush()
            except Exception:
                log.exception("tick flush failed; will retry")
