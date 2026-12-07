from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path

import pyarrow.parquet as pq

from engine.contracts import Bar, Tick
from engine.storage import read_bars, read_ticks, write_bars, write_ticks

DAY1 = 1_765_000_000_000_000_000  # 2025-12-06 06:26 UTC
DAY2 = DAY1 + 86_400 * 1_000_000_000


def _tick(ts: int, bid: str = "2650.12", ask: str = "2650.27") -> Tick:
    return Tick(ts_ns=ts, recv_ts_ns=ts + 100, bid=D(bid), ask=D(ask))


def test_ticks_roundtrip_partitioned_by_day(tmp_path: Path) -> None:
    ticks = [_tick(DAY1 + 1), _tick(DAY1 + 2, "2650.13", "2650.28"), _tick(DAY2 + 1)]
    files = write_ticks(tmp_path, "XAUUSD", ticks)
    assert len(files) == 2
    assert {f.parent.name for f in files} == {"date=2025-12-06", "date=2025-12-07"}
    assert all(f.parent.parent.name == "XAUUSD" for f in files)
    assert read_ticks(tmp_path, "XAUUSD") == ticks


def test_ticks_exact_decimals_and_columns(tmp_path: Path) -> None:
    (f,) = write_ticks(tmp_path, "XAUUSD", [_tick(DAY1, "2650.12345", "2650.2")])
    table = pq.read_table(f)
    assert table.column_names == ["ts_ns", "recv_ts_ns", "bid", "ask"]
    (t,) = read_ticks(tmp_path, "XAUUSD")
    assert t.bid == D("2650.12345")
    assert t.ask == D("2650.2")


def test_ticks_range_filter_and_append(tmp_path: Path) -> None:
    write_ticks(tmp_path, "XAUUSD", [_tick(DAY1 + i) for i in range(5)])
    write_ticks(tmp_path, "XAUUSD", [_tick(DAY1 + 10)])  # a second file, same day
    got = read_ticks(tmp_path, "XAUUSD", DAY1 + 2, DAY1 + 11)
    assert [t.ts_ns for t in got] == [DAY1 + 2, DAY1 + 3, DAY1 + 4, DAY1 + 10]
    assert read_ticks(tmp_path, "XAUUSD", DAY2, DAY2 + 5) == []
    assert read_ticks(tmp_path, "NOPE") == []


def test_no_temp_files_left(tmp_path: Path) -> None:
    write_ticks(tmp_path, "XAUUSD", [_tick(DAY1)])
    assert not list(tmp_path.rglob("*.tmp"))


def _bar(ts: int, tf: str = "1m", c: str = "2650.5") -> Bar:
    return Bar(
        tf=tf,
        open_ts_ns=ts,
        o=D("2650.1"),
        h=D("2651"),
        l=D("2650"),
        c=D(c),
        n_ticks=12,
        spread_avg=D("0.15"),
        closed=True,
    )


def test_bars_roundtrip_and_last_write_wins(tmp_path: Path) -> None:
    files = write_bars(tmp_path, "XAUUSD", [_bar(DAY1), _bar(DAY1 + 60, "15s"), _bar(DAY1 + 60)])
    assert {f.parent.parent.name for f in files} == {"tf=1m", "tf=15s"}
    write_bars(tmp_path, "XAUUSD", [_bar(DAY1, c="2660")])  # rewrite of the first bar
    got = read_bars(tmp_path, "XAUUSD", "1m")
    assert [b.open_ts_ns for b in got] == [DAY1, DAY1 + 60]
    assert got[0].c == D("2660")
    assert read_bars(tmp_path, "XAUUSD", "5s") == []
