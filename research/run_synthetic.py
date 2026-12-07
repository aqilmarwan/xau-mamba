"""Backtest on SYNTHETIC ticks, written to research/runs/<run_id>/ (owner: quant-research).

    uv run python research/run_synthetic.py --days 5 --seed 1 --commission 3.5

SYNTHETIC DATA and a TOY STRATEGY, with the real risk engine. The output exercises the
pipeline (and gives the dashboard real files to read); it says NOTHING about whether any
strategy makes money.
``meta.json`` records ``data_source: synthetic``.
"""

from __future__ import annotations

import argparse
import json
from collections import deque
from decimal import Decimal

from backtest.engine import run_backtest
from backtest.metrics import compute_metrics
from backtest.montecarlo import KillThresholds, day_blocks, run_monte_carlo
from backtest.output import DataSourceKind, write_run
from backtest.settings import BacktestSettings
from backtest.synthetic import SyntheticConfig, daily_break_schedule, generate_ticks
from engine.config import REPO_ROOT, load_config
from engine.contracts import Bar, LeverageTier, OrderType, Side, Signal, SymbolSpec
from engine.risk import DefaultRiskEngine
from engine.strategies.base import BaseStrategy, build_signal

NS = 1_000_000_000
MONDAY_2026_01_05 = 1_767_571_200 * NS


def synthetic_spec(commission_per_lot_side: Decimal, leverage: int) -> SymbolSpec:
    """SYNTHETIC spec. Not the broker's XAUUSD spec (which is read at runtime)."""
    return SymbolSpec(
        symbol_id=0,
        name="SYNTH-XAU",
        digits=2,
        pip_position=1,
        contract_size=Decimal(100),
        min_lots=Decimal("0.01"),
        step_lots=Decimal("0.01"),
        max_lots=Decimal(50),
        commission_per_lot_side=commission_per_lot_side,
        leverage_tiers=[LeverageTier(notional_upto=Decimal(10**9), leverage=leverage)],
        schedule=list(daily_break_schedule(21 * 3600, 3600)),
    )


class ToyBreakout(BaseStrategy):
    """Research-only TOY (not a candidate): 1m close breaks the last 20 closes -> LIMIT entry
    0.30 inside the close, SL 3.00, TP 4.00, TTL 60 s."""

    def __init__(self, lookback: int = 20) -> None:
        super().__init__("toy_breakout")
        self.closes: deque[Decimal] = deque(maxlen=lookback)

    def _on_closed_bar(self, bar: Bar) -> Signal | None:
        if bar.tf != "1m":
            return None
        sig = None
        if len(self.closes) == self.closes.maxlen:
            side = Side.BUY if bar.c > max(self.closes) else None
            side = Side.SELL if bar.c < min(self.closes) else side
            if side is not None:
                sig = build_signal(
                    strategy_id=self.strategy_id,
                    ts_ns=bar.open_ts_ns,
                    side=side,
                    order_type=OrderType.LIMIT,
                    reference_price=bar.c - side.sign * Decimal("0.30"),
                    sl_distance=Decimal(3),
                    tp_distance=Decimal(4),
                    digits=2,
                    ttl_ms=60_000,
                    confidence=0.5,
                    reason="toy 1m breakout",
                )
        self.closes.append(bar.c)
        return sig


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--capital", type=Decimal, default=Decimal(125))
    ap.add_argument("--commission", type=Decimal, required=True, help="USD/lot/side (explicit)")
    ap.add_argument("--leverage", type=int, default=500, help="synthetic leverage")
    ap.add_argument("--mc-paths", type=int, default=5000)
    ap.add_argument("--mc-days", type=int, default=250)
    args = ap.parse_args()

    cfg = load_config()
    spec = synthetic_spec(args.commission, args.leverage)
    ticks = generate_ticks(
        SyntheticConfig(
            start_ns=MONDAY_2026_01_05,
            days=args.days,
            seed=args.seed,
            schedule=tuple(spec.schedule),
            news_ns=(MONDAY_2026_01_05 + (2 * 86_400 + 13 * 3600 + 1800) * NS,),
        )
    )
    settings = BacktestSettings.from_config(
        cfg.engine.backtest,
        initial_capital=args.capital,
        timeframes=tuple(cfg.engine.timeframes),
        seed=args.seed,
    )
    risk = DefaultRiskEngine(cfg.risk, cfg.news, spec)
    res = run_backtest(ticks.iter_ticks(), ToyBreakout(), risk, spec, settings)
    metrics = compute_metrics(res, cfg.risk.gate)
    blocks = day_blocks(res)
    mc = (
        run_monte_carlo(
            blocks,
            float(args.capital),
            KillThresholds.from_risk(cfg.risk),
            n_paths=args.mc_paths,
            horizon_days=args.mc_days,
            seed=args.seed,
        )
        if blocks
        else None
    )
    out = write_run(
        res,
        metrics,
        settings=settings,
        spec=spec,
        data_fingerprint=ticks.fingerprint(),
        runs_dir=REPO_ROOT / cfg.engine.storage.runs_dir,
        monte_carlo=mc,
        data_source_kind=DataSourceKind.SYNTHETIC,
        extra_meta={
            "data_source": "synthetic",
            "risk_engine": "engine.risk.DefaultRiskEngine",
            "warning": "SYNTHETIC data + TOY strategy: pipeline check only, not evidence",
        },
    )
    print(out)
    print(json.dumps(metrics["after_costs"], indent=2))


if __name__ == "__main__":
    main()
