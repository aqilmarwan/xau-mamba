"""Tick -> bar aggregation, shared by live and backtest (BRIEF §7: same code both ways).

Semantics (the single implementation used by both live and the backtest):
- Buckets are aligned to UTC epoch multiples of the timeframe (``5s``, ``15s``, ``1m``, ``1h``).
- o/h/l/c are built from the **mid** price; ``spread_avg`` is the mean ask-bid spread.
- A bar is emitted (``closed=True``) on the first tick whose timestamp is at or after the
  bucket's end, so it is never visible earlier than it could be live (no look-ahead).
- Buckets without ticks produce no bar. ``forming(tf)`` exposes the unfinished bar
  (``closed=False``) for display only; strategies must use closed bars.
- Out-of-order ticks (``ts_ns`` earlier than the last one): ``strict=True`` raises (backtest
  data must be ordered); ``strict=False`` drops and counts them (live feed robustness).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from engine.contracts import Bar, Tick

_TF_RE = re.compile(r"^(\d+)([smh])$")
_UNIT_NS = {"s": 1_000_000_000, "m": 60_000_000_000, "h": 3_600_000_000_000}


def timeframe_ns(tf: str) -> int:
    """Length of a timeframe such as ``"5s"``, ``"1m"`` or ``"1h"`` in nanoseconds."""
    m = _TF_RE.match(tf)
    if m is None or int(m.group(1)) <= 0:
        raise ValueError(f"unsupported timeframe {tf!r}; use e.g. 5s, 15s, 1m, 1h")
    return int(m.group(1)) * _UNIT_NS[m.group(2)]


@dataclass(slots=True)
class _Partial:
    open_ts_ns: int
    o: Decimal
    h: Decimal
    l: Decimal  # noqa: E741  (mirrors Bar)
    c: Decimal
    n: int
    spread_sum: Decimal

    def to_bar(self, tf: str, *, closed: bool) -> Bar:
        return Bar(
            tf=tf,
            open_ts_ns=self.open_ts_ns,
            o=self.o,
            h=self.h,
            l=self.l,
            c=self.c,
            n_ticks=self.n,
            spread_avg=self.spread_sum / self.n,
            closed=closed,
        )


class BarBuilder:
    """Aggregates ticks into closed bars for several timeframes at once."""

    def __init__(self, timeframes: tuple[str, ...] | list[str], *, strict: bool = True) -> None:
        if not timeframes:
            raise ValueError("at least one timeframe is required")
        # Shortest first: on a shared boundary strategies see the 5s bar before the 1m bar.
        self._tfs = sorted(((tf, timeframe_ns(tf)) for tf in set(timeframes)), key=lambda x: x[1])
        self._partial: dict[str, _Partial | None] = {tf: None for tf, _ in self._tfs}
        self._last_ts = -1
        self._strict = strict
        self.out_of_order = 0

    @property
    def timeframes(self) -> list[str]:
        return [tf for tf, _ in self._tfs]

    def update(self, tick: Tick) -> list[Bar]:
        """Feed one tick; return bars closed by its arrival (before the tick is included)."""
        if tick.ts_ns < self._last_ts:
            if self._strict:
                raise ValueError("ticks must be in non-decreasing ts_ns order")
            self.out_of_order += 1
            return []
        self._last_ts = tick.ts_ns
        mid = tick.mid
        spread = tick.spread
        closed: list[Bar] = []
        for tf, length in self._tfs:
            bucket = tick.ts_ns - tick.ts_ns % length
            cur = self._partial[tf]
            if cur is not None and bucket != cur.open_ts_ns:
                closed.append(cur.to_bar(tf, closed=True))
                cur = None
            if cur is None:
                self._partial[tf] = _Partial(bucket, mid, mid, mid, mid, 1, spread)
            else:
                if mid > cur.h:
                    cur.h = mid
                if mid < cur.l:
                    cur.l = mid
                cur.c = mid
                cur.n += 1
                cur.spread_sum += spread
        return closed

    def forming(self, tf: str) -> Bar | None:
        """The unfinished bar for ``tf`` (``closed=False``), for display only."""
        cur = self._partial.get(tf)
        return None if cur is None else cur.to_bar(tf, closed=False)
