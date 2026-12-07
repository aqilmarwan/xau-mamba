"""Sharpe-gate seed source (ADR-015; owner: quant-research).

At startup the live engine seeds each strategy's Sharpe gate with the after-cost,
OUT-OF-SAMPLE walk-forward trades of the newest qualifying run for that strategy
(``SharpeGateImpl.seed``, A17 per-trade basis). A run qualifies when:

- ``meta.json`` has ``kind == "walkforward_oos"`` (written only for after-cost, stitched
  out-of-sample runs; ``write_run`` refuses a frictionless one) and the requested
  ``strategy_id``;
- ``settings.frictionless`` is false (checked again, defensively);
- ``data_source_kind == "recorded"``. SYNTHETIC runs never qualify unless
  ``allow_synthetic=True`` (default False: a gate must not be opened by made-up data);
- ``trades.parquet`` loads into valid ``ClosedTrade`` rows.

"Newest" means the latest ``created_utc``, with ties broken by run id. A newest run that fails
to load is skipped (with a warning) in favour of the next one. With no qualifying run the
result is empty: nothing is seeded and every signal is a shadow signal until real trades
accumulate (ADR-015).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from backtest.output import DataSourceKind, RunKind
from engine.contracts import ClosedTrade, Side

log = logging.getLogger(__name__)

TRADE_COLUMNS = (
    "position_id",
    "strategy_id",
    "side",
    "lots",
    "entry",
    "exit",
    "pnl_gross",
    "costs",
    "pnl_net",
    "opened_ts_ns",
    "closed_ts_ns",
)


@dataclass(frozen=True)
class SeedRun:
    run_id: str
    path: Path
    created_utc: str
    data_source_kind: DataSourceKind
    trades: tuple[ClosedTrade, ...]


def read_closed_trades(path: Path) -> list[ClosedTrade]:
    """``ClosedTrade`` rows of a run's ``trades.parquet``, oldest close first."""
    table = pq.read_table(path, columns=list(TRADE_COLUMNS))
    rows = table.to_pylist()
    trades = [
        ClosedTrade(
            position_id=int(r["position_id"]),
            strategy_id=r["strategy_id"],
            side=Side(r["side"]),
            lots=Decimal(r["lots"]),
            entry=Decimal(r["entry"]),
            exit=Decimal(r["exit"]),
            pnl_gross=Decimal(r["pnl_gross"]),
            costs=Decimal(r["costs"]),
            pnl_net=Decimal(r["pnl_net"]),
            opened_ts_ns=int(r["opened_ts_ns"]),
            closed_ts_ns=int(r["closed_ts_ns"]),
        )
        for r in rows
    ]
    trades.sort(key=lambda t: (t.closed_ts_ns, t.position_id))
    return trades


def _candidate(meta: dict[str, Any], strategy_id: str, allow_synthetic: bool) -> bool:
    if meta.get("kind") != RunKind.WALKFORWARD_OOS.value:
        return False
    if meta.get("strategy_id") != strategy_id:
        return False
    if (meta.get("settings") or {}).get("frictionless", True) is not False:
        return False
    src = meta.get("data_source_kind")
    if src == DataSourceKind.RECORDED.value:
        return True
    return allow_synthetic and src == DataSourceKind.SYNTHETIC.value


def find_gate_seed_run(
    runs_dir: Path, strategy_id: str, *, allow_synthetic: bool = False
) -> SeedRun | None:
    """The newest qualifying walk-forward OOS run for ``strategy_id``, or None."""
    if not runs_dir.is_dir():
        return None
    cands: list[tuple[str, str, Path, dict[str, Any]]] = []
    for meta_path in runs_dir.glob("*/meta.json"):
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, ValueError) as exc:
            log.warning("gate seed: skipping %s: unreadable meta.json (%s)", meta_path.parent, exc)
            continue
        if not isinstance(meta, dict) or not _candidate(meta, strategy_id, allow_synthetic):
            continue
        cands.append((str(meta.get("created_utc", "")), meta_path.parent.name, meta_path, meta))
    for created, run_id, meta_path, meta in sorted(cands, reverse=True):
        try:
            trades = [
                t
                for t in read_closed_trades(meta_path.parent / "trades.parquet")
                if t.strategy_id == strategy_id
            ]
        except Exception as exc:
            log.warning("gate seed: skipping %s: unreadable trades (%s)", meta_path.parent, exc)
            continue
        return SeedRun(
            run_id=run_id,
            path=meta_path.parent,
            created_utc=created,
            data_source_kind=DataSourceKind(meta["data_source_kind"]),
            trades=tuple(trades),
        )
    return None


def load_gate_seed(
    runs_dir: Path, strategy_id: str, *, allow_synthetic: bool = False
) -> list[ClosedTrade]:
    """Seed trades for ``SharpeGateImpl.seed`` (oldest first); empty if no run qualifies."""
    run = find_gate_seed_run(runs_dir, strategy_id, allow_synthetic=allow_synthetic)
    return [] if run is None else list(run.trades)
