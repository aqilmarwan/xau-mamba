"""Weekly live (demo) vs backtest report CLI (T3.3; owner: quant-research).

    uv run python -m backtest.live_report --from 2027-01-04 --to 2027-01-08 \
        [--spec <SymbolSpec json>]   # default: the recorder's archived snapshot

Reads the engine's SQLite store (read-only) and the recorded ticks for [from, to] (UTC dates,
inclusive). It re-runs the strategy through the backtester on the SAME recorded ticks with the
broker SymbolSpec in force at the time (from the recorder's spec archive, or ``--spec``), and
writes:
- ``research/runs/live-vs-bt-<strategy>-<from>_<to>/report.json``
- ``research/runs/live-vs-bt-<strategy>-<from>_<to>/report.md``

It runs cleanly with no database, no ticks or no spec: the missing parts are reported as
"not available" with the reason.

Notes:
- The backtest does not simulate the Sharpe gate. Backtest-only trades during a closed gate are
  expected; the report lists them with that as a possible cause.
- The backtest starts flat with the live equity at the range start (or ``--capital``).
  Positions open live at the start are not reproduced.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from backtest.data import TickArrays, infer_digits, read_ticks_parquet
from backtest.engine import run_backtest
from backtest.live_compare import build_report, load_live, median_spread, render_markdown, to_json
from backtest.records import BacktestResult
from backtest.settings import BacktestSettings
from backtest.walkforward import STRATEGIES
from engine.config import REPO_ROOT, load_config
from engine.contracts import SymbolSpec
from engine.market_data.spec_archive import SpecArchive
from engine.risk import DefaultRiskEngine

NS = 1_000_000_000


def _ns(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()) * NS


def _abs(p: Path) -> Path:
    return p if p.is_absolute() else REPO_ROOT / p


def resolve_spec(
    path: Path | None, ticks_dir: Path, symbol: str, start_ns: int, end_ns: int
) -> tuple[SymbolSpec | None, str]:
    """The broker SymbolSpec for the range: ``--spec`` if given, else the recorder's archive
    (``engine.market_data.spec_archive``): the snapshot in force at the start of the range, or
    failing that the first one inside it. Returns (spec, a note for the report)."""
    if path is not None:
        return SymbolSpec.model_validate_json(path.read_text()), f"spec from {path}"
    archive = SpecArchive(ticks_dir, symbol)
    at_start, at_end = archive.at(start_ns), archive.at(end_ns - 1)
    spec = at_start or at_end
    if spec is None:
        return None, (
            "no --spec and no archived spec snapshot for the range: backtest re-run skipped "
            "(the broker SymbolSpec is required)"
        )
    note = "spec from the recorder's archive" + ("" if at_start else " (first snapshot in range)")
    if at_start is not None and at_end is not None and at_end != at_start:
        note += "; WARNING: the spec changed within the range, the re-run uses the start spec"
    return spec, note


def main(argv: list[str] | None = None) -> Path:
    ap = argparse.ArgumentParser(description="live vs backtest report")
    ap.add_argument("--from", dest="date_from", type=date.fromisoformat, required=True)
    ap.add_argument("--to", dest="date_to", type=date.fromisoformat, required=True)
    ap.add_argument("--strategy", default="momentum_v1")
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--ticks-dir", type=Path, default=None)
    ap.add_argument("--symbol", default=None)
    ap.add_argument(
        "--spec",
        type=Path,
        default=None,
        help="SymbolSpec JSON (default: the recorder's spec archive under the ticks dir)",
    )
    ap.add_argument("--capital", type=Decimal, default=None, help="if no equity snapshot")
    ap.add_argument("--warmup-hours", type=float, default=2.0)
    ap.add_argument("--tolerance-s", type=float, default=5.0)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    if args.date_to < args.date_from:
        ap.error("--to is before --from")

    cfg = load_config()
    storage = cfg.engine.storage
    db = _abs(args.db or storage.sqlite_path)
    ticks_dir = _abs(args.ticks_dir or storage.ticks_dir)
    symbol = args.symbol or cfg.engine.symbol
    out_root = _abs(args.out or storage.runs_dir)
    start_ns = _ns(args.date_from)
    end_ns = _ns(args.date_to + timedelta(days=1))
    notes: list[str] = []

    live = load_live(db, start_ns, end_ns, args.strategy)

    spec, spec_note = resolve_spec(args.spec, ticks_dir, symbol, start_ns, end_ns)
    notes.append(spec_note)
    digits = spec.digits if spec else infer_digits(ticks_dir, symbol)
    ticks: TickArrays | None = None
    warm_ns = int(args.warmup_hours * 3600 * NS)
    if digits is None:
        notes.append(f"no recorded ticks under {ticks_dir / symbol} (or digits unknown)")
    else:
        try:
            ticks = read_ticks_parquet(
                ticks_dir,
                symbol,
                digits,
                args.date_from - timedelta(days=1),
                args.date_to,
            ).between(start_ns - warm_ns, end_ns)
        except FileNotFoundError:
            notes.append(f"no recorded ticks under {ticks_dir / symbol} for the range")
        if ticks is not None and len(ticks) == 0:
            ticks = None
            notes.append("no recorded ticks inside the range")
    in_range = ticks.between(start_ns, end_ns) if ticks is not None else None

    bt: BacktestResult | None = None
    capital = live.equity_at_start or args.capital
    if spec is not None and ticks is not None:
        if capital is None:
            notes.append("no equity snapshot and no --capital: backtest re-run skipped")
        else:
            settings = BacktestSettings.from_config(
                cfg.engine.backtest,
                initial_capital=capital,
                timeframes=tuple(cfg.engine.timeframes),
            )
            strat = STRATEGIES[args.strategy](
                cfg.engine.strategies[args.strategy].params, spec.digits
            )
            risk = DefaultRiskEngine(cfg.risk, cfg.news, spec)
            bt = run_backtest(
                ticks.iter_ticks(), strat, risk, spec, settings, trade_start_ns=start_ns
            )
            notes.append(f"backtest re-run from equity {capital}; the Sharpe gate is not simulated")

    report_settings = BacktestSettings.from_config(
        cfg.engine.backtest, initial_capital=capital or Decimal(1)
    )
    report = build_report(
        live=live,
        bt=bt,
        ticks=in_range,
        settings=report_settings,
        start_ns=start_ns,
        end_ns=end_ns,
        strategy_id=args.strategy,
        data_source="RECORDED ticks" if in_range is not None else "no ticks",
        match_tolerance_s=args.tolerance_s,
        notes=notes,
    )
    out = out_root / f"live-vs-bt-{args.strategy}-{args.date_from}_{args.date_to}"
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(to_json(report))
    (out / "report.md").write_text(render_markdown(report))
    ms = median_spread(report)
    print(out / "report.md")
    print(f"median recorded spread: {ms if ms is not None else 'n/a'} (feeds max_spread)")
    return out


if __name__ == "__main__":
    main(sys.argv[1:])
