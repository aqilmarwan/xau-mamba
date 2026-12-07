"""Weekly trading-schedule helpers (SessionInterval = seconds from Sunday 00:00 UTC).

Holidays are not part of ``SymbolSpec.schedule`` and are therefore not modelled here.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from engine.contracts import SessionInterval

WEEK_S: Final = 7 * 86_400
_NS: Final = 1_000_000_000
# 1970-01-01 was a Thursday, so Sunday 1970-01-04 00:00 UTC starts a week.
_SUNDAY_EPOCH_S: Final = 3 * 86_400


def week_seconds(ts_ns: int) -> int:
    """Whole seconds since the most recent Sunday 00:00 UTC."""
    return (ts_ns // _NS - _SUNDAY_EPOCH_S) % WEEK_S


def week_start_ns(ts_ns: int) -> int:
    return ts_ns - week_seconds(ts_ns) * _NS - ts_ns % _NS


def is_open(schedule: Sequence[SessionInterval], ts_ns: int) -> bool:
    s = week_seconds(ts_ns)
    return any(iv.start_s <= s < iv.end_s for iv in schedule)


def next_close_ns(schedule: Sequence[SessionInterval], ts_ns: int) -> int | None:
    """When the open session containing ``ts_ns`` closes (None if closed now). A session
    ending at the week boundary continues into an interval starting at second 0."""
    s = week_seconds(ts_ns)
    base = week_start_ns(ts_ns)
    for iv in schedule:
        if iv.start_s <= s < iv.end_s:
            if iv.end_s == WEEK_S:
                cont = [x for x in schedule if x.start_s == 0]
                if cont:
                    return base + (WEEK_S + max(x.end_s for x in cont)) * _NS
            return base + iv.end_s * _NS
    return None


def open_throughout(schedule: Sequence[SessionInterval], start_ns: int, end_ns: int) -> bool:
    """True if the market was open for the whole of [start_ns, end_ns]."""
    close = next_close_ns(schedule, start_ns)
    return close is not None and end_ns < close
