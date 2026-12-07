"""Columnar tick storage for the backtest (owner: quant-research).

``TickArrays`` holds prices as int64 *points* (price x 10^digits), which keeps generation and
I/O vectorised and exact. ``iter_ticks`` turns rows into validated ``Tick`` contracts with
exact ``Decimal`` prices.

Parquet layout (CONTRACTS §8): ``<root>/<SYMBOL>/date=YYYY-MM-DD/*.parquet`` with columns
``ts_ns, recv_ts_ns, bid, ask``. This module writes bid/ask as Decimal strings. On read it
accepts strings, decimal128 or float64 (floats are snapped to the ``digits`` grid).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from engine.contracts import Tick

I64 = npt.NDArray[np.int64]
NS_PER_DAY = 86_400 * 1_000_000_000


@dataclass(frozen=True)
class TickArrays:
    ts_ns: I64
    recv_ts_ns: I64
    bid_pts: I64
    ask_pts: I64
    digits: int

    def __post_init__(self) -> None:
        n = len(self.ts_ns)
        if not (len(self.recv_ts_ns) == len(self.bid_pts) == len(self.ask_pts) == n):
            raise ValueError("column lengths differ")
        if n and np.any(np.diff(self.ts_ns) < 0):
            raise ValueError("ts_ns must be non-decreasing")
        if n and (np.any(self.bid_pts <= 0) or np.any(self.ask_pts < self.bid_pts)):
            raise ValueError("require 0 < bid <= ask")

    def __len__(self) -> int:
        return len(self.ts_ns)

    def slice(self, start: int, stop: int) -> TickArrays:
        return TickArrays(
            self.ts_ns[start:stop],
            self.recv_ts_ns[start:stop],
            self.bid_pts[start:stop],
            self.ask_pts[start:stop],
            self.digits,
        )

    def between(self, start_ns: int | None, end_ns: int | None) -> TickArrays:
        """Rows with start_ns <= ts_ns < end_ns (None = unbounded)."""
        lo = 0 if start_ns is None else int(np.searchsorted(self.ts_ns, start_ns, "left"))
        hi = len(self) if end_ns is None else int(np.searchsorted(self.ts_ns, end_ns, "left"))
        return self.slice(lo, hi)

    def iter_ticks(self) -> Iterator[Tick]:
        d = self.digits
        cache: dict[int, Decimal] = {}

        def px(p: int) -> Decimal:
            v = cache.get(p)
            if v is None:
                v = Decimal(p).scaleb(-d)
                if len(cache) < 200_000:
                    cache[p] = v
            return v

        for ts, rts, b, a in zip(
            self.ts_ns.tolist(),
            self.recv_ts_ns.tolist(),
            self.bid_pts.tolist(),
            self.ask_pts.tolist(),
            strict=True,
        ):
            yield Tick(ts_ns=ts, recv_ts_ns=rts, bid=px(b), ask=px(a))

    def fingerprint(self) -> str:
        """Content hash, recorded in run metadata."""
        import hashlib

        h = hashlib.sha256()
        h.update(str(self.digits).encode())
        for arr in (self.ts_ns, self.recv_ts_ns, self.bid_pts, self.ask_pts):
            h.update(np.ascontiguousarray(arr, dtype="<i8").tobytes())
        return h.hexdigest()

    @staticmethod
    def concat(parts: list[TickArrays]) -> TickArrays:
        if not parts:
            raise ValueError("nothing to concatenate")
        digits = {p.digits for p in parts}
        if len(digits) != 1:
            raise ValueError("mixed digits")
        return TickArrays(
            np.concatenate([p.ts_ns for p in parts]),
            np.concatenate([p.recv_ts_ns for p in parts]),
            np.concatenate([p.bid_pts for p in parts]),
            np.concatenate([p.ask_pts for p in parts]),
            digits.pop(),
        )


def _to_points(col: pa.ChunkedArray, digits: int) -> I64:
    scale = 10**digits
    if pa.types.is_floating(col.type):
        vals = np.asarray(col.to_numpy(), dtype=np.float64)
        return np.asarray(np.rint(vals * scale), dtype=np.int64)
    out = np.empty(len(col), dtype=np.int64)
    for i, v in enumerate(col.to_pylist()):
        dec = Decimal(str(v)).scaleb(digits)
        if dec != dec.to_integral_value():
            raise ValueError(f"price {v} is off the {digits}-digit grid")
        out[i] = int(dec)
    return out


def read_ticks_parquet(
    root: Path,
    symbol: str,
    digits: int,
    start: date | None = None,
    end: date | None = None,
) -> TickArrays:
    """Load recorded ticks for ``symbol`` from ``root`` for dates in [start, end]."""
    base = root / symbol
    parts: list[TickArrays] = []
    for day_dir in sorted(base.glob("date=*")):
        day = date.fromisoformat(day_dir.name.removeprefix("date="))
        if (start and day < start) or (end and day > end):
            continue
        for f in sorted(day_dir.glob("*.parquet")):
            t = pq.read_table(f, columns=["ts_ns", "recv_ts_ns", "bid", "ask"])
            if t.num_rows == 0:
                continue
            t = t.take(pc.sort_indices(t, sort_keys=[("ts_ns", "ascending")]))
            parts.append(
                TickArrays(
                    np.asarray(t["ts_ns"].to_numpy(), dtype=np.int64),
                    np.asarray(t["recv_ts_ns"].to_numpy(), dtype=np.int64),
                    _to_points(t["bid"], digits),
                    _to_points(t["ask"], digits),
                    digits,
                )
            )
    if not parts:
        raise FileNotFoundError(f"no tick files for {symbol} under {base}")
    merged = TickArrays.concat(parts)
    order = np.argsort(merged.ts_ns, kind="stable")
    return TickArrays(
        merged.ts_ns[order],
        merged.recv_ts_ns[order],
        merged.bid_pts[order],
        merged.ask_pts[order],
        digits,
    )


def _points_to_str(pts: I64, digits: int) -> list[str]:
    return [str(Decimal(int(p)).scaleb(-digits)) for p in pts.tolist()]


def write_ticks_parquet(
    ticks: TickArrays, root: Path, symbol: str, name: str = "ticks"
) -> list[Path]:
    """Write ticks partitioned by UTC date. Returns the files written."""
    written: list[Path] = []
    if len(ticks) == 0:
        return written
    days = ticks.ts_ns // NS_PER_DAY
    for day in np.unique(days).tolist():
        idx = np.nonzero(days == day)[0]
        part = ticks.slice(int(idx[0]), int(idx[-1]) + 1)
        d = datetime.fromtimestamp(day * 86_400, tz=UTC).date()
        out_dir = root / symbol / f"date={d.isoformat()}"
        out_dir.mkdir(parents=True, exist_ok=True)
        table = pa.table(
            {
                "ts_ns": pa.array(part.ts_ns, type=pa.int64()),
                "recv_ts_ns": pa.array(part.recv_ts_ns, type=pa.int64()),
                "bid": pa.array(_points_to_str(part.bid_pts, ticks.digits), type=pa.string()),
                "ask": pa.array(_points_to_str(part.ask_pts, ticks.digits), type=pa.string()),
            }
        )
        path = out_dir / f"{name}.parquet"
        pq.write_table(table, path)
        written.append(path)
    return written


def infer_digits(root: Path, symbol: str, sample: int = 2000) -> int | None:
    """Price digits inferred from recorded Decimal prices (string or decimal128 columns): the
    largest number of significant decimals seen in up to ``sample`` bid/ask values of the first
    file. None if there are no files or the prices are floats (then digits must come from the
    SymbolSpec)."""
    files = sorted((root / symbol).glob("date=*/*.parquet"))
    if not files:
        return None
    t = pq.read_table(files[0], columns=["bid", "ask"])
    if pa.types.is_floating(t["bid"].type):
        return None
    digits = 0
    for col in ("bid", "ask"):
        for v in t[col].to_pylist()[:sample]:
            exp = Decimal(str(v)).normalize().as_tuple().exponent
            if isinstance(exp, int):
                digits = max(digits, -exp)
    return digits
