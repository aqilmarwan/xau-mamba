"""Write backtest runs to ``research/runs/<run_id>/`` (CONTRACTS §9; owner: quant-research).

Files:
- ``meta.json``: run id, strategy, settings, symbol spec, data range and fingerprint, seed,
  git sha, ``created_utc`` (the only non-deterministic field).
- ``metrics.json``: ``backtest.metrics.compute_metrics`` output, plus ``monte_carlo`` if run.
- ``equity.parquet``: ts_ns:int64, balance/equity/margin_used: string (Decimal),
  open_positions:int32.
- ``trades.parquet``: ``ClosedTrade`` fields (Decimals as strings, sides/enums as strings,
  timestamps int64) plus exit_reason, order_type, signal_ts_ns, commission, spread_cost,
  slippage_cost, pnl_pre_cost (PRE-COST, labelled), equity_before, initial_risk, mae (strings)
  and ret_net, mae_ret (float64).
- ``orders.parquet`` (additive): one row per entry order with its outcome, used for fill-rate
  and live-vs-backtest comparison.
Decimal values travel as strings, as in the API (CONTRACTS §0).
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from backtest.records import BacktestResult
from backtest.settings import BacktestSettings
from engine.contracts import SymbolSpec

REPO_ROOT = Path(__file__).resolve().parent.parent


def to_jsonable(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, Enum):
        return obj.value
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [to_jsonable(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    return obj


def git_sha() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = out.stdout.strip()
    return sha if out.returncode == 0 and sha else "unknown"


def make_run_id(
    strategy_id: str, settings: BacktestSettings, data_fingerprint: str, extra: str = ""
) -> str:
    """Deterministic id: same strategy, settings and data -> same id."""
    payload = json.dumps(
        [strategy_id, to_jsonable(settings), data_fingerprint, extra], sort_keys=True
    ).encode()
    return f"{strategy_id}-{hashlib.sha256(payload).hexdigest()[:12]}"


def _s(x: Decimal) -> str:
    return str(x)


def equity_table(res: BacktestResult) -> pa.Table:
    e = res.equity
    return pa.table(
        {
            "ts_ns": pa.array([x.ts_ns for x in e], type=pa.int64()),
            "balance": pa.array([_s(x.balance) for x in e], type=pa.string()),
            "equity": pa.array([_s(x.equity) for x in e], type=pa.string()),
            "margin_used": pa.array([_s(x.margin_used) for x in e], type=pa.string()),
            "open_positions": pa.array([x.open_positions for x in e], type=pa.int32()),
        }
    )


def trades_table(res: BacktestResult) -> pa.Table:
    rows = res.trades
    t = [r.trade for r in rows]
    return pa.table(
        {
            "position_id": pa.array([x.position_id for x in t], type=pa.int64()),
            "strategy_id": pa.array([x.strategy_id for x in t], type=pa.string()),
            "side": pa.array([x.side.value for x in t], type=pa.string()),
            "lots": pa.array([_s(x.lots) for x in t], type=pa.string()),
            "entry": pa.array([_s(x.entry) for x in t], type=pa.string()),
            "exit": pa.array([_s(x.exit) for x in t], type=pa.string()),
            "pnl_gross": pa.array([_s(x.pnl_gross) for x in t], type=pa.string()),
            "costs": pa.array([_s(x.costs) for x in t], type=pa.string()),
            "pnl_net": pa.array([_s(x.pnl_net) for x in t], type=pa.string()),
            "opened_ts_ns": pa.array([x.opened_ts_ns for x in t], type=pa.int64()),
            "closed_ts_ns": pa.array([x.closed_ts_ns for x in t], type=pa.int64()),
            "exit_reason": pa.array([r.exit_reason.value for r in rows], type=pa.string()),
            "order_type": pa.array([r.order_type.value for r in rows], type=pa.string()),
            "signal_ts_ns": pa.array([r.signal_ts_ns for r in rows], type=pa.int64()),
            "commission": pa.array([_s(r.commission) for r in rows], type=pa.string()),
            "spread_cost": pa.array([_s(r.spread_cost) for r in rows], type=pa.string()),
            "slippage_cost": pa.array([_s(r.slippage_cost) for r in rows], type=pa.string()),
            "pnl_pre_cost": pa.array([_s(r.pnl_pre_cost) for r in rows], type=pa.string()),
            "equity_before": pa.array([_s(r.equity_before) for r in rows], type=pa.string()),
            "initial_risk": pa.array([_s(r.initial_risk) for r in rows], type=pa.string()),
            "mae": pa.array([_s(r.mae) for r in rows], type=pa.string()),
            "ret_net": pa.array([float(r.ret_net) for r in rows], type=pa.float64()),
            "mae_ret": pa.array([float(r.mae_ret) for r in rows], type=pa.float64()),
        }
    )


def orders_table(res: BacktestResult) -> pa.Table:
    o = res.orders

    def opt(x: Decimal | None) -> str | None:
        return None if x is None else str(x)

    return pa.table(
        {
            "order_id": pa.array([x.order_id for x in o], type=pa.int64()),
            "client_order_id": pa.array([str(x.client_order_id) for x in o], type=pa.string()),
            "strategy_id": pa.array([x.strategy_id for x in o], type=pa.string()),
            "side": pa.array([x.side.value for x in o], type=pa.string()),
            "order_type": pa.array([x.order_type.value for x in o], type=pa.string()),
            "lots": pa.array([_s(x.lots) for x in o], type=pa.string()),
            "limit_price": pa.array([opt(x.limit_price) for x in o], type=pa.string()),
            "sl": pa.array([_s(x.sl) for x in o], type=pa.string()),
            "tp": pa.array([_s(x.tp) for x in o], type=pa.string()),
            "decision_ns": pa.array([x.decision_ns for x in o], type=pa.int64()),
            "arrival_ns": pa.array([x.arrival_ns for x in o], type=pa.int64()),
            "expiry_ns": pa.array([x.expiry_ns for x in o], type=pa.int64()),
            "state": pa.array([x.state.value for x in o], type=pa.string()),
            "reason": pa.array([x.reason for x in o], type=pa.string()),
            "fill_price": pa.array([opt(x.fill_price) for x in o], type=pa.string()),
            "fill_ts_ns": pa.array([x.fill_ts_ns for x in o], type=pa.int64()),
            "position_id": pa.array([x.position_id for x in o], type=pa.int64()),
        }
    )


def write_run(
    res: BacktestResult,
    metrics: dict[str, Any],
    *,
    settings: BacktestSettings,
    spec: SymbolSpec,
    data_fingerprint: str,
    runs_dir: Path,
    run_id: str | None = None,
    monte_carlo: dict[str, Any] | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> Path:
    rid = run_id or make_run_id(res.strategy_id, settings, data_fingerprint)
    out = runs_dir / rid
    out.mkdir(parents=True, exist_ok=True)
    meta = {
        "run_id": rid,
        "strategy_id": res.strategy_id,
        "settings": to_jsonable(settings),
        "symbol_spec": spec.model_dump(mode="json"),
        "data": {
            "fingerprint_sha256": data_fingerprint,
            "first_ts_ns": res.first_ts_ns,
            "last_ts_ns": res.last_ts_ns,
            "trade_start_ns": res.trade_start_ns,
            "n_ticks": res.n_ticks,
        },
        "seed": settings.seed,
        "git_sha": git_sha(),
        "created_utc": datetime.now(UTC).isoformat(),
        **(extra_meta or {}),
    }
    full = dict(metrics)
    if monte_carlo is not None:
        full["monte_carlo"] = monte_carlo
    (out / "meta.json").write_text(json.dumps(to_jsonable(meta), indent=2, sort_keys=True) + "\n")
    (out / "metrics.json").write_text(
        json.dumps(to_jsonable(full), indent=2, sort_keys=True) + "\n"
    )
    pq.write_table(equity_table(res), out / "equity.parquet")
    pq.write_table(trades_table(res), out / "trades.parquet")
    pq.write_table(orders_table(res), out / "orders.parquet")
    return out
