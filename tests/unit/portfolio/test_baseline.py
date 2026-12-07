from __future__ import annotations

import datetime as dt
import stat
from decimal import Decimal
from pathlib import Path

import pytest

from engine.contracts import SessionInterval
from engine.portfolio.baseline import BaselineError, EquityBaseline

S = 1_000_000_000
WEEKDAYS = [
    SessionInterval(start_s=d * 86_400 + 23 * 3600, end_s=(d + 1) * 86_400 + 22 * 3600)
    for d in range(5)
]
WED_NOON = int(dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.UTC).timestamp()) * S
THU_NOON = WED_NOON + 86_400 * S


def make(path: Path, account: int = 1) -> EquityBaseline:
    return EquityBaseline(account, lambda: WEEKDAYS, path)


def test_first_observation_sets_everything_and_persists(tmp_path: Path) -> None:
    p = tmp_path / "state" / "baseline.json"
    b = make(p).observe(Decimal("125"), WED_NOON)
    assert (b.start_capital, b.day_start_equity, b.peak_equity) == (Decimal(125),) * 3
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_peak_and_day_roll_and_restart(tmp_path: Path) -> None:
    p = tmp_path / "b.json"
    bl = make(p)
    bl.observe(Decimal("125"), WED_NOON)
    bl.observe(Decimal("140"), WED_NOON + 60 * S)
    b = bl.observe(Decimal("110"), WED_NOON + 120 * S)
    assert (b.start_capital, b.day_start_equity, b.peak_equity) == (
        Decimal(125),
        Decimal(125),
        Decimal(140),
    )
    # restart: values survive; next trading day (after the 22:00-23:00 break) rolls day start
    b2 = make(p).observe(Decimal("100"), THU_NOON)
    assert (b2.start_capital, b2.day_start_equity, b2.peak_equity) == (
        Decimal(125),
        Decimal(100),
        Decimal(140),
    )


def test_other_account_or_corrupt_file_refused(tmp_path: Path) -> None:
    p = tmp_path / "b.json"
    make(p, account=1).observe(Decimal(1), WED_NOON)
    with pytest.raises(BaselineError, match="another account"):
        make(p, account=2)
    p.write_text("{oops")
    with pytest.raises(BaselineError, match="corrupt"):
        make(p)
