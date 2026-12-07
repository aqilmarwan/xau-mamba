"""Constant-size edge measurement (owner: quant-research).

    uv run python research/edge_check.py --study-dir research/runs/wf-momentum_v1-<fp>

Why: in the T2.6 study's edge mode the account starts at USD 125 with full-margin sizing.
After costs the equity collapses (drawdown near 100%) and the strategy stops trading for lack of
margin. That TRUNCATES the after-cost trade sample, and it confounds comparisons between cost
variants (a variant that survives longer trades more).

Fix for measurement: start at USD 1,000,000 with kills off. Full-margin sizing then always hits
``max_lots``, so every trade has the same size, the whole period is traded, and the
per-notional gate Sharpe (A17) measures the signal under costs without any sizing or
survival effect. All other checks, filters, costs and fill rules are unchanged. This is a
MEASUREMENT device only; ruin at USD 125 comes from the sizing study / Monte Carlo.
SYNTHETIC data.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from walkforward_study import datasets, summarize

from backtest.metrics import gate_replay
from backtest.output import to_jsonable
from backtest.records import BacktestResult
from backtest.settings import BacktestSettings
from backtest.walkforward import Job, JobPool, load_ticks, relaxed_limits
from engine.config import GateConfig, load_config

BIG = Decimal(1_000_000)


def main() -> None:
    ap = argparse.ArgumentParser(description="constant-size edge measurement (SYNTHETIC)")
    ap.add_argument("--study-dir", type=Path, required=True)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--days", type=int, default=56)
    ap.add_argument("--rate-scale", type=float, default=0.5)
    ap.add_argument("--commission", type=Decimal, default=Decimal("3.5"))
    ap.add_argument("--leverage", type=int, default=500)
    args = ap.parse_args()
    t0 = time.time()

    study = json.loads((args.study_dir / "study.json").read_text())
    oos_meta = json.loads(
        (args.study_dir.parent / f"{args.study_dir.name}-oos_edge" / "meta.json").read_text()
    )
    segments = tuple((int(a), int(b), dict(p)) for a, b, p in oos_meta["segments"])
    oos_start = int(oos_meta["data"]["trade_start_ns"])
    cfg = load_config()
    spec, regime_src, null_src = datasets(
        args.days, args.rate_scale, args.commission, args.leverage
    )
    fp = load_ticks(regime_src).fingerprint()
    if not args.study_dir.name.endswith(fp[:10]):
        raise SystemExit(f"dataset fingerprint {fp[:10]} does not match {args.study_dir.name}")
    base = study["base_params"]
    st = BacktestSettings.from_config(
        cfg.engine.backtest, initial_capital=BIG, timeframes=tuple(cfg.engine.timeframes)
    )
    free = replace(st, frictionless=True, latency_ms=0)
    risk = relaxed_limits(cfg.risk)

    def spread_risk(ms: str) -> Any:
        return risk.model_copy(
            update={"filters": risk.filters.model_copy(update={"max_spread": Decimal(ms)})}
        )

    def job(tag: str, **kw: Any) -> Job:
        return Job(
            tag=tag,
            source=kw.get("source", regime_src),
            spec=spec,
            settings=kw.get("settings", st),
            risk=kw.get("risk", risk),
            news=cfg.news,
            strategy_id="momentum_v1",
            params=kw.get("params", base),
            switching=kw.get("switching", ()),
            trade_start_ns=kw.get("trade_start_ns"),
        )

    cases: list[tuple[str, Job]] = [
        ("baseline params, after costs", job("base")),
        ("baseline params, FRICTIONLESS", job("base_free", settings=free)),
        (
            "stitched OOS, after costs",
            job("oos", params={}, switching=segments, trade_start_ns=oos_start),
        ),
        (
            "stitched OOS, FRICTIONLESS",
            job("oos_free", params={}, switching=segments, trade_start_ns=oos_start, settings=free),
        ),
        ("baseline, max_spread 0.20", job("ms20", risk=spread_risk("0.20"))),
        ("baseline, max_spread 0.30", job("ms30", risk=spread_risk("0.30"))),
        ("baseline, max_spread 0.40", job("ms40", risk=spread_risk("0.40"))),
        ("NULL baseline, after costs", job("null", source=null_src)),
        ("NULL baseline, FRICTIONLESS", job("null_free", source=null_src, settings=free)),
    ]
    print(f"{len(cases)} jobs ...", flush=True)
    with JobPool(args.workers) as pool:
        results = pool.run([j for _, j in cases])

    gate = cfg.risk.gate

    def gate_rows(res: BacktestResult) -> list[dict[str, Any]]:
        rows = []
        for th in ("0.0", "0.10", "0.15", "0.20", "0.25", "0.30"):
            for mt in (30, 50):
                g = gate_replay(
                    res.trades,
                    GateConfig(
                        sharpe_threshold=Decimal(th),
                        min_trades=mt,
                        window_trades=gate.window_trades,
                        shadow_when_disabled=True,
                    ),
                )
                rows.append(
                    {
                        "threshold": float(th),
                        "min_trades": mt,
                        "fraction_open": g["fraction_of_trades_gate_open"],
                        "net_pnl_usd_open_at_constant_size": g["net_pnl_usd_of_gate_open_trades"],
                    }
                )
        return rows

    out: dict[str, Any] = {
        "DATA_SOURCE": "SYNTHETIC; constant size (USD 1M start -> max_lots), kills off",
        "study": args.study_dir.name,
        "cases": [
            {"case": label, **summarize(r, gate)}
            for (label, _), r in zip(cases, results, strict=True)
        ],
        "gate_evidence_stitched_oos": gate_rows(results[2]),
        "gate_evidence_null": gate_rows(results[7]),
        "runtime_s": round(time.time() - t0),
    }
    path = args.study_dir / "edge_check.json"
    path.write_text(json.dumps(to_jsonable(out), indent=2) + "\n")
    print(path)
    for c in out["cases"]:
        print(
            f"{c['case']:<34} n={c['n_trades']:>5} sharpe_gate={c['sharpe_per_trade_gate']} "
            f"win={c['win_rate']} costs%={c['costs_pct_of_pre_cost_pnl']}"
        )
    print(f"total {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
