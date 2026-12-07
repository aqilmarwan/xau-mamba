"""Parquet helpers for ticks and bars (CONTRACTS §8).

Layout: ``<ticks_dir>/<SYMBOL>/date=YYYY-MM-DD/*.parquet`` (``ts_ns, recv_ts_ns, bid, ask``)
and ``<bars_dir>/<SYMBOL>/tf=<tf>/date=YYYY-MM-DD/*.parquet``. Prices are stored as
decimal128 so no float rounding enters the data. Every write creates a NEW uniquely named
file (written to a temp name then renamed), so a crash never corrupts existing data and
concurrent writers never clash. All functions are synchronous: call them through
``asyncio.to_thread`` from the event loop.
"""

from __future__ import annotations

import os
import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from engine.contracts import Bar, Tick

_PRICE = pa.decimal128(18, 8)
_SPREAD = pa.decimal128(18, 8)

TICK_SCHEMA = pa.schema(
    [
        ("ts_ns", pa.int64()),
        ("recv_ts_ns", pa.int64()),
        ("bid", _PRICE),
        ("ask", _PRICE),
    ]
)
BAR_SCHEMA = pa.schema(
    [
        ("tf", pa.string()),
        ("open_ts_ns", pa.int64()),
        ("o", _PRICE),
        ("h", _PRICE),
        ("l", _PRICE),
        ("c", _PRICE),
        ("n_ticks", pa.int64()),
        ("spread_avg", _SPREAD),
        ("closed", pa.bool_()),
    ]
)


def utc_date(ts_ns: int) -> date:
    return datetime.fromtimestamp(ts_ns / 1e9, tz=UTC).date()


def _day_bounds_ns(day: date) -> tuple[int, int]:
    lo = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()) * 1_000_000_000
    return lo, lo + 86_400 * 1_000_000_000


def _write_file(directory: Path, table: pa.Table) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    name = f"part-{uuid.uuid4().hex}.parquet"
    tmp = directory / f".{name}.tmp"
    pq.write_table(table, tmp, compression="zstd")
    final = directory / name
    os.replace(tmp, final)
    return final


def _dec(values: Sequence[Decimal]) -> pa.Array:
    return pa.array(list(values), type=_PRICE)


def tick_dir(ticks_dir: Path, symbol: str, day: date) -> Path:
    return ticks_dir / symbol / f"date={day.isoformat()}"


def bar_dir(bars_dir: Path, symbol: str, tf: str, day: date) -> Path:
    return bars_dir / symbol / f"tf={tf}" / f"date={day.isoformat()}"


def write_ticks(ticks_dir: Path, symbol: str, ticks: Iterable[Tick]) -> list[Path]:
    """Write ticks, split into one file per UTC day. Returns the files written."""
    by_day: dict[date, list[Tick]] = defaultdict(list)
    for t in ticks:
        by_day[utc_date(t.ts_ns)].append(t)
    out: list[Path] = []
    for day, items in sorted(by_day.items()):
        table = pa.table(
            {
                "ts_ns": pa.array([t.ts_ns for t in items], type=pa.int64()),
                "recv_ts_ns": pa.array([t.recv_ts_ns for t in items], type=pa.int64()),
                "bid": _dec([t.bid for t in items]),
                "ask": _dec([t.ask for t in items]),
            },
            schema=TICK_SCHEMA,
        )
        out.append(_write_file(tick_dir(ticks_dir, symbol, day), table))
    return out


def read_ticks(
    ticks_dir: Path, symbol: str, start_ns: int | None = None, end_ns: int | None = None
) -> list[Tick]:
    """Ticks sorted by ``ts_ns`` with ``start_ns <= ts_ns < end_ns``."""
    root = ticks_dir / symbol
    if not root.is_dir():
        return []
    files = _files_for_range(root, start_ns, end_ns)
    ticks: list[Tick] = []
    for f in files:
        rows = pq.read_table(f).to_pylist()
        for r in rows:
            ts = int(r["ts_ns"])
            if (start_ns is not None and ts < start_ns) or (end_ns is not None and ts >= end_ns):
                continue
            ticks.append(
                Tick(ts_ns=ts, recv_ts_ns=int(r["recv_ts_ns"]), bid=r["bid"], ask=r["ask"])
            )
    ticks.sort(key=lambda t: t.ts_ns)
    return ticks


def write_bars(bars_dir: Path, symbol: str, bars: Iterable[Bar]) -> list[Path]:
    by_key: dict[tuple[str, date], list[Bar]] = defaultdict(list)
    for b in bars:
        by_key[(b.tf, utc_date(b.open_ts_ns))].append(b)
    out: list[Path] = []
    for (tf, day), items in sorted(by_key.items()):
        table = pa.table(
            {
                "tf": pa.array([b.tf for b in items], type=pa.string()),
                "open_ts_ns": pa.array([b.open_ts_ns for b in items], type=pa.int64()),
                "o": _dec([b.o for b in items]),
                "h": _dec([b.h for b in items]),
                "l": _dec([b.l for b in items]),
                "c": _dec([b.c for b in items]),
                "n_ticks": pa.array([b.n_ticks for b in items], type=pa.int64()),
                "spread_avg": pa.array([b.spread_avg for b in items], type=_SPREAD),
                "closed": pa.array([b.closed for b in items], type=pa.bool_()),
            },
            schema=BAR_SCHEMA,
        )
        out.append(_write_file(bar_dir(bars_dir, symbol, tf, day), table))
    return out


def read_bars(
    bars_dir: Path, symbol: str, tf: str, start_ns: int | None = None, end_ns: int | None = None
) -> list[Bar]:
    """Bars sorted by ``open_ts_ns``; if a bar was written twice the LAST file wins."""
    root = bars_dir / symbol / f"tf={tf}"
    if not root.is_dir():
        return []
    files = _files_for_range(root, start_ns, end_ns)
    by_ts: dict[int, Bar] = {}
    for f in files:
        for r in pq.read_table(f).to_pylist():
            ts = int(r["open_ts_ns"])
            if (start_ns is not None and ts < start_ns) or (end_ns is not None and ts >= end_ns):
                continue
            by_ts[ts] = Bar(
                tf=r["tf"],
                open_ts_ns=ts,
                o=r["o"],
                h=r["h"],
                l=r["l"],
                c=r["c"],
                n_ticks=int(r["n_ticks"]),
                spread_avg=r["spread_avg"],
                closed=bool(r["closed"]),
            )
    return [by_ts[k] for k in sorted(by_ts)]


def _files_for_range(root: Path, start_ns: int | None, end_ns: int | None) -> list[Path]:
    files: list[Path] = []
    for part in sorted(root.glob("date=*")):
        if not part.is_dir():
            continue
        try:
            day = date.fromisoformat(part.name.removeprefix("date="))
        except ValueError:
            continue
        lo, hi = _day_bounds_ns(day)
        if (end_ns is not None and lo >= end_ns) or (start_ns is not None and hi <= start_ns):
            continue
        # Files are named by uuid so order is arbitrary; sort by mtime for "last write wins".
        files.extend(sorted(part.glob("*.parquet"), key=lambda p: (p.stat().st_mtime_ns, p.name)))
    return files
