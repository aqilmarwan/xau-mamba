"""Read ``research/runs/<run_id>/`` (CONTRACTS §9, written by backtest/output.py) and build
the backtest page's data: summaries, equity and drawdown series, and the backtest vs
demo/live comparison. Read-only. Everything here is synchronous: call via ``asyncio.to_thread``.

Formats are quant-research's: unknown or missing fields degrade to ``None``/empty, never an
error, so a run written by an older or newer writer still lists."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import fmean
from typing import Any

import pyarrow.parquet as pq

from engine.api.models import (
    BacktestDetail,
    BacktestEquityPoint,
    BacktestRun,
    ComparisonSide,
)
from engine.contracts import ClosedTrade, OrderState, Side
from engine.gate.sharpe_gate import per_trade_return, rolling_sharpe

RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MAX_POINTS = 2000
NS = 1_000_000_000
_FILLED_STATES = frozenset(
    {OrderState.FILLED.value, OrderState.PARTIALLY_FILLED.value, OrderState.CLOSED.value}
)


def read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _get(d: dict[str, Any], *path: str) -> Any:
    cur: Any = d
    for p in path:
        if not isinstance(cur, dict) or p not in cur:
            return None
        cur = cur[p]
    return cur


def _f(x: Any) -> float | None:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def _s(x: Any) -> str | None:
    return None if x is None else str(x)


def _i(x: Any) -> int | None:
    try:
        return None if x is None else int(x)
    except (TypeError, ValueError):
        return None


def summarize(run_id: str, meta: dict[str, Any], metrics: dict[str, Any]) -> BacktestRun:
    killed = _get(metrics, "risk", "killed")
    return BacktestRun(
        run_id=run_id,
        strategy_id=_s(meta.get("strategy_id")),
        created_utc=_s(meta.get("created_utc")),
        data_source=_s(meta.get("data_source")),
        first_ts_ns=_i(_get(meta, "data", "first_ts_ns")),
        last_ts_ns=_i(_get(meta, "data", "last_ts_ns")),
        n_trades=_i(_get(metrics, "after_costs", "n_trades")),
        net_pnl_usd=_s(_get(metrics, "after_costs", "net_pnl_usd")),
        total_return_pct=_f(_get(metrics, "after_costs", "total_return_pct")),
        max_drawdown_pct=_f(_get(metrics, "after_costs", "max_drawdown_pct")),
        sharpe_per_trade_gate=_f(_get(metrics, "after_costs", "sharpe_per_trade_gate")),
        fill_rate=_f(_get(metrics, "execution", "fill_rate")),
        killed=killed if isinstance(killed, bool) else None,
    )


def list_runs(runs_dir: Path) -> list[BacktestRun]:
    if not runs_dir.is_dir():
        return []
    runs = [
        summarize(d.name, read_json(d / "meta.json"), read_json(d / "metrics.json"))
        for d in runs_dir.iterdir()
        if d.is_dir() and RUN_ID.match(d.name) and (d / "metrics.json").is_file()
    ]
    # Newest first by creation time; run_id breaks ties deterministically.
    return sorted(runs, key=lambda r: (r.created_utc or "", r.run_id), reverse=True)


def _dec(x: Any) -> Decimal | None:
    try:
        return Decimal(str(x))
    except (InvalidOperation, ValueError):
        return None


def equity_series(path: Path, limit: int = MAX_POINTS) -> list[BacktestEquityPoint]:
    """Equity/balance with drawdown from the running peak (percent), downsampled but always
    keeping each bucket's first point and its deepest-drawdown point so troughs survive."""
    if not path.is_file():
        return []
    cols = pq.read_table(path).to_pydict()
    ts = cols.get("ts_ns") or cols.get("ts")
    eq = cols.get("equity")
    if not ts or not eq:
        return []
    bal = cols.get("balance") or eq
    pts: list[BacktestEquityPoint] = []
    peak: Decimal | None = None
    for t, e, b in zip(ts, eq, bal, strict=True):
        ed = _dec(e)
        if ed is None:
            continue
        peak = ed if peak is None or ed > peak else peak
        dd = float((peak - ed) / peak * 100) if peak > 0 else 0.0
        pts.append(
            BacktestEquityPoint(ts_ns=int(t), equity=str(e), balance=str(b), drawdown_pct=dd)
        )
    if len(pts) <= limit:
        return pts
    buckets = max(1, limit // 2)
    size = len(pts) / buckets
    keep: set[int] = {len(pts) - 1}
    for k in range(buckets):
        lo, hi = int(k * size), max(int((k + 1) * size), int(k * size) + 1)
        chunk = range(lo, min(hi, len(pts)))
        keep.add(lo)
        keep.add(max(chunk, key=lambda i: pts[i].drawdown_pct))
    return [pts[i] for i in sorted(keep)]


def load_run(runs_dir: Path, run_id: str) -> BacktestDetail | None:
    d = runs_dir / run_id
    if not d.is_dir() or not (d / "metrics.json").is_file():
        return None
    meta = read_json(d / "meta.json")
    metrics = read_json(d / "metrics.json")
    n_trades = 0
    if (d / "trades.parquet").is_file():
        n_trades = pq.read_metadata(d / "trades.parquet").num_rows
    return BacktestDetail(
        **summarize(run_id, meta, metrics).model_dump(),
        meta=meta,
        metrics=metrics,
        equity=equity_series(d / "equity.parquet"),
        n_trades_file=n_trades,
    )


# ------------------------------------------------------------------------- comparison


def _slippage_per_oz(rows: list[dict[str, Any]]) -> float | None:
    """Mean ADVERSE slippage vs the limit price, USD/oz, over filled LIMIT/STOP orders.
    Positive = worse than the order price. Market orders have no reference price."""
    vals: list[float] = []
    for r in rows:
        if r.get("limit_price") is None or r.get("fill_price") is None:
            continue
        lp, fp = _dec(r["limit_price"]), _dec(r["fill_price"])
        if lp is None or fp is None:
            continue
        sign = 1 if r["side"] == Side.BUY.value else -1
        vals.append(float((fp - lp) * sign))
    return fmean(vals) if vals else None


def backtest_side(runs_dir: Path, run_id: str) -> ComparisonSide | None:
    d = runs_dir / run_id
    if not d.is_dir() or not (d / "metrics.json").is_file():
        return None
    meta = read_json(d / "meta.json")
    m = read_json(d / "metrics.json")
    orders: list[dict[str, Any]] = []
    if (d / "orders.parquet").is_file():
        orders = pq.read_table(d / "orders.parquet").to_pylist()
    filled = [o for o in orders if o["state"] == OrderState.FILLED.value]
    latency = _f(_get(meta, "settings", "latency_ms"))
    return ComparisonSide(
        label="backtest",
        n_trades=_i(_get(m, "after_costs", "n_trades")) or 0,
        orders_sent=len(orders) if orders else _i(_get(m, "execution", "orders_sent")),
        orders_filled=len(filled) if orders else _i(_get(m, "execution", "orders_filled")),
        fill_rate=_f(_get(m, "execution", "fill_rate")),
        avg_slippage_usd_per_oz=_slippage_per_oz(filled),
        sharpe_per_trade=_f(_get(m, "after_costs", "sharpe_per_trade_gate")),
        net_pnl_usd=_s(_get(m, "after_costs", "net_pnl_usd")),
        latency_p50_ms=latency,
        latency_p95_ms=latency,
        latency_note="assumed: backtest settings.latency_ms (a fixed delay, not measured)",
        first_ts_ns=_i(_get(meta, "data", "first_ts_ns")),
        last_ts_ns=_i(_get(meta, "data", "last_ts_ns")),
    )


def live_side(
    label: str,
    trades: list[ClosedTrade],
    orders: list[dict[str, Any]],
    executions: list[dict[str, Any]],
    latency: tuple[float, float] | None,
) -> ComparisonSide:
    """Demo/live numbers from SQLite rows, using the SAME definitions as the backtest:
    fill rate = filled entry orders / entry orders sent; Sharpe = the gate's per-trade
    statistic (``engine.gate.sharpe_gate``); slippage = adverse USD/oz vs limit price."""
    filled = [o for o in orders if o["state"] in _FILLED_STATES]
    # Fill price per order comes from its latest execution report that carries one.
    fill_price: dict[str, str] = {}
    for e in executions:
        if e["fill_price"] is not None:
            fill_price[e["client_order_id"]] = e["fill_price"]
    slip_rows = [
        {
            "limit_price": o["limit_price"],
            "fill_price": fill_price.get(o["client_order_id"]),
            "side": o["side"],
        }
        for o in filled
    ]
    rets = [r for t in trades if (r := per_trade_return(t)) is not None]
    sharpe = rolling_sharpe(rets)
    return ComparisonSide(
        label=label,
        n_trades=len(trades),
        orders_sent=len(orders),
        orders_filled=len(filled),
        fill_rate=(len(filled) / len(orders)) if orders else None,
        avg_slippage_usd_per_oz=_slippage_per_oz(slip_rows),
        sharpe_per_trade=None if sharpe is None else float(sharpe),
        net_pnl_usd=str(sum((t.pnl_net for t in trades), Decimal(0))) if trades else None,
        latency_p50_ms=None if latency is None else latency[0],
        latency_p95_ms=None if latency is None else latency[1],
        latency_note="measured: send_to_ack" if latency is not None else None,
        first_ts_ns=min((t.opened_ts_ns for t in trades), default=None),
        last_ts_ns=max((t.closed_ts_ns for t in trades), default=None),
    )
