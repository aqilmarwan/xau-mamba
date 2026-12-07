"""T2.6 walk-forward + sensitivity study for momentum_v1 (owner: quant-research).

    uv run python research/walkforward_study.py [--days 56] [--workers 14]

ALL DATA HERE IS SYNTHETIC (no recorded XAUUSD ticks exist yet). The synthetic generator's trend
regimes are an assumption of mine, not a property of gold. Numbers from this study show how the
pipeline behaves and how big costs are relative to a scalping edge of this kind. They do NOT
show that momentum_v1 makes money on real XAUUSD. A recorded-data mode (ParquetSource plus a
recorded SymbolSpec snapshot) will be added once recorded ticks exist; its OOS run will then
be written with data_source_kind=recorded and become the gate seed (ADR-015).

Output: research/runs/wf-<id>/study.json, plus standard run dirs (CONTRACTS §9) for the
stitched out-of-sample runs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pickle
import subprocess
import sys
import time
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from run_synthetic import MONDAY_2026_01_05, synthetic_spec

from backtest.live_report import resolve_spec
from backtest.metrics import compute_metrics, gate_replay
from backtest.montecarlo import KillThresholds, day_blocks, run_monte_carlo
from backtest.output import DataSourceKind, RunKind, git_sha, to_jsonable, write_run
from backtest.records import BacktestResult
from backtest.settings import BacktestSettings, TpFillRule
from backtest.synthetic import (
    SYNTHETIC_REGIMES,
    Regime,
    SyntheticConfig,
    daily_break_schedule,
)
from backtest.walkforward import (
    DataSource,
    Job,
    JobPool,
    ParquetSource,
    SyntheticSource,
    load_ticks,
    make_folds,
    relaxed_limits,
    select,
    trading_days,
    window_score,
)
from engine.config import REPO_ROOT, GateConfig, load_config
from engine.contracts import SymbolSpec
from engine.strategies.momentum_v1 import MomentumV1Params

NS = 1_000_000_000
DAY_S = 86_400

PROPOSED_DEFAULTS: dict[str, Any] = {
    "signal_tf": "15s",
    "trend_tf": "1m",
    "mom_lookback": 8,
    "vol_lookback": 40,
    "trend_ema": 20,
    "entry_z": 2.0,
    "market_z": 3.5,
    "limit_offset_atr": "0.25",
    "sl_atr": "2.0",
    "tp_atr": "3.0",
    "min_sl_spreads": "6",
    "max_spread_atr": "0.75",
    "ttl_ms": 30000,
    "cooldown_bars": 8,
    "max_gap_s": 120,
}


def code_state() -> dict[str, Any]:
    """git HEAD plus a hash of uncommitted changes under engine/ and backtest/: identifies the
    exact code a study ran on."""
    diff = subprocess.run(
        ["git", "diff", "HEAD", "--", "engine", "backtest"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=False,
    ).stdout
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "--", "engine", "backtest"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    h = hashlib.sha256(diff)
    for f in sorted(untracked):
        h.update(f.encode())
        h.update((REPO_ROOT / f).read_bytes())
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True, text=True, check=False
    ).stdout.strip()
    # Not backtest.output.git_sha(): that is cached per process and could never show a change.
    return {"git_sha": head or "unknown", "uncommitted_sha256": h.hexdigest()}


def summarize(res: BacktestResult, gate: GateConfig) -> dict[str, Any]:
    m = compute_metrics(res, gate)
    a, c, e = m["after_costs"], m["costs"], m["execution"]
    return {
        "n_trades": a["n_trades"],
        "trades_per_day": a.get("trades_per_day"),
        "win_rate": a.get("win_rate"),
        "sharpe_per_trade_gate": a.get("sharpe_per_trade_gate"),
        "sharpe_daily_annualised": a.get("sharpe_daily_annualised"),
        "expectancy_r": a.get("expectancy_r"),
        "net_pnl_usd": a.get("net_pnl_usd"),
        "total_return_pct": a.get("total_return_pct"),
        "max_drawdown_pct": a.get("max_drawdown_pct"),
        "pre_cost_sharpe_per_trade_gate": m["pre_cost"]["sharpe_per_trade_gate"],
        "costs_pct_of_pre_cost_pnl": c["costs_pct_of_pre_cost_pnl"],
        "avg_cost_per_trade_usd": c["avg_cost_per_trade_usd"],
        "fill_rate": e["fill_rate"],
        "fill_rate_by_type": {k: v["fill_rate"] for k, v in e["by_type"].items()},
        "avg_hold_s": a.get("avg_hold_s"),
        "killed": m["risk"]["killed"],
        "kill_reason": m["risk"]["kill_reason"],
    }


def regimes(rate_scale: float, drift: bool) -> tuple[Regime, ...]:
    return tuple(
        Regime(
            r.name,
            r.drift_per_s if drift else 0.0,
            r.vol_per_sqrt_s,
            r.tick_rate_hz * rate_scale,
            r.spread_mult,
        )
        for r in SYNTHETIC_REGIMES
    )


def weekly_news(start_ns: int, days: int) -> tuple[int, ...]:
    """SYNTHETIC news times: every Wednesday and Friday 13:30 UTC (CPI/NFP-like slots)."""
    out = []
    for d in range(days):
        t = start_ns // NS + d * DAY_S
        weekday = (t // DAY_S + 3) % 7  # 0 = Monday (1970-01-01 was a Thursday)
        if weekday in (2, 4):
            out.append((t + 13 * 3600 + 1800) * NS)
    return tuple(out)


def datasets(
    days: int,
    rate_scale: float,
    commission: Decimal,
    leverage: int,
    *,
    spec: SymbolSpec | None = None,
) -> tuple[SymbolSpec, SyntheticSource, SyntheticSource]:
    """The study's SYNTHETIC spec and datasets (shared with sizing_study / edge_check). With
    ``spec`` (recorded mode) the synthetic markets use its digits and schedule."""
    spec = spec or synthetic_spec(commission, leverage)
    schedule = tuple(spec.schedule) or daily_break_schedule(21 * 3600, 3600)
    news = weekly_news(MONDAY_2026_01_05, days)
    common: dict[str, Any] = {
        "start_ns": MONDAY_2026_01_05,
        "days": days,
        "schedule": schedule,
        "digits": spec.digits,
    }
    regime_src = SyntheticSource(
        SyntheticConfig(seed=11, regimes=regimes(rate_scale, True), news_ns=news, **common),
        label="SYNTHETIC regime-switching (with trend drift)",
    )
    null_src = SyntheticSource(
        SyntheticConfig(seed=12, regimes=regimes(rate_scale, False), news_ns=news, **common),
        label="SYNTHETIC null (zero drift: no edge exists by construction)",
    )
    return spec, regime_src, null_src


def add_data_args(ap: argparse.ArgumentParser) -> None:
    """Data-source flags shared by walkforward_study, sizing_study and edge_check."""
    ap.add_argument("--days", type=int, default=56, help="calendar days of synthetic data")
    ap.add_argument("--rate-scale", type=float, default=0.5, help="synthetic tick-rate scale")
    ap.add_argument("--commission", type=Decimal, default=Decimal("3.5"), help="SYNTHETIC only")
    ap.add_argument("--leverage", type=int, default=500, help="SYNTHETIC spec only")
    ap.add_argument(
        "--recorded-ticks", type=Path, default=None, help="RECORDED mode: ticks dir (CONTRACTS §8)"
    )
    ap.add_argument("--symbol", default="XAUUSD")
    ap.add_argument(
        "--spec", type=Path, default=None, help="RECORDED mode: SymbolSpec JSON (default: archive)"
    )
    ap.add_argument("--date-from", type=date.fromisoformat, default=None)
    ap.add_argument("--date-to", type=date.fromisoformat, default=None, help="inclusive")
    ap.add_argument("--capital", type=Decimal, default=Decimal(125), help="BRIEF §2: USD 125")


def datasets_from_args(
    args: argparse.Namespace,
) -> tuple[SymbolSpec, DataSource, SyntheticSource, DataSourceKind]:
    """(spec, main dataset, synthetic null control, data-source kind)."""
    if args.recorded_ticks is None:
        spec, regime, null = datasets(args.days, args.rate_scale, args.commission, args.leverage)
        return spec, regime, null, DataSourceKind.SYNTHETIC
    if args.spec is None and args.date_from is None:
        raise SystemExit("--recorded-ticks needs --spec or --date-from (spec archive lookup)")
    day_ns = 86_400 * 10**9
    start_ns = (
        int(datetime(*args.date_from.timetuple()[:3], tzinfo=UTC).timestamp()) * 10**9
        if args.date_from
        else 0
    )
    end_ns = (
        int(datetime(*args.date_to.timetuple()[:3], tzinfo=UTC).timestamp()) * 10**9 + day_ns
        if args.date_to
        else 2**62
    )
    # Same rule and warning as the weekly report (tested in tests/unit/backtest): the spec in
    # force at the start of the range, warn if it changed inside the range; --spec overrides.
    resolved, spec_note = resolve_spec(
        args.spec, args.recorded_ticks, args.symbol, start_ns, end_ns
    )
    if resolved is None:
        raise SystemExit(spec_note)
    spec = resolved
    if "WARNING" in spec_note:
        print(spec_note, file=sys.stderr, flush=True)
    src = ParquetSource(
        root=str(args.recorded_ticks.resolve()),
        symbol=args.symbol,
        digits=spec.digits,
        start=args.date_from,
        end=args.date_to,
        label=(
            f"RECORDED {args.symbol} {args.date_from or 'start'}..{args.date_to or 'end'} "
            f"({spec_note})"
        ),
    )
    _, _, null = datasets(args.days, args.rate_scale, args.commission, args.leverage, spec=spec)
    return spec, src, null, DataSourceKind.RECORDED


def main() -> None:
    ap = argparse.ArgumentParser(description="momentum_v1 walk-forward study")
    add_data_args(ap)
    ap.add_argument("--train-days", type=int, default=10)
    ap.add_argument("--test-days", type=int, default=5)
    ap.add_argument("--min-select-trades", type=int, default=30)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--mc-paths", type=int, default=10_000)
    ap.add_argument(
        "--runs-dir", type=Path, default=None, help="output root (default: storage.runs_dir)"
    )
    ap.add_argument("--mc-days", type=int, default=250)
    ap.add_argument(
        "--resume",
        action="store_true",
        help="reuse the batch-1 checkpoint if the code is unchanged",
    )
    args = ap.parse_args()
    t_start = time.time()
    code_at_start = code_state()

    cfg = load_config()
    cfg_params = cfg.engine.strategies["momentum_v1"].params
    base = dict(cfg_params) if cfg_params else dict(PROPOSED_DEFAULTS)
    base_source = "config/default.yaml" if cfg_params else "PROPOSED_DEFAULTS (config empty)"
    MomentumV1Params.model_validate(base)

    spec, regime_src, null_src, source_kind = datasets_from_args(args)

    settings = BacktestSettings.from_config(
        cfg.engine.backtest,
        initial_capital=args.capital,
        timeframes=tuple(cfg.engine.timeframes),
    )
    friction_free = replace(settings, frictionless=True, latency_ms=0)
    risk_live = cfg.risk
    risk_edge = relaxed_limits(cfg.risk)
    gate = cfg.risk.gate

    def job(tag: str, params: dict[str, Any], **kw: Any) -> Job:
        return Job(
            tag=tag,
            source=kw.get("source", regime_src),
            spec=kw.get("spec", spec),
            settings=kw.get("settings", settings),
            risk=kw.get("risk", risk_edge),
            news=cfg.news,
            strategy_id="momentum_v1",
            params=params,
            switching=kw.get("switching", ()),
            trade_start_ns=kw.get("trade_start_ns"),
        )

    # ------------------------------------------------------------------ batch 1
    grid: list[dict[str, Any]] = []
    for mom in (4, 8):
        for ez in (1.5, 2.0, 2.5):
            for sl in ("1.5", "2.0", "3.0"):
                for rr in (Decimal("1.0"), Decimal("1.5")):
                    tp = str(Decimal(sl) * rr)
                    grid.append(
                        {**base, "mom_lookback": mom, "entry_z": ez, "sl_atr": sl, "tp_atr": tp}
                    )
    grid_jobs = [job(f"grid{i}", p) for i, p in enumerate(grid)]

    oat: list[tuple[str, dict[str, Any]]] = []
    for key, values in {
        "entry_z": (1.5, 2.5),
        "market_z": (2.5, 99.0),
        "sl_atr": ("1.5", "3.0"),
        "tp_atr": ("2.0", "4.5"),
        "mom_lookback": (4, 16),
        "vol_lookback": (20, 80),
        "trend_ema": (10, 40),
        "limit_offset_atr": ("0", "0.5"),
        "min_sl_spreads": ("3", "10"),
        "max_spread_atr": ("0.5", "1.5"),
        "ttl_ms": (10000, 60000),
        "cooldown_bars": (4, 16),
    }.items():
        for v in values:
            oat.append((f"{key}={v}", {**base, key: v}))
    oat_jobs = [job(f"oat:{label}", p) for label, p in oat]

    cost_cases: list[tuple[str, Job]] = [
        ("baseline (after costs)", job("cost:baseline", base)),
        (
            "FRICTIONLESS (pre-cost, latency 0)",
            job("cost:frictionless", base, settings=friction_free),
        ),
        ("latency 0 ms", job("cost:lat0", base, settings=replace(settings, latency_ms=0))),
        ("latency 400 ms", job("cost:lat400", base, settings=replace(settings, latency_ms=400))),
        (
            "slippage 0",
            job("cost:slip0", base, settings=replace(settings, slippage_points=Decimal(0))),
        ),
        (
            "slippage 0.10",
            job("cost:slip10", base, settings=replace(settings, slippage_points=Decimal("0.10"))),
        ),
        ("commission 0", job("cost:comm0", base, spec=synthetic_spec(Decimal(0), args.leverage))),
        (
            "commission 7/lot/side",
            job("cost:comm7", base, spec=synthetic_spec(Decimal(7), args.leverage)),
        ),
        (
            "TP fill at limit price",
            job("cost:tplimit", base, settings=replace(settings, tp_fill=TpFillRule.LIMIT_PRICE)),
        ),
    ]
    spread_cases = []
    for ms in ("0.20", "0.30", "0.40", "0.50", "0.80", "5.00"):
        r = risk_edge.model_copy(
            update={"filters": risk_edge.filters.model_copy(update={"max_spread": Decimal(ms)})}
        )
        spread_cases.append((ms, job(f"spread:{ms}", base, risk=r)))
    null_jobs = [
        job("null:after_costs", base, source=null_src),
        job("null:frictionless", base, source=null_src, settings=friction_free),
    ]
    live_job = job("live:baseline_full_period", base, risk=risk_live)

    batch1 = (
        grid_jobs
        + oat_jobs
        + [j for _, j in cost_cases]
        + [j for _, j in spread_cases]
        + null_jobs
        + [live_job]
    )
    print(f"batch 1: {len(batch1)} jobs ...", flush=True)
    ticks = load_ticks(regime_src)
    fp = ticks.fingerprint()
    out_root = args.runs_dir or REPO_ROOT / cfg.engine.storage.runs_dir
    study_dir = out_root / f"wf-momentum_v1-{fp[:10]}"
    study_dir.mkdir(parents=True, exist_ok=True)
    ckpt = study_dir / "batch1.pkl"
    pool = JobPool(args.workers)
    res1 = None
    if args.resume and ckpt.exists():
        saved = pickle.loads(ckpt.read_bytes())
        if saved["code"] == code_at_start and saved["tags"] == [j.tag for j in batch1]:
            res1 = saved["results"]
            print("batch 1: resumed from checkpoint", flush=True)
    if res1 is None:
        res1 = pool.run(batch1)
        ckpt.write_bytes(
            pickle.dumps({"code": code_at_start, "tags": [j.tag for j in batch1], "results": res1})
        )
    it = iter(res1)
    grid_res = [next(it) for _ in grid_jobs]
    oat_res = [next(it) for _ in oat_jobs]
    cost_res = [next(it) for _ in cost_cases]
    spread_res = [next(it) for _ in spread_cases]
    null_res = [next(it) for _ in null_jobs]
    live_res = next(it)
    print(f"batch 1 done in {time.time() - t_start:.0f} s", flush=True)

    # ------------------------------------------------------------------ folds and selection
    days = trading_days(ticks, spec)
    folds = make_folds(days, args.train_days, args.test_days)
    base_model = MomentumV1Params.model_validate(base)
    base_idx = next(
        (i for i, p in enumerate(grid) if MomentumV1Params.model_validate(p) == base_model), None
    )
    fold_rows = []
    segments = []
    for f in folds:
        i, is_score = select(grid_res, f, args.min_select_trades)
        oos = window_score(grid_res[i], f.test_start_ns, f.test_end_ns, 2)
        best_oos = max(
            (
                s
                for r in grid_res
                if (s := window_score(r, f.test_start_ns, f.test_end_ns, 2)) is not None
            ),
            default=None,
        )
        fold_rows.append(
            {
                "fold": f.index,
                "train": [f.train_start_ns, f.train_end_ns],
                "test": [f.test_start_ns, f.test_end_ns],
                "chosen_grid_index": i,
                "chosen_params": {
                    k: grid[i][k] for k in ("mom_lookback", "entry_z", "sl_atr", "tp_atr")
                },
                "in_sample_sharpe_gate": is_score,
                "out_of_sample_sharpe_gate": oos,
                "best_possible_oos_sharpe_gate (hindsight)": best_oos,
                "baseline_params_oos_sharpe_gate": None
                if base_idx is None
                else window_score(grid_res[base_idx], f.test_start_ns, f.test_end_ns, 2),
            }
        )
        segments.append((f.test_start_ns, f.test_end_ns, grid[i]))
    oos_start = folds[0].test_start_ns if folds else None

    # ------------------------------------------------------------------ batch 2 (stitched OOS)
    batch2 = [
        job("oos:edge_after_costs", {}, switching=tuple(segments), trade_start_ns=oos_start),
        job(
            "oos:edge_FRICTIONLESS",
            {},
            switching=tuple(segments),
            trade_start_ns=oos_start,
            settings=friction_free,
        ),
        job("oos:as_live", {}, switching=tuple(segments), trade_start_ns=oos_start, risk=risk_live),
    ]
    print(f"batch 2: {len(batch2)} stitched OOS jobs ...", flush=True)
    oos_edge, oos_free, oos_live = pool.run(batch2)
    pool.close()

    # ------------------------------------------------------------------ gate evidence + MC
    thresholds = [0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 1.0]
    min_trades_opts = [20, 30, 50]

    def gate_table(res: BacktestResult) -> list[dict[str, Any]]:
        rows = []
        for th in thresholds:
            for mt in min_trades_opts:
                g = gate_replay(
                    res.trades,
                    GateConfig(
                        sharpe_threshold=Decimal(str(th)),
                        min_trades=mt,
                        window_trades=gate.window_trades,
                        shadow_when_disabled=True,
                    ),
                )
                rows.append(
                    {
                        "threshold": th,
                        "min_trades": mt,
                        "fraction_open": g["fraction_of_trades_gate_open"],
                        "net_pnl_usd_open": g["net_pnl_usd_of_gate_open_trades"],
                    }
                )
        return rows

    thr = KillThresholds.from_risk(cfg.risk)
    margin_per_min_lot = float(spec.min_lots * spec.contract_size * Decimal(2000)) / args.leverage
    min_equity = margin_per_min_lot / float(
        cfg.risk.sizing.margin_usage * cfg.risk.sizing.tranches[0]
    )

    def mc(res: BacktestResult) -> dict[str, Any] | None:
        blocks = day_blocks(res)
        if not blocks or not any(blocks):
            return None
        return run_monte_carlo(
            blocks,
            float(args.capital),
            thr,
            n_paths=args.mc_paths,
            horizon_days=args.mc_days,
            seed=7,
            min_equity=min_equity,
        )

    spreads = (ticks.ask_pts - ticks.bid_pts) / 10**ticks.digits
    study: dict[str, Any] = {
        "args": {
            k: str(v) if isinstance(v, Decimal | Path | date) else v for k, v in vars(args).items()
        },
        "DATA_SOURCE": (
            "RECORDED ticks (main dataset); the null control stays SYNTHETIC"
            if source_kind is DataSourceKind.RECORDED
            else "SYNTHETIC ONLY - not evidence about real XAUUSD; final values need recorded ticks"
        ),
        "data_source_kind": source_kind.value,
        "datasets": {"main": regime_src.label, "null": null_src.label},
        "symbol_spec": spec.model_dump(mode="json"),
        "base_params": base,
        "base_params_source": base_source,
        "settings": to_jsonable(settings),
        "edge_mode": (
            "kill switches, daily limit and cooldown disabled for MEASUREMENT; all other "
            "checks and sizing as risk.yaml"
        ),
        "frictionless_definition": (
            "zero spread (mid prices), zero commission, zero slippage, zero latency; the "
            "conservative fill rules (trade-through limits, worst-of-next-tick stops/TP) still "
            "apply, so some execution cost vs mid-to-mid remains"
        ),
        "n_trading_days": len(days),
        "spread_usd_percentiles": {
            f"p{q}": float(np.percentile(spreads, q)) for q in (10, 50, 75, 90, 95, 99)
        },
        "walk_forward": {
            "train_days": args.train_days,
            "test_days": args.test_days,
            "min_select_trades": args.min_select_trades,
            "grid_size": len(grid),
            "folds": fold_rows,
        },
        "stitched_oos": {
            "edge_after_costs": summarize(oos_edge, gate),
            "edge_FRICTIONLESS_pre_cost": summarize(oos_free, gate),
            "as_live_from_125": summarize(oos_live, gate),
        },
        "grid_full_period": [
            {
                "params": {k: p[k] for k in ("mom_lookback", "entry_z", "sl_atr", "tp_atr")},
                **summarize(r, gate),
            }
            for p, r in zip(grid, grid_res, strict=True)
        ],
        "sensitivity_one_at_a_time": [
            {"change": label, **summarize(r, gate)}
            for (label, _), r in zip(oat, oat_res, strict=True)
        ],
        "sensitivity_costs": [
            {"case": label, **summarize(r, gate)}
            for (label, _), r in zip(cost_cases, cost_res, strict=True)
        ],
        "sensitivity_max_spread_filter": [
            {"max_spread": ms, **summarize(r, gate)}
            for (ms, _), r in zip(spread_cases, spread_res, strict=True)
        ],
        "null_dataset": {
            "after_costs": summarize(null_res[0], gate),
            "FRICTIONLESS_pre_cost": summarize(null_res[1], gate),
        },
        "as_live_full_period_baseline": summarize(live_res, gate),
        "gate_evidence": {
            "regime_stitched_oos_after_costs": gate_table(oos_edge),
            "null_after_costs": gate_table(null_res[0]),
            "note": "gate replayed over the trade sequence assuming every trade executed",
        },
        "monte_carlo_125": {
            "note": "bootstrap of stitched-OOS edge-mode after-cost trades; real kill thresholds",
            "min_equity_untradeable_usd": min_equity,
            "regime_oos": mc(oos_edge),
            "null": mc(null_res[0]),
        },
        "runtime_s": round(time.time() - t_start),
        "git_sha": git_sha(),
        "code_state_at_start": code_at_start,
        "code_state_at_end": code_state(),
        "code_changed_during_run": code_state() != code_at_start,
    }

    (study_dir / "study.json").write_text(json.dumps(to_jsonable(study), indent=2) + "\n")
    # Only the after-cost edge-mode OOS run is a gate seed candidate (ADR-015); it is
    # SYNTHETIC here, so backtest.seed ignores it unless allow_synthetic=True.
    for tag, res, st, kind in (
        ("oos_edge", oos_edge, settings, RunKind.WALKFORWARD_OOS),
        ("oos_frictionless", oos_free, friction_free, RunKind.WALKFORWARD_OOS_FRICTIONLESS),
        ("oos_as_live", oos_live, settings, RunKind.WALKFORWARD_OOS_AS_LIVE),
    ):
        write_run(
            res,
            compute_metrics(res, gate),
            settings=st,
            spec=spec,
            data_fingerprint=fp,
            runs_dir=out_root,
            run_id=f"wf-momentum_v1-{fp[:10]}-{tag}",
            data_source_kind=source_kind,
            kind=kind,
            extra_meta={
                "data_source": regime_src.label,
                "study": study_dir.name,
                "segments": segments,
            },
        )
    print(study_dir)
    print(
        json.dumps(to_jsonable({k: study[k] for k in ("stitched_oos", "null_dataset")}), indent=1)
    )
    print(f"total {time.time() - t_start:.0f} s")


if __name__ == "__main__":
    main()
