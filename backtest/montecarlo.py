"""Monte Carlo risk of ruin under full-margin compounding (owner: quant-research).

Input: the backtest's after-cost per-trade returns ``r = pnl_net / equity_at_entry`` and
intratrade adverse excursions ``m = mae / equity_at_entry`` (both <= 0 for m), grouped by trading
day. Because returns are fractions of equity, replaying them multiplicatively reproduces
full-margin compounding: ``E <- E·(1 + r)``.

Bootstrap modes:
- ``day_block`` (default): resample whole trading days with replacement. This keeps the
  number of trades per day and any within-day clustering.
- ``trade_iid``: resample each day's trade count from the empirical days, then draw the trades
  independently from the pooled sample. This gives more variety but breaks clustering.

Barrier model, applied per trade, with E the equity before the trade:
- ``trough = min(E·(1+m), E·(1+r))`` is the worst equity during the trade.
- Kill levels: hard ``start·(1-hard)``, trailing ``peak·(1-trailing)``; the daily level is
  ``day_start·(1-daily)``.
- Whichever level the trough reaches first (the highest one crossed) binds. A kill ends the
  path with equity at the level; the daily limit closes at its level and stops the day.
- Optional ``min_equity``: below it, even the minimum lot fails sizing, so the account can no
  longer trade (reported separately as "untradeable").

Limitations (stated in the output):
- ``peak`` is the closed-trade peak; live uses the mark-to-market peak, which is higher, so the
  real trailing kill fires a little earlier than modelled here.
- Overlapping positions are treated as sequential trades.
- Lot rounding at small equity is ignored except through ``min_equity``.
- The cooldown after consecutive losses is not modelled; it only delays trades.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import numpy as np
import numpy.typing as npt

from backtest.records import BacktestResult
from engine.config import RiskConfig

F64 = npt.NDArray[np.float64]


class BootstrapMode(StrEnum):
    DAY_BLOCK = "day_block"
    TRADE_IID = "trade_iid"


@dataclass(frozen=True, slots=True)
class KillThresholds:
    hard_loss_pct: float | None  # fraction of start capital, e.g. 0.50
    trailing_dd_pct: float | None  # fraction of peak equity, e.g. 0.40
    daily_loss_pct: float | None  # fraction of day-start equity, e.g. 0.25

    @classmethod
    def from_risk(cls, risk: RiskConfig) -> KillThresholds:
        lim = risk.limits
        return cls(
            float(lim.hard_loss_kill_pct),
            float(lim.trailing_dd_kill_pct),
            float(lim.daily_loss_pct),
        )


DayBlocks = list[list[tuple[float, float]]]


def day_blocks(res: BacktestResult) -> DayBlocks:
    """Per trading day (including days without trades): (return, mae_return) per closed trade."""
    days = [d for d in res.days if d.trading]
    if not days:
        return []
    starts = [d.day_ns for d in days]
    blocks: DayBlocks = [[] for _ in days]
    for t in res.trades:
        ts = t.trade.closed_ts_ns
        i = int(np.searchsorted(np.asarray(starts, dtype=np.int64), ts, "right")) - 1
        if 0 <= i < len(blocks):
            blocks[i].append((float(t.ret_net), float(t.mae_ret)))
    return blocks


class _Sampler:
    """Draws one bootstrapped day for every path at a time (bounded memory). Two samplers
    built with the same arguments produce identical draws."""

    def __init__(
        self, blocks: DayBlocks, n_paths: int, horizon_days: int, mode: BootstrapMode, seed: int
    ) -> None:
        D = len(blocks)
        self.lens = np.array([len(b) for b in blocks], dtype=np.int64)
        self.K = max(int(self.lens.max()), 1)
        self.R = np.full((D, self.K), np.nan)
        self.M = np.full((D, self.K), np.nan)
        for i, b in enumerate(blocks):
            for j, (r, m) in enumerate(b):
                self.R[i, j] = r
                self.M[i, j] = m
        self.pool_r = np.array([r for b in blocks for r, _ in b])
        self.pool_m = np.array([m for b in blocks for _, m in b])
        self.mode = mode
        self.P = n_paths
        self.H = horizon_days
        self.rng = np.random.default_rng(seed)
        self.idx = self.rng.integers(0, D, size=(n_paths, horizon_days))

    def day(self, d: int) -> tuple[F64, F64]:
        rows = self.idx[:, d]
        if self.mode is BootstrapMode.DAY_BLOCK or len(self.pool_r) == 0:
            return self.R[rows], self.M[rows]
        pick = self.rng.integers(0, len(self.pool_r), size=(self.P, self.K))
        mask = np.arange(self.K)[None, :] < self.lens[rows][:, None]
        return (
            np.where(mask, self.pool_r[pick], np.nan),
            np.where(mask, self.pool_m[pick], np.nan),
        )


def _simulate(
    sampler: _Sampler,
    start: float,
    th: KillThresholds,
    min_equity: float | None,
) -> dict[str, Any]:
    """Run every path through the barrier model. Returns per-path outcomes."""
    P, H, K = sampler.P, sampler.H, sampler.K
    E = np.full(P, start)
    peak = E.copy()
    alive = np.ones(P, dtype=np.bool_)
    kind = np.zeros(P, dtype=np.int8)  # 0 none, 1 hard, 2 trailing, 3 untradeable
    ruin_day = np.full(P, -1, dtype=np.int64)
    ruin_trade = np.full(P, -1, dtype=np.int64)
    n_trades = np.zeros(P, dtype=np.int64)
    daily_hits = np.zeros(P, dtype=np.int64)
    min_eq = np.full(P, start)
    l_hard = -np.inf if th.hard_loss_pct is None else start * (1 - th.hard_loss_pct)
    for d in range(H):
        Rd, Md = sampler.day(d)
        day_start = E.copy()
        stopped = np.zeros(P, dtype=np.bool_)
        l_day = (
            np.full(P, -np.inf)
            if th.daily_loss_pct is None
            else day_start * (1 - th.daily_loss_pct)
        )
        for j in range(K):
            r = Rd[:, j]
            act = alive & ~stopped & ~np.isnan(r)
            if not act.any():
                break
            if min_equity is not None:
                broke = act & (min_equity > E)
                if broke.any():
                    kind[broke] = 3
                    ruin_day[broke] = d
                    ruin_trade[broke] = n_trades[broke]
                    alive &= ~broke
                    act &= ~broke
            r0 = np.where(act, r, 0.0)
            m0 = np.where(act, np.nan_to_num(Md[:, j], nan=0.0), 0.0)
            after = E * (1 + r0)
            trough = np.minimum(E * (1 + m0), after)
            l_trail = -np.inf if th.trailing_dd_pct is None else peak * (1 - th.trailing_dd_pct)
            l_kill = np.maximum(l_hard, l_trail)
            hit_kill = act & (trough <= l_kill) & (l_kill >= l_day)
            hit_day = act & ~hit_kill & (trough <= l_day)
            E = np.where(hit_kill, l_kill, np.where(hit_day, l_day, np.where(act, after, E)))
            n_trades += act
            min_eq = np.minimum(min_eq, np.where(act, np.minimum(trough, E), min_eq))
            if hit_kill.any():
                is_hard = np.full(P, l_hard) >= l_trail
                kind[hit_kill] = np.where(is_hard[hit_kill], 1, 2)
                ruin_day[hit_kill] = d
                ruin_trade[hit_kill] = n_trades[hit_kill]
                alive &= ~hit_kill
            stopped |= hit_day
            daily_hits += hit_day
            peak = np.where(alive, np.maximum(peak, E), peak)
    return {
        "E": E,
        "kind": kind,
        "ruin_day": ruin_day,
        "ruin_trade": ruin_trade,
        "n_trades": n_trades,
        "daily_hits": daily_hits,
        "min_eq": min_eq,
    }


def _summary(out: dict[str, Any], start: float, horizon_days: int) -> dict[str, Any]:
    kind = out["kind"]
    P = len(kind)
    ruined = kind > 0
    p_ruin = float(ruined.mean())
    days = out["ruin_day"][ruined] + 1
    trades = out["ruin_trade"][ruined]
    censored = np.where(ruined, out["ruin_day"] + 1, np.iinfo(np.int64).max)
    uncond = float(np.median(censored)) if p_ruin >= 0.5 else None
    E = out["E"]
    pct = [5, 25, 50, 75, 95]
    return {
        "p_kill_any": p_ruin,
        "p_hard_loss_kill": float((kind == 1).mean()),
        "p_trailing_dd_kill": float((kind == 2).mean()),
        "p_untradeable": float((kind == 3).mean()),
        "median_days_to_ruin": uncond,
        "median_days_to_ruin_note": (
            "unconditional median over all paths (non-ruined = never); None if P(ruin) < 50% "
            "within the horizon"
        ),
        "median_days_to_ruin_given_ruin": float(np.median(days)) if days.size else None,
        "median_trades_to_ruin_given_ruin": float(np.median(trades)) if trades.size else None,
        "p_daily_limit_any": float((out["daily_hits"] > 0).mean()),
        "daily_limit_days_per_path_mean": float(out["daily_hits"].mean()),
        "terminal_equity_pct_of_start": {
            f"p{q}": float(np.percentile(E, q) / start * 100) for q in pct
        },
        "p_terminal_below_start": float((start > E).mean()),
        "worst_equity_pct_of_start_median": float(np.median(out["min_eq"]) / start * 100),
        "n_paths": P,
        "horizon_days": horizon_days,
    }


def run_monte_carlo(
    blocks: DayBlocks,
    start_capital: float,
    thresholds: KillThresholds,
    *,
    n_paths: int = 10_000,
    horizon_days: int = 250,
    seed: int = 0,
    mode: BootstrapMode = BootstrapMode.DAY_BLOCK,
    min_equity: float | None = None,
) -> dict[str, Any]:
    """Bootstrap risk of ruin. Returns combined results (all rules active) and each kill
    threshold in isolation (the only active rule, daily limit still on)."""
    if not blocks:
        raise ValueError("no trading days to bootstrap from")
    if n_paths <= 0 or horizon_days <= 0:
        raise ValueError("n_paths and horizon_days must be positive")

    def sampler() -> _Sampler:
        return _Sampler(blocks, n_paths, horizon_days, mode, seed)

    n_trades_src = sum(len(b) for b in blocks)
    result: dict[str, Any] = {
        "inputs": {
            "mode": mode.value,
            "seed": seed,
            "n_paths": n_paths,
            "horizon_days": horizon_days,
            "source_trading_days": len(blocks),
            "source_trades": n_trades_src,
            "start_capital": start_capital,
            "thresholds": {
                "hard_loss_pct": thresholds.hard_loss_pct,
                "trailing_dd_pct": thresholds.trailing_dd_pct,
                "daily_loss_pct": thresholds.daily_loss_pct,
            },
            "min_equity": min_equity,
        },
        "limitations": [
            "trailing peak is closed-trade equity (live uses mark-to-market: fires earlier)",
            "overlapping positions treated as sequential",
            "lot rounding ignored except via min_equity",
            "cooldown after consecutive losses not modelled",
            "the bootstrap cannot produce regimes absent from the source sample",
        ],
    }
    result["combined"] = _summary(
        _simulate(sampler(), start_capital, thresholds, min_equity), start_capital, horizon_days
    )
    if thresholds.hard_loss_pct is not None:
        only_hard = KillThresholds(thresholds.hard_loss_pct, None, thresholds.daily_loss_pct)
        result["hard_loss_only"] = _summary(
            _simulate(sampler(), start_capital, only_hard, min_equity), start_capital, horizon_days
        )
    if thresholds.trailing_dd_pct is not None:
        only_trail = KillThresholds(None, thresholds.trailing_dd_pct, thresholds.daily_loss_pct)
        result["trailing_dd_only"] = _summary(
            _simulate(sampler(), start_capital, only_trail, min_equity), start_capital, horizon_days
        )
    return result
