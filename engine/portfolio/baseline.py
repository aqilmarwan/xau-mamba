"""Equity baselines for ``AccountState`` (start capital, day-start equity, peak equity).

The broker reports balance/equity/margin; these three reference values are ours and must
survive restarts, because the kill rules depend on them (BRIEF §5.2: -50% from start
capital, -40% from peak, -25% of start-of-day equity):

- ``start_capital``: the first equity ever observed for the account. Never changed by the
  engine; only a human resets it (delete the state file while the engine is stopped).
- ``day_start_equity``: the first equity observed in each trading day. The trading day is
  the risk engine's definition (``engine.risk.filters.trading_day_start_ns``) so both
  modules roll at the same instant.
- ``peak_equity``: running maximum.

Persisted atomically (0600) to a git-ignored JSON file (default ``state/equity_baseline.json``).
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Final

from engine.contracts import SessionInterval
from engine.risk.filters import trading_day_start_ns

DEFAULT_BASELINE_PATH: Final = Path("state/equity_baseline.json")


class BaselineError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Baseline:
    start_capital: Decimal
    day_start_equity: Decimal
    day_start_ns: int
    peak_equity: Decimal


class EquityBaseline:
    def __init__(
        self,
        account_id: int,
        schedule: Callable[[], Sequence[SessionInterval]],
        path: Path = DEFAULT_BASELINE_PATH,
    ) -> None:
        self._account_id = account_id
        self._schedule = schedule
        self._path = path
        self._state = self._load()

    @property
    def current(self) -> Baseline | None:
        return self._state

    def _load(self) -> Baseline | None:
        if not self._path.is_file():
            return None
        try:
            raw = json.loads(self._path.read_text())
            if int(raw["account_id"]) != self._account_id:
                raise BaselineError(
                    f"{self._path} belongs to another account; move it aside to start fresh"
                )
            return Baseline(
                start_capital=Decimal(raw["start_capital"]),
                day_start_equity=Decimal(raw["day_start_equity"]),
                day_start_ns=int(raw["day_start_ns"]),
                peak_equity=Decimal(raw["peak_equity"]),
            )
        except (KeyError, ValueError, TypeError, ArithmeticError):
            raise BaselineError(f"{self._path} is corrupt; fix or move it aside") from None

    def observe(self, equity: Decimal, ts_ns: int) -> Baseline:
        day_ns = trading_day_start_ns(self._schedule(), ts_ns)
        old = self._state
        if old is None:
            new = Baseline(equity, equity, day_ns, equity)
        else:
            new_day = day_ns > old.day_start_ns
            new = Baseline(
                start_capital=old.start_capital,
                day_start_equity=equity if new_day else old.day_start_equity,
                day_start_ns=day_ns if new_day else old.day_start_ns,
                peak_equity=max(old.peak_equity, equity),
            )
        if new != old:
            self._save(new)
            self._state = new
        return new

    def _save(self, b: Baseline) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = {
            "account_id": self._account_id,
            "start_capital": str(b.start_capital),
            "day_start_equity": str(b.day_start_equity),
            "day_start_ns": b.day_start_ns,
            "peak_equity": str(b.peak_equity),
        }
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".baseline-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
