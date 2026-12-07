"""Historical backfill into the Parquet tick store (BRIEF §7: pull whatever history exists).

Downloads day by day (bounded memory, resumable by re-running a range) through the
transport's ``HistoryDownloader``, whose requests pass the 5 req/s historical limiter.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

from engine.contracts import Tick
from engine.storage.parquet_store import write_ticks

log = logging.getLogger(__name__)

DAY_NS: Final = 86_400 * 1_000_000_000


class TickSource(Protocol):
    async def ticks(self, start_ns: int, end_ns: int) -> list[Tick]: ...


@dataclass(frozen=True, slots=True)
class BackfillResult:
    days: int
    ticks: int
    empty_days: int
    files: list[Path]


async def backfill_ticks(
    source: TickSource, ticks_dir: Path, symbol: str, start_ns: int, end_ns: int
) -> BackfillResult:
    """Download ``[start_ns, end_ns)`` one UTC day at a time and write each day to Parquet."""
    if end_ns <= start_ns:
        raise ValueError("end_ns must be after start_ns")
    day0 = start_ns - start_ns % DAY_NS
    days = ticks_n = empty = 0
    files: list[Path] = []
    lo = start_ns
    d = day0
    while lo < end_ns:
        hi = min(end_ns, d + DAY_NS)
        chunk = [t for t in await source.ticks(lo, hi - 1) if lo <= t.ts_ns < hi]
        days += 1
        if chunk:
            files.extend(await asyncio.to_thread(write_ticks, ticks_dir, symbol, chunk))
            ticks_n += len(chunk)
        else:
            empty += 1
        log.info("backfill %s: %d ticks for day starting %d", symbol, len(chunk), d)
        d += DAY_NS
        lo = d
    return BackfillResult(days=days, ticks=ticks_n, empty_days=empty, files=files)
