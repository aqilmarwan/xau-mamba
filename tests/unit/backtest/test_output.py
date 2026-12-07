"""Run output files (CONTRACTS §9) from a run with the real risk engine."""

from __future__ import annotations

import json
from decimal import Decimal as D
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from backtest.engine import run_backtest
from backtest.metrics import compute_metrics
from backtest.montecarlo import KillThresholds, day_blocks, run_monte_carlo
from backtest.output import DataSourceKind, make_run_id, write_run
from engine.config import load_risk
from tests.unit.backtest.conftest import (
    BREAK,
    BreakoutToy,
    real_risk,
    settings,
    small_synth,
    synth_spec,
)


def test_write_run_files_and_schema(tmp_path: Path) -> None:
    risk = load_risk()
    ticks = small_synth(seed=2)
    spec = synth_spec(schedule=BREAK)
    s = settings(timeframes=("15s",), initial_capital=D(125))
    res = run_backtest(ticks.iter_ticks(), BreakoutToy(), real_risk(spec), spec, s)
    m = compute_metrics(res, risk.gate)
    mc = run_monte_carlo(day_blocks(res), 125.0, KillThresholds.from_risk(risk), n_paths=50)
    out = write_run(
        res,
        m,
        settings=s,
        spec=spec,
        data_fingerprint=ticks.fingerprint(),
        runs_dir=tmp_path,
        data_source_kind=DataSourceKind.SYNTHETIC,
        monte_carlo=mc,
        extra_meta={"data_source": "synthetic"},
    )
    assert out.name == make_run_id("toy_breakout", s, ticks.fingerprint())
    assert sorted(p.name for p in out.iterdir()) == [
        "equity.parquet",
        "meta.json",
        "metrics.json",
        "orders.parquet",
        "trades.parquet",
    ]
    meta = json.loads((out / "meta.json").read_text())
    assert meta["seed"] == 0
    assert meta["data_source"] == "synthetic"
    assert meta["settings"]["latency_ms"] == 200
    assert meta["settings"]["slippage_points"] == "0.05"
    assert meta["symbol_spec"]["commission_per_lot_side"] == "3.5"
    assert meta["git_sha"]
    assert meta["kind"] == "backtest"
    assert meta["data_source_kind"] == "synthetic"
    assert meta["sharpe_basis"].startswith("A17")
    metrics = json.loads((out / "metrics.json").read_text())
    assert set(metrics) >= {"after_costs", "costs", "pre_cost", "execution", "gate", "monte_carlo"}
    trades = pq.read_table(out / "trades.parquet")
    assert trades.num_rows == len(res.trades) > 0
    assert trades.schema.field("pnl_net").type == "string"
    assert trades.schema.field("closed_ts_ns").type == "int64"
    assert D(trades.column("pnl_net")[0].as_py()) == res.trades[0].trade.pnl_net
    eq = pq.read_table(out / "equity.parquet")
    assert eq.column_names == ["ts_ns", "balance", "equity", "margin_used", "open_positions"]
    assert eq.num_rows > 2


def test_git_sha_is_resolved_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: two identical runs must get identical meta even if HEAD moves or git times
    out between them (seen once as a determinism-test flake under full-suite load)."""
    import subprocess

    from backtest import output

    answers = iter(["aaa\n", "bbb\n"])

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, stdout=next(answers), stderr="")

    output.git_sha.cache_clear()
    monkeypatch.setattr(output.subprocess, "run", fake_run)
    try:
        assert output.git_sha() == "aaa"
        assert output.git_sha() == "aaa"  # HEAD "moved" to bbb: still the first answer
    finally:
        output.git_sha.cache_clear()
