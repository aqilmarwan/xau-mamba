from __future__ import annotations

import asyncio
import datetime as dt
import json
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

import pytest

from engine.contracts import SessionInterval, Tick
from engine.market_data.backfill import DAY_NS, backfill_ticks
from engine.market_data.recorder import Gap, TickRecorder
from engine.storage.parquet_store import read_ticks

S = 1_000_000_000
WED_NOON = int(dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.UTC).timestamp()) * S
SAT_NOON = WED_NOON + 3 * 86_400 * S
WEEKDAYS = [
    SessionInterval(start_s=d * 86_400 + 23 * 3600, end_s=(d + 1) * 86_400 + 22 * 3600)
    for d in range(5)
]


def tick(ts_ns: int, bid: str = "2650.00", ask: str = "2650.20") -> Tick:
    return Tick(ts_ns=ts_ns, recv_ts_ns=ts_ns + 1000, bid=Decimal(bid), ask=Decimal(ask))


def recorder(tmp_path: Path, **kw: object) -> TickRecorder:
    return TickRecorder(tmp_path, "XAUUSD", lambda: WEEKDAYS, gap_alert_s=5.0, **kw)  # type: ignore[arg-type]


async def test_flush_writes_parquet_and_roundtrips(tmp_path: Path) -> None:
    rec = recorder(tmp_path)
    ticks = [
        tick(WED_NOON + i * S // 10, bid=f"2650.{i:02d}", ask=f"2651.{i:02d}") for i in range(30)
    ]
    for t in ticks:
        rec.add(t)
    assert rec.buffered == 30
    files = await rec.flush()
    assert files
    assert rec.buffered == 0
    assert rec.written == 30
    assert read_ticks(tmp_path, "XAUUSD") == ticks
    assert await rec.flush() == []


async def test_gap_detected_only_while_market_open(tmp_path: Path) -> None:
    gaps: list[Gap] = []
    rec = recorder(tmp_path, on_gap=gaps.append)
    rec.add(tick(WED_NOON))
    rec.add(tick(WED_NOON + 4 * S))  # 4 s: fine
    rec.add(tick(WED_NOON + 14 * S))  # 10 s while open: gap
    rec.add(tick(SAT_NOON))  # across the weekend close: not a gap
    rec.add(tick(SAT_NOON + 100 * S))  # market closed on Saturday: not a gap
    assert [g.seconds for g in gaps] == [10.0]
    lines = (tmp_path / "XAUUSD" / "gaps.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["seconds"] == 10.0


async def test_gap_callback_errors_do_not_break_recording(tmp_path: Path) -> None:
    def boom(_g: Gap) -> None:
        raise RuntimeError("bug")

    rec = recorder(tmp_path, on_gap=boom)
    rec.add(tick(WED_NOON))
    rec.add(tick(WED_NOON + 60 * S))
    assert rec.buffered == 2
    assert len(rec.gaps) == 1


async def stream(ticks: list[Tick], delay: float = 0.0) -> AsyncIterator[Tick]:
    for t in ticks:
        if delay:
            await asyncio.sleep(delay)
        yield t


async def test_run_flushes_on_size_and_on_exit(tmp_path: Path) -> None:
    rec = recorder(tmp_path, flush_every_s=60, max_buffer=10)
    ticks = [tick(WED_NOON + i * S // 100) for i in range(25)]
    await rec.run(stream(ticks, delay=0.001))
    assert rec.written == 25
    assert rec.buffered == 0
    assert len(read_ticks(tmp_path, "XAUUSD")) == 25


async def test_failed_flush_keeps_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = recorder(tmp_path)
    rec.add(tick(WED_NOON))

    def fail(*_a: object) -> list[Path]:
        raise OSError("disk full")

    monkeypatch.setattr("engine.market_data.recorder.write_ticks", fail)
    with pytest.raises(OSError, match="disk full"):
        await rec.flush()
    assert rec.buffered == 1
    monkeypatch.undo()
    await rec.flush()
    assert rec.written == 1


class FakeSource:
    def __init__(self, ticks: list[Tick]) -> None:
        self.data = ticks
        self.calls: list[tuple[int, int]] = []

    async def ticks(self, start_ns: int, end_ns: int) -> list[Tick]:
        self.calls.append((start_ns, end_ns))
        return [t for t in self.data if start_ns <= t.ts_ns <= end_ns]


async def test_backfill_day_by_day(tmp_path: Path) -> None:
    day0 = WED_NOON - WED_NOON % DAY_NS
    data = [tick(day0 + h * 3600 * S) for h in range(0, 48, 6)]
    src = FakeSource(data)
    res = await backfill_ticks(src, tmp_path, "XAUUSD", day0, day0 + 3 * DAY_NS)
    assert (res.days, res.ticks, res.empty_days) == (3, len(data), 1)
    assert len(src.calls) == 3
    assert read_ticks(tmp_path, "XAUUSD") == data
    with pytest.raises(ValueError, match="after"):
        await backfill_ticks(src, tmp_path, "XAUUSD", 5, 5)
