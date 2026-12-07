"""Sizing sensitivity: P(kill) and time-to-kill vs position sizing (owner: quant-research).

    uv run python research/sizing_study.py --study-dir research/runs/wf-momentum_v1-<fp>

EVIDENCE FOR A HUMAN RISK DECISION, NOT A CHANGE: ``config/risk.yaml`` is never modified. Each
configuration is an in-memory copy of the locked ``RiskConfig`` with only ``sizing`` replaced.
All data is SYNTHETIC (the T2.6 study's datasets); results are after costs.

For each sizing configuration:
- **edge**: the T2.6 stitched out-of-sample strategy (the same per-fold parameters) in edge mode,
  i.e. with kills off, giving the per-trade equity returns that sizing produces; then a Monte
  Carlo (day-block bootstrap, real kill thresholds) for P(kill) and the median time to kill.
- **as-live**: the same strategy with the locked limits from USD 125: a single real path.
- **null**: baseline params on the zero-drift dataset (no edge by construction), edge mode +
  Monte Carlo: how fast each sizing dies when there is nothing to find.

Untradeable floor per configuration: the equity below which even 0.01 lot fails sizing. It is
the max of the margin floor (full margin: margin per min lot / (margin_usage x first tranche))
and the loss-at-SL floor (median min-lot loss at SL / allowed risk fraction).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from walkforward_study import datasets, summarize

from backtest.montecarlo import KillThresholds, day_blocks, run_monte_carlo
from backtest.output import to_jsonable
from backtest.records import BacktestResult
from backtest.settings import BacktestSettings
from backtest.walkforward import Job, JobPool, load_ticks, relaxed_limits
from engine.config import RiskConfig, SizingMode, load_config

NS = 1_000_000_000

CONFIGS: list[tuple[str, dict[str, Any]]] = (
    [
        (
            f"full_margin u={u} tranches={t}",
            {
                "mode": SizingMode.FULL_MARGIN_COMPOUND,
                "margin_usage": Decimal(u),
                "tranches": [Decimal(x) for x in t],
            },
        )
        for u in ("0.90", "0.50", "0.25")
        for t in (("0.60", "0.25", "0.15"), ("1.0",))
    ]
    + [
        (
            f"fixed_fractional risk={r}",
            {"mode": SizingMode.FIXED_FRACTIONAL, "risk_per_trade_pct": Decimal(r)},
        )
        for r in ("0.005", "0.01", "0.02")
    ]
    + [
        # EXTRA (not in the request): the per-trade loss cap is what binds at USD 125 (risk
        # findings §3.1), so show it directly.
        (f"EXTRA full_margin u=0.90 max_loss_per_trade={m}", {"max_loss_per_trade_pct": Decimal(m)})
        for m in ("0.10", "0.05")
    ]
)


def with_sizing(risk: RiskConfig, upd: dict[str, Any]) -> RiskConfig:
    upd = dict(upd)
    if "max_loss_per_trade_pct" in upd:
        pt = risk.per_trade.model_copy(
            update={"max_loss_per_trade_pct": upd.pop("max_loss_per_trade_pct")}
        )
        type(risk.per_trade).model_validate(pt.model_dump())
        risk = risk.model_copy(update={"per_trade": pt})
    ff = risk.sizing.fixed_fractional
    if "risk_per_trade_pct" in upd:
        ff = ff.model_copy(update={"risk_per_trade_pct": upd.pop("risk_per_trade_pct")})
    sizing = risk.sizing.model_copy(update={**upd, "fixed_fractional": ff})
    type(risk.sizing).model_validate(sizing.model_dump())  # same validation as risk.yaml
    return risk.model_copy(update={"sizing": sizing})


def floor_usd(
    res: BacktestResult, risk: RiskConfig, margin_per_min_lot: float, min_lots: Decimal
) -> float | None:
    losses = [
        float(t.initial_risk / t.trade.lots * min_lots) for t in res.trades if t.trade.lots > 0
    ]
    if not losses:
        return None
    mll = median(losses)
    s = risk.sizing
    floors = [mll / float(risk.per_trade.max_loss_per_trade_pct)]
    if s.mode is SizingMode.FULL_MARGIN_COMPOUND:
        floors.append(margin_per_min_lot / float(s.margin_usage * s.tranches[0]))
    else:
        floors.append(mll / float(s.fixed_fractional.risk_per_trade_pct))
    return max(floors)


def days_to(res: BacktestResult, ts: int | None) -> int | None:
    if ts is None:
        return None
    return sum(1 for d in res.days if d.trading and d.day_ns <= ts)


def main() -> None:
    ap = argparse.ArgumentParser(description="sizing sensitivity (SYNTHETIC, after costs)")
    ap.add_argument("--study-dir", type=Path, required=True)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--mc-paths", type=int, default=10_000)
    ap.add_argument("--mc-days", type=int, default=250)
    ap.add_argument("--days", type=int, default=56, help="must match the study")
    ap.add_argument("--rate-scale", type=float, default=0.5, help="must match the study")
    ap.add_argument("--commission", type=Decimal, default=Decimal("3.5"))
    ap.add_argument("--leverage", type=int, default=500)
    args = ap.parse_args()
    t0 = time.time()

    study = json.loads((args.study_dir / "study.json").read_text())
    oos_meta = json.loads(
        (args.study_dir.parent / f"{args.study_dir.name}-oos_edge" / "meta.json").read_text()
    )
    segments = tuple((int(a), int(b), dict(p)) for a, b, p in oos_meta["segments"])
    oos_start = oos_meta["data"]["trade_start_ns"]
    a = study.get("args", {})
    days = int(a.get("days", args.days))
    rate = float(a.get("rate_scale", args.rate_scale))
    comm = Decimal(str(a.get("commission", args.commission)))
    lev = int(a.get("leverage", args.leverage))
    cfg = load_config()
    spec, regime_src, null_src = datasets(days, rate, comm, lev)
    fp = load_ticks(regime_src).fingerprint()
    if not args.study_dir.name.endswith(fp[:10]):
        raise SystemExit(f"dataset fingerprint {fp[:10]} does not match {args.study_dir.name}")
    settings = BacktestSettings.from_config(
        cfg.engine.backtest, initial_capital=Decimal(125), timeframes=tuple(cfg.engine.timeframes)
    )
    base = study["base_params"]

    def job(tag: str, risk: RiskConfig, **kw: Any) -> Job:
        return Job(
            tag=tag,
            source=kw.get("source", regime_src),
            spec=spec,
            settings=settings,
            risk=risk,
            news=cfg.news,
            strategy_id="momentum_v1",
            params=kw.get("params", {}),
            switching=kw.get("switching", ()),
            trade_start_ns=kw.get("trade_start_ns"),
        )

    jobs: list[Job] = []
    for label, upd in CONFIGS:
        live = with_sizing(cfg.risk, upd)
        edge = relaxed_limits(live)
        jobs += [
            job(f"edge:{label}", edge, switching=segments, trade_start_ns=oos_start),
            job(f"live:{label}", live, switching=segments, trade_start_ns=oos_start),
            job(f"null:{label}", edge, source=null_src, params=base),
        ]
    print(f"{len(jobs)} jobs ...", flush=True)
    with JobPool(args.workers) as pool:
        results = pool.run(jobs)

    thr = KillThresholds.from_risk(cfg.risk)
    mpl = (
        float(spec.min_lots * spec.contract_size * Decimal(2000)) / spec.leverage_tiers[0].leverage
    )
    rows = []
    for i, (label, upd) in enumerate(CONFIGS):
        edge_r, live_r, null_r = results[3 * i : 3 * i + 3]
        risk = with_sizing(cfg.risk, upd)
        row: dict[str, Any] = {"sizing": label}
        for name, r in (("regime_oos", edge_r), ("null", null_r)):
            fl = floor_usd(r, risk, mpl, spec.min_lots)
            blocks = day_blocks(r)
            mc = (
                run_monte_carlo(
                    blocks,
                    125.0,
                    thr,
                    n_paths=args.mc_paths,
                    horizon_days=args.mc_days,
                    seed=7,
                    min_equity=fl,
                )
                if blocks and any(blocks)
                else None
            )
            c = mc["combined"] if mc else {}
            row[name] = {
                "edge_mode": summarize(r, cfg.risk.gate),
                "untradeable_floor_usd": fl,
                "mc_p_kill_any": c.get("p_kill_any"),
                "mc_p_trailing": c.get("p_trailing_dd_kill"),
                "mc_p_untradeable": c.get("p_untradeable"),
                "mc_p_daily_limit_any": c.get("p_daily_limit_any"),
                "mc_median_days_to_kill": c.get("median_days_to_ruin"),
                "mc_median_days_to_kill_given_kill": c.get("median_days_to_ruin_given_ruin"),
                "mc_terminal_equity_pct_p50": (c.get("terminal_equity_pct_of_start") or {}).get(
                    "p50"
                ),
                "mc_p_terminal_below_start": c.get("p_terminal_below_start"),
            }
        row["as_live_from_125"] = {
            **summarize(live_r, cfg.risk.gate),
            "kill_trading_day": days_to(live_r, live_r.kill_ts_ns),
            "final_equity_usd": str(live_r.final_equity),
        }
        rows.append(row)

    out = {
        "DATA_SOURCE": "SYNTHETIC ONLY; after costs; risk.yaml untouched (in-memory copies)",
        "study": args.study_dir.name,
        "mc": {"paths": args.mc_paths, "horizon_trading_days": args.mc_days, "start_usd": 125},
        "rows": rows,
        "runtime_s": round(time.time() - t0),
    }
    path = args.study_dir / "sizing_study.json"
    path.write_text(json.dumps(to_jsonable(out), indent=2) + "\n")
    print(path)
    for r in rows:
        g, n, lv = r["regime_oos"], r["null"], r["as_live_from_125"]
        print(
            f"{r['sizing']:<48} trades {g['edge_mode']['n_trades']:>4} "
            f"P(kill) {g['mc_p_kill_any']} med {g['mc_median_days_to_kill']} "
            f"/ null {n['mc_p_kill_any']} med {n['mc_median_days_to_kill']} "
            f"| live killed={lv['killed']} day={lv['kill_trading_day']} "
            f"n={lv['n_trades']} eq={lv['final_equity_usd']}"
        )
    print(f"total {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
