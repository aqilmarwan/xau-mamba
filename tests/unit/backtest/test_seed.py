"""Sharpe-gate seed source (ADR-015)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

import pytest

from backtest.metrics import compute_metrics
from backtest.output import DataSourceKind, RunKind, write_run
from backtest.records import BacktestResult
from backtest.seed import find_gate_seed_run, load_gate_seed, read_closed_trades
from engine.config import GateConfig
from engine.gate.sharpe_gate import SharpeGateImpl, per_trade_return, rolling_sharpe
from tests.unit.backtest.conftest import settings, synth_spec
from tests.unit.backtest.test_metrics_montecarlo import result, trade


def res(pnls: list[str], sid: str = "s") -> BacktestResult:
    # trade() builds strategy_id "s"; closes are spread over time in index order
    trades = [trade(i, p, pre="0") for i, p in enumerate(pnls)]
    trades = [replace(t, trade=t.trade.model_copy(update={"strategy_id": sid})) for t in trades]
    return replace(result(trades, [], []), strategy_id=sid)


def write(
    runs: Path,
    name: str,
    r: BacktestResult,
    *,
    kind: RunKind = RunKind.WALKFORWARD_OOS,
    src: DataSourceKind = DataSourceKind.RECORDED,
    when: int = 1,
    frictionless: bool = False,
) -> Path:
    st = settings(frictionless=frictionless)
    return write_run(
        r,
        compute_metrics(r),
        settings=st,
        spec=synth_spec(),
        data_fingerprint="f",
        runs_dir=runs,
        run_id=name,
        data_source_kind=src,
        kind=kind,
        created_utc=datetime(2026, 12, when, tzinfo=UTC),
    )


def test_newest_recorded_oos_run_is_loaded_in_order(tmp_path: Path) -> None:
    write(tmp_path, "old", res(["1", "2"]), when=1)
    newest = res(["5", "-3", "4"])
    write(tmp_path, "new", newest, when=3)
    seeds = load_gate_seed(tmp_path, "s")
    assert seeds == [t.trade for t in newest.trades]
    assert [t.closed_ts_ns for t in seeds] == sorted(t.closed_ts_ns for t in seeds)
    run = find_gate_seed_run(tmp_path, "s")
    assert run is not None
    assert run.run_id == "new"
    assert run.data_source_kind is DataSourceKind.RECORDED


def test_synthetic_never_qualifies_by_default(tmp_path: Path) -> None:
    write(tmp_path, "synth", res(["1", "2"]), src=DataSourceKind.SYNTHETIC, when=5)
    assert load_gate_seed(tmp_path, "s") == []
    assert len(load_gate_seed(tmp_path, "s", allow_synthetic=True)) == 2
    # a recorded run wins over a NEWER synthetic one when synthetic is not allowed
    write(tmp_path, "rec", res(["7"]), when=1)
    assert [t.pnl_net for t in load_gate_seed(tmp_path, "s")] == [D("7")]


def test_non_qualifying_runs_ignored(tmp_path: Path) -> None:
    write(tmp_path, "plain", res(["1"]), kind=RunKind.BACKTEST)
    write(tmp_path, "live", res(["1"]), kind=RunKind.WALKFORWARD_OOS_AS_LIVE)
    write(
        tmp_path, "free", res(["1"]), kind=RunKind.WALKFORWARD_OOS_FRICTIONLESS, frictionless=True
    )
    write(tmp_path, "other", res(["1"], sid="other"))
    assert load_gate_seed(tmp_path, "s") == []
    assert len(load_gate_seed(tmp_path, "other")) == 1


def test_frictionless_oos_cannot_be_written_as_seed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="after costs"):
        write(tmp_path, "bad", res(["1"]), frictionless=True)


def test_hand_edited_frictionless_meta_is_rejected(tmp_path: Path) -> None:
    out = write(tmp_path, "edited", res(["1"]))
    meta = json.loads((out / "meta.json").read_text())
    meta["settings"]["frictionless"] = True
    (out / "meta.json").write_text(json.dumps(meta))
    assert load_gate_seed(tmp_path, "s") == []


def test_corrupt_newest_run_falls_back(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    write(tmp_path, "good", res(["3"]), when=1)
    bad = write(tmp_path, "bad", res(["9"]), when=2)
    (bad / "trades.parquet").write_bytes(b"not parquet")
    (tmp_path / "junk").mkdir()
    (tmp_path / "junk" / "meta.json").write_text("{not json")
    assert [t.pnl_net for t in load_gate_seed(tmp_path, "s")] == [D("3")]
    assert "unreadable" in caplog.text


def test_missing_dir_is_empty(tmp_path: Path) -> None:
    assert load_gate_seed(tmp_path / "nope", "s") == []


def test_round_trip_feeds_gate_on_a17_basis(tmp_path: Path) -> None:
    r = res(["10", "-5", "10", "-5", "8"])
    write(tmp_path, "run", r)
    seeds = load_gate_seed(tmp_path, "s")
    assert read_closed_trades(tmp_path / "run" / "trades.parquet") == seeds
    gate = SharpeGateImpl(
        GateConfig(
            sharpe_threshold=D("0.1"), min_trades=5, window_trades=100, shadow_when_disabled=True
        ),
        ["s"],
    )
    gate.seed(seeds)
    expected = rolling_sharpe([per_trade_return(t) for t in seeds])  # type: ignore[misc]
    assert gate.sharpe("s") == expected
    assert gate.n_trades("s") == 5
    assert gate.is_enabled("s") is (expected is not None and expected >= D("0.1"))
