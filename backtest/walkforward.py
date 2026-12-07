"""Walk-forward validation and parallel backtest jobs (owner: quant-research).

Method:
1. **Grid runs.** Each parameter set is backtested once over the whole dataset (in parallel,
   one process per job; results come back in input order, so the whole study is deterministic).
2. **Folds.** Trading days are split into rolling folds: ``train_days`` in-sample followed by
   ``test_days`` out-of-sample, advancing by ``test_days``.
3. **Selection.** For each fold, the parameter set with the best after-cost gate-basis Sharpe
   on trades CLOSED inside the train window is chosen (it needs at least
   ``min_select_trades``; ties go to the earlier grid entry). Only past data is used.
4. **Stitched out-of-sample run.** One continuous backtest over all test windows with a
   ``SwitchingStrategy`` that trades each fold's chosen parameters only inside that fold's test
   window. Every candidate sees every bar from the start, so each is warmed up. This gives a
   single realistic equity path (compounding, risk state, kills) made only of
   out-of-sample decisions.

"Edge mode" (``relaxed_limits``) keeps every risk check and the sizing of the locked
``risk.yaml``, but disables the kill switches, the daily loss limit and the loss cooldown, so
that a run is not cut short and the per-trade edge can be measured over the whole sample. It is
a MEASUREMENT device only: risk of ruin under the real limits comes from the Monte Carlo on
those trades, and from a separate as-live run with the unmodified config.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from backtest.data import TickArrays, read_ticks_parquet
from backtest.engine import run_backtest
from backtest.metrics import gate_returns, gate_sharpe
from backtest.records import BacktestResult
from backtest.settings import BacktestSettings
from backtest.synthetic import SyntheticConfig, generate_ticks
from engine.config import NewsCalendar, RiskConfig
from engine.contracts import Bar, Signal, Strategy, SymbolSpec, Tick
from engine.market_data.bars import timeframe_ns
from engine.risk import DefaultRiskEngine
from engine.risk.filters import next_trading_day_start_ns, trading_day_start_ns
from engine.strategies.momentum_v1 import MomentumV1

# ---------------------------------------------------------------------------- data sources


@dataclass(frozen=True)
class SyntheticSource:
    cfg: SyntheticConfig
    label: str = "SYNTHETIC"


@dataclass(frozen=True)
class ParquetSource:
    root: str
    symbol: str
    digits: int
    start: date | None = None
    end: date | None = None
    label: str = "RECORDED"


DataSource = SyntheticSource | ParquetSource


@lru_cache(maxsize=2)
def load_ticks(src: DataSource) -> TickArrays:
    """Ticks for ``src``, cached per process (workers load each dataset once)."""
    if isinstance(src, SyntheticSource):
        return generate_ticks(src.cfg)
    return read_ticks_parquet(Path(src.root), src.symbol, src.digits, src.start, src.end)


# ---------------------------------------------------------------------------- strategies

StrategyFactory = Callable[[dict[str, Any], int], Strategy]

STRATEGIES: dict[str, StrategyFactory] = {
    "momentum_v1": lambda params, digits: MomentumV1.from_config(params, digits),
}


class SwitchingStrategy:
    """Feeds every bar and tick to all candidates (all stay warm) but only forwards signals of
    the candidate whose segment covers the event time. Before the first segment: no signals."""

    def __init__(self, strategy_id: str, segments: Sequence[tuple[int, int, Strategy]]) -> None:
        if not segments:
            raise ValueError("need at least one segment")
        for _, _, s in segments:
            if s.strategy_id != strategy_id:
                raise ValueError("all candidates must share the strategy_id")
        self.strategy_id = strategy_id
        self._segments = sorted(segments, key=lambda x: x[0])
        tfs: dict[str, None] = {}
        for _, _, s in self._segments:
            tfs.update(dict.fromkeys(getattr(s, "required_timeframes", ())))
        self.required_timeframes: tuple[str, ...] = tuple(tfs)

    def _active(self, t_ns: int) -> Strategy | None:
        for start, end, s in self._segments:
            if start <= t_ns < end:
                return s
        return None

    def warmup(self, bars: Sequence[Bar]) -> None:
        for _, _, s in self._segments:
            s.warmup(bars)

    def on_tick(self, tick: Tick) -> Signal | None:
        active = self._active(tick.ts_ns)
        out = None
        for _, _, s in self._segments:
            sig = s.on_tick(tick)
            if s is active:
                out = sig
        return out

    def on_bar(self, bar: Bar) -> Signal | None:
        active = self._active(bar.open_ts_ns + timeframe_ns(bar.tf))
        out = None
        for _, _, s in self._segments:
            sig = s.on_bar(bar)
            if s is active:
                out = sig
        return out


# ---------------------------------------------------------------------------- jobs


def relaxed_limits(risk: RiskConfig) -> RiskConfig:
    """EDGE MODE (measurement only): kill switches, daily limit and cooldown disabled; every
    other check and the sizing are exactly those of ``risk``."""
    lim = risk.limits.model_copy(
        update={
            "daily_loss_pct": Decimal(1),
            "trailing_dd_kill_pct": Decimal(1),
            "hard_loss_kill_pct": Decimal(1),
            "consecutive_losses": 1_000_000,
        }
    )
    return risk.model_copy(update={"limits": lim})


@dataclass(frozen=True)
class Job:
    tag: str
    source: DataSource
    spec: SymbolSpec
    settings: BacktestSettings
    risk: RiskConfig
    news: NewsCalendar
    strategy_id: str
    params: dict[str, Any] = field(hash=False)
    switching: tuple[tuple[int, int, dict[str, Any]], ...] = field(default=(), hash=False)
    """If set: (start_ns, end_ns, params) segments for a ``SwitchingStrategy``."""
    trade_start_ns: int | None = None
    window: tuple[int, int] | None = None
    """Optional [start_ns, end_ns) slice of the source's ticks."""


def run_job(job: Job) -> BacktestResult:
    ticks = load_ticks(job.source)
    if job.window is not None:
        ticks = ticks.between(*job.window)
    factory = STRATEGIES[job.strategy_id]
    strategy: Strategy
    if job.switching:
        strategy = SwitchingStrategy(
            job.strategy_id,
            [(a, b, factory(p, job.spec.digits)) for a, b, p in job.switching],
        )
    else:
        strategy = factory(job.params, job.spec.digits)
    risk = DefaultRiskEngine(job.risk, job.news, job.spec)
    return run_backtest(
        ticks.iter_ticks(),
        strategy,
        risk,
        job.spec,
        job.settings,
        trade_start_ns=job.trade_start_ns,
    )


class JobPool:
    """One process pool for a whole study. Workers import the code ONCE, at pool start, so a
    study can never mix code versions even if files change mid-run (a second pool started
    later would import the new code while the parent still holds objects of the old one)."""

    def __init__(self, workers: int | None = None) -> None:
        self.workers = workers or max(1, (os.cpu_count() or 2) - 1)
        self._ex = ProcessPoolExecutor(max_workers=self.workers)

    def run(self, jobs: Sequence[Job]) -> list[BacktestResult]:
        """Results in the order of ``jobs``."""
        return list(self._ex.map(run_job, jobs, chunksize=1))

    def close(self) -> None:
        self._ex.shutdown(wait=True, cancel_futures=True)

    def __enter__(self) -> JobPool:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def run_jobs(jobs: Sequence[Job], workers: int | None = None) -> list[BacktestResult]:
    """Run jobs in parallel; results are returned in the order of ``jobs``."""
    n = workers or max(1, (os.cpu_count() or 2) - 1)
    if n == 1 or len(jobs) == 1:
        return [run_job(j) for j in jobs]
    with ProcessPoolExecutor(max_workers=min(n, len(jobs))) as ex:
        return list(ex.map(run_job, jobs, chunksize=1))


# ---------------------------------------------------------------------------- folds


@dataclass(frozen=True)
class Fold:
    index: int
    train_start_ns: int
    train_end_ns: int  # exclusive; == test_start_ns
    test_start_ns: int
    test_end_ns: int  # exclusive


def trading_days(ticks: TickArrays, spec: SymbolSpec) -> list[int]:
    """Trading-day start times (risk-engine definition, on the receive clock) that contain at
    least one tick."""
    recv = ticks.recv_ts_ns
    out: list[int] = []
    i = 0
    while i < len(recv):
        t = int(recv[i])
        out.append(trading_day_start_ns(spec.schedule, t))
        nxt = next_trading_day_start_ns(spec.schedule, t)
        i = int(np.searchsorted(recv, nxt, "left"))
    return out


OPEN_END_NS = 2**62
"""Exclusive end of the last fold's test window when no later trading day exists."""


def make_folds(days: Sequence[int], train_days: int, test_days: int) -> list[Fold]:
    if train_days <= 0 or test_days <= 0:
        raise ValueError("train_days and test_days must be positive")
    folds = []
    k = 0
    while k * test_days + train_days + test_days <= len(days):
        a = k * test_days
        tr0, te0 = days[a], days[a + train_days]
        end_idx = a + train_days + test_days
        te1 = days[end_idx] if end_idx < len(days) else OPEN_END_NS
        folds.append(Fold(k, tr0, te0, te0, te1))
        k += 1
    return folds


def window_score(res: BacktestResult, start_ns: int, end_ns: int, min_trades: int) -> float | None:
    """After-cost gate-basis Sharpe of trades closed in [start, end); None if too few."""
    trades = [t for t in res.trades if start_ns <= t.trade.closed_ts_ns < end_ns]
    if len(trades) < min_trades:
        return None
    return gate_sharpe(gate_returns(trades))


def select(
    grid_results: Sequence[BacktestResult], fold: Fold, min_trades: int
) -> tuple[int, float | None]:
    """Index of the best parameter set on the fold's TRAIN window (ties: lowest index)."""
    best_i, best = 0, None
    for i, res in enumerate(grid_results):
        s = window_score(res, fold.train_start_ns, fold.train_end_ns, min_trades)
        if s is not None and (best is None or s > best):
            best_i, best = i, s
    return best_i, best
