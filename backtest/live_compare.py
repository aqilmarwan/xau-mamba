"""Live (demo) vs backtest comparison for the weekly report (T3.3; owner: quant-research).

Inputs:
- the engine's SQLite store (CONTRACTS §8), read READ-ONLY: closed trades, orders, executions,
  latency samples, risk events, equity snapshots. Rows are parsed from their ``payload``
  contract JSON wherever one exists. A missing database file or table counts as empty, never
  as an error.
- recorded ticks (``TickArrays``) for the same range: used for quotes at decision and fill
  time, the spread distribution, and the backtest re-run (done by the caller).
- optionally a ``BacktestResult`` of the strategy re-run on those ticks.

Measured against the model's assumptions (``config/default.yaml`` ``backtest.*``):
- **Slippage, MARKET-type fills:**
  - ``adverse_vs_decision``: fill vs the executable quote at order creation (local clock).
    This includes the price drift during latency.
  - ``adverse_vs_fill_quote``: fill vs the executable quote at the fill's timestamp. This is
    pure slippage, comparable to ``slippage_points``.
  - Positive = against us.
- **LIMIT fills:** fill vs the limit price. The model assumes exactly the limit.
- **Latency:**
  - per-stage percentiles (``signal_to_send``, ``send_to_ack``, ``send_to_fill``, ...)
  - the data lag (tick recv - server ts)
  - a model-comparable estimate: p50 data lag + p50 signal_to_send + p50 send_to_ack / 2,
    compared with ``latency_ms``
- **Fill rate** of LIMIT orders (live vs backtest).
- **Spread distribution:** percentiles of ask - bid. Their median feeds the final
  ``max_spread`` proposal (quant findings §2).
- **Trade matching:** a live trade and a backtest trade match when they are on the same side
  and opened within ``match_tolerance_s`` of each other. Each match gets a divergence
  explanation. Unmatched trades get the most likely cause from context: nearby orders, their
  states, and risk events.

All money and prices stay ``Decimal``; ratios and statistics are floats.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from statistics import fmean
from typing import Any

import numpy as np

from backtest.data import TickArrays
from backtest.fills import ExitReason
from backtest.metrics import gate_returns, gate_sharpe
from backtest.records import BacktestResult, OrderRecord, TradeRecord
from backtest.settings import BacktestSettings
from engine.contracts import (
    ClosedTrade,
    OrderIntent,
    OrderState,
    OrderType,
    RiskEvent,
    Side,
)
from engine.gate.sharpe_gate import per_trade_return, rolling_sharpe

NS = 1_000_000_000
FILL_STATES = {OrderState.FILLED.value, OrderState.PARTIALLY_FILLED.value}
PCTS = (10, 25, 50, 75, 90, 95, 99)

# ---------------------------------------------------------------------------- live data


@dataclass(frozen=True)
class LiveOrder:
    client_order_id: str
    side: Side
    order_type: OrderType
    lots: Decimal
    limit_price: Decimal | None
    sl: Decimal
    tp: Decimal
    state: str
    created_ts_ns: int
    signal_ts_ns: int | None


@dataclass(frozen=True)
class LiveFill:
    client_order_id: str
    state: str
    filled_lots: Decimal
    fill_price: Decimal | None
    ts_ns: int
    ack_latency_ms: float | None


@dataclass(frozen=True)
class LiveData:
    trades: list[ClosedTrade] = field(default_factory=list)
    orders: list[LiveOrder] = field(default_factory=list)
    fills: list[LiveFill] = field(default_factory=list)
    latency: dict[str, list[float]] = field(default_factory=dict)
    risk_events: list[RiskEvent] = field(default_factory=list)
    equity_at_start: Decimal | None = None
    notes: list[str] = field(default_factory=list)


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def load_live(db_path: Path, start_ns: int, end_ns: int, strategy_id: str) -> LiveData:
    """Live records of ``strategy_id`` in [start_ns, end_ns) from the engine's SQLite store."""
    if not db_path.is_file():
        return LiveData(notes=[f"no database at {db_path}: live side is empty"])
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = _tables(conn)
        notes = [f"table {t} missing: treated as empty" for t in sorted(_WANTED - tables)]
        hi = end_ns - 1
        trades: list[ClosedTrade] = []
        if "closed_trades" in tables:
            for r in conn.execute(
                "SELECT payload FROM closed_trades WHERE closed_ts_ns BETWEEN ? AND ? "
                "ORDER BY closed_ts_ns, position_id",
                (start_ns, hi),
            ):
                t = ClosedTrade.model_validate_json(r["payload"])
                if t.strategy_id == strategy_id:
                    trades.append(t)
        orders: list[LiveOrder] = []
        if "orders" in tables:
            for r in conn.execute(
                "SELECT client_order_id, state, created_ts_ns, payload FROM orders "
                "WHERE strategy_id = ? AND created_ts_ns BETWEEN ? AND ? ORDER BY created_ts_ns",
                (strategy_id, start_ns, hi),
            ):
                it = OrderIntent.model_validate_json(r["payload"])
                orders.append(
                    LiveOrder(
                        client_order_id=str(r["client_order_id"]),
                        side=it.side,
                        order_type=it.order_type,
                        lots=it.lots,
                        limit_price=it.limit_price,
                        sl=it.sl,
                        tp=it.tp,
                        state=str(r["state"]),
                        created_ts_ns=int(r["created_ts_ns"]),
                        signal_ts_ns=it.signal.ts_ns,
                    )
                )
        ids = {o.client_order_id for o in orders}
        fills: list[LiveFill] = []
        if "executions" in tables:
            for r in conn.execute(
                "SELECT client_order_id, state, filled_lots, fill_price, ts_ns, ack_latency_ms "
                "FROM executions WHERE ts_ns BETWEEN ? AND ? ORDER BY ts_ns, id",
                (start_ns, end_ns + 3600 * NS),  # fills of orders created just before the end
            ):
                if str(r["client_order_id"]) not in ids:
                    continue
                fills.append(
                    LiveFill(
                        client_order_id=str(r["client_order_id"]),
                        state=str(r["state"]),
                        filled_lots=Decimal(str(r["filled_lots"])),
                        fill_price=None if r["fill_price"] is None else Decimal(r["fill_price"]),
                        ts_ns=int(r["ts_ns"]),
                        ack_latency_ms=r["ack_latency_ms"],
                    )
                )
        latency: dict[str, list[float]] = {}
        if "latency_samples" in tables:
            for r in conn.execute(
                "SELECT stage, ms FROM latency_samples WHERE ts_ns BETWEEN ? AND ? ORDER BY id",
                (start_ns, hi),
            ):
                latency.setdefault(str(r["stage"]), []).append(float(r["ms"]))
        events: list[RiskEvent] = []
        if "risk_events" in tables:
            events = [
                RiskEvent.model_validate_json(r["payload"])
                for r in conn.execute(
                    "SELECT payload FROM risk_events WHERE ts_ns BETWEEN ? AND ? ORDER BY ts_ns",
                    (start_ns, hi),
                )
            ]
        equity: Decimal | None = None
        if "equity_snapshots" in tables:
            row = (
                conn.execute(
                    "SELECT equity FROM equity_snapshots WHERE ts_ns <= ? "
                    "ORDER BY ts_ns DESC LIMIT 1",
                    (start_ns,),
                ).fetchone()
                or conn.execute(
                    "SELECT equity FROM equity_snapshots WHERE ts_ns BETWEEN ? AND ? "
                    "ORDER BY ts_ns LIMIT 1",
                    (start_ns, hi),
                ).fetchone()
            )
            equity = None if row is None else Decimal(row["equity"])
        return LiveData(trades, orders, fills, latency, events, equity, notes)
    finally:
        conn.close()


_WANTED = {
    "closed_trades",
    "orders",
    "executions",
    "latency_samples",
    "risk_events",
    "equity_snapshots",
}

# ---------------------------------------------------------------------------- statistics


def pct(values: Sequence[float]) -> dict[str, float] | None:
    if not values:
        return None
    arr = np.asarray(values, dtype=float)
    out = {f"p{p}": float(np.percentile(arr, p)) for p in PCTS}
    out["mean"] = float(arr.mean())
    out["n"] = float(len(arr))
    return out


def spread_stats(ticks: TickArrays | None) -> dict[str, Any]:
    if ticks is None or len(ticks) == 0:
        return {"n_ticks": 0, "usd": None}
    s = (ticks.ask_pts - ticks.bid_pts) / 10**ticks.digits
    return {"n_ticks": len(ticks), "usd": pct(s.tolist())}


def quote_at(ticks: TickArrays, t_ns: int, *, clock: str) -> tuple[Decimal, Decimal] | None:
    """(bid, ask) of the last tick at or before ``t_ns``. ``clock`` is ``"recv"`` (local
    clock, for decisions) or ``"server"`` (broker clock, for fills)."""
    axis = ticks.recv_ts_ns if clock == "recv" else ticks.ts_ns
    i = int(np.searchsorted(axis, t_ns, "right")) - 1
    if i < 0:
        return None
    d = ticks.digits
    return Decimal(int(ticks.bid_pts[i])).scaleb(-d), Decimal(int(ticks.ask_pts[i])).scaleb(-d)


def _exec_px(q: tuple[Decimal, Decimal], side: Side) -> Decimal:
    return q[1] if side is Side.BUY else q[0]


def execution_rows(live: LiveData, ticks: TickArrays | None) -> list[dict[str, Any]]:
    """One row per filled live order: fill vs decision quote, fill-time quote and limit."""
    first_fill: dict[str, LiveFill] = {}
    for f in live.fills:
        if f.state in FILL_STATES and f.fill_price is not None:
            first_fill.setdefault(f.client_order_id, f)
    rows = []
    for o in live.orders:
        fill = first_fill.get(o.client_order_id)
        if fill is None or fill.fill_price is None:
            continue
        row: dict[str, Any] = {
            "client_order_id": o.client_order_id,
            "side": o.side.value,
            "order_type": o.order_type.value,
            "fill_price": fill.fill_price,
            "created_ts_ns": o.created_ts_ns,
            "fill_ts_ns": fill.ts_ns,
            "ack_latency_ms": fill.ack_latency_ms,
        }
        sign = o.side.sign
        if o.order_type is OrderType.LIMIT and o.limit_price is not None:
            row["adverse_vs_limit"] = (fill.fill_price - o.limit_price) * sign
        if ticks is not None and len(ticks):
            qd = quote_at(ticks, o.created_ts_ns, clock="recv")
            qf = quote_at(ticks, fill.ts_ns, clock="server")
            if qd is not None:
                row["decision_quote"] = _exec_px(qd, o.side)
                row["adverse_vs_decision"] = (fill.fill_price - row["decision_quote"]) * sign
            if qf is not None:
                row["fill_time_quote"] = _exec_px(qf, o.side)
                row["adverse_vs_fill_quote"] = (fill.fill_price - row["fill_time_quote"]) * sign
        rows.append(row)
    return rows


def slippage_summary(rows: list[dict[str, Any]], settings: BacktestSettings) -> dict[str, Any]:
    def col(key: str, types: set[str]) -> list[float]:
        return [float(r[key]) for r in rows if key in r and r["order_type"] in types]

    market = {OrderType.MARKET.value, OrderType.STOP.value}
    return {
        "model_slippage_points": float(settings.slippage_points),
        "market_adverse_vs_fill_quote_usd": pct(col("adverse_vs_fill_quote", market)),
        "market_adverse_vs_decision_usd": pct(col("adverse_vs_decision", market)),
        "limit_adverse_vs_limit_usd": pct(col("adverse_vs_limit", {OrderType.LIMIT.value})),
        "note": (
            "positive = against us. Compare market adverse_vs_fill_quote with "
            "model_slippage_points; adverse_vs_decision also includes the drift during latency"
        ),
    }


def latency_summary(
    live: LiveData, ticks: TickArrays | None, settings: BacktestSettings
) -> dict[str, Any]:
    stages = {k: pct(v) for k, v in sorted(live.latency.items())}
    lag = None
    if ticks is not None and len(ticks):
        lag = pct(((ticks.recv_ts_ns - ticks.ts_ns) / 1e6).tolist())
    parts = [
        (lag or {}).get("p50"),
        (stages.get("signal_to_send") or {}).get("p50"),
        None
        if (stages.get("send_to_ack") or {}).get("p50") is None
        else (stages["send_to_ack"] or {})["p50"] / 2,
    ]
    est = sum(p for p in parts if p is not None) if all(p is not None for p in parts) else None
    return {
        "model_latency_ms": settings.latency_ms,
        "stages_ms": stages,
        "data_lag_ms": lag,
        "model_comparable_estimate_ms": est,
        "estimate_definition": "p50 data lag + p50 signal_to_send + p50 send_to_ack / 2",
    }


def live_fill_rate(live: LiveData) -> dict[str, Any]:
    filled_ids = {f.client_order_id for f in live.fills if f.state in FILL_STATES}
    out: dict[str, Any] = {}
    for ot in OrderType:
        sent = [
            o
            for o in live.orders
            if o.order_type is ot and o.state != OrderState.PENDING_RISK.value
        ]
        if sent:
            n_f = sum(1 for o in sent if o.client_order_id in filled_ids)
            out[ot.value] = {"sent": len(sent), "filled": n_f, "fill_rate": n_f / len(sent)}
    return out


def bt_fill_rate(res: BacktestResult) -> dict[str, Any]:
    out: dict[str, Any] = {}
    sent_all = [o for o in res.orders if o.reason not in ("end_of_data",)]
    for ot in OrderType:
        sent = [o for o in sent_all if o.order_type is ot]
        if sent:
            n_f = sum(1 for o in sent if o.state is OrderState.FILLED)
            out[ot.value] = {"sent": len(sent), "filled": n_f, "fill_rate": n_f / len(sent)}
    return out


def trade_stats(trades: Sequence[ClosedTrade]) -> dict[str, Any]:
    n = len(trades)
    rets = [r for t in trades if (r := per_trade_return(t)) is not None]
    s = rolling_sharpe(rets)
    return {
        "n_trades": n,
        "win_rate": (sum(1 for t in trades if t.pnl_net > 0) / n) if n else None,
        "sharpe_per_trade_gate": None if s is None else float(s),
        "net_pnl_usd": str(sum((t.pnl_net for t in trades), Decimal(0))),
        "costs_usd": str(sum((t.costs for t in trades), Decimal(0))),
        "avg_hold_s": fmean([(t.closed_ts_ns - t.opened_ts_ns) / NS for t in trades])
        if n
        else None,
    }


# ---------------------------------------------------------------------------- matching


@dataclass(frozen=True)
class Match:
    live: ClosedTrade
    bt: TradeRecord


def match_trades(
    live: Sequence[ClosedTrade], bt: Sequence[TradeRecord], tolerance_ns: int
) -> tuple[list[Match], list[ClosedTrade], list[TradeRecord]]:
    """Greedy one-to-one matching on side and open time (closest first)."""
    cands = []
    for i, lt in enumerate(live):
        for j, bt_t in enumerate(bt):
            if lt.side is not bt_t.trade.side:
                continue
            d = abs(lt.opened_ts_ns - bt_t.trade.opened_ts_ns)
            if d <= tolerance_ns:
                cands.append((d, i, j))
    used_l: set[int] = set()
    used_b: set[int] = set()
    matches: list[tuple[int, Match]] = []
    for _, i, j in sorted(cands):
        if i in used_l or j in used_b:
            continue
        used_l.add(i)
        used_b.add(j)
        matches.append((i, Match(live[i], bt[j])))
    matches.sort(key=lambda x: x[0])
    live_only = [t for i, t in enumerate(live) if i not in used_l]
    bt_only = [t for j, t in enumerate(bt) if j not in used_b]
    return [m for _, m in matches], live_only, bt_only


def infer_live_exit(trade: ClosedTrade, order: LiveOrder | None) -> str:
    """SL / TP / OTHER from which protective price the exit is nearest to."""
    if order is None:
        return "UNKNOWN"
    d_sl, d_tp = abs(trade.exit - order.sl), abs(trade.exit - order.tp)
    if min(d_sl, d_tp) > abs(order.tp - order.sl) / 4:
        return "OTHER"
    return ExitReason.SL.value if d_sl <= d_tp else ExitReason.TP.value


def _order_for(trade: ClosedTrade, orders: Sequence[LiveOrder], tol_ns: int) -> LiveOrder | None:
    best = None
    for o in orders:
        if o.side is not trade.side:
            continue
        d = trade.opened_ts_ns - o.created_ts_ns
        if -tol_ns <= d <= 3600 * NS and (best is None or o.created_ts_ns > best.created_ts_ns):
            best = o
    return best


def explain_match(m: Match, order: LiveOrder | None, threshold: Decimal) -> dict[str, Any]:
    lt, bt = m.live, m.bt.trade
    sign = lt.side.sign
    entry_worse = (lt.entry - bt.entry) * sign  # > 0: live paid more than the model
    exit_worse = (bt.exit - lt.exit) * sign  # > 0: live received less than the model
    live_exit = infer_live_exit(lt, order)
    reasons = []
    if entry_worse > threshold:
        reasons.append(f"live entry {entry_worse} worse than model")
    elif entry_worse < -threshold:
        reasons.append(f"live entry {-entry_worse} better than model")
    if live_exit != m.bt.exit_reason.value and live_exit not in ("UNKNOWN",):
        reasons.append(f"different exit: live {live_exit} vs model {m.bt.exit_reason.value}")
    elif exit_worse > threshold:
        reasons.append(f"live exit {exit_worse} worse than model")
    elif exit_worse < -threshold:
        reasons.append(f"live exit {-exit_worse} better than model")
    if lt.lots != bt.lots:
        reasons.append(f"size differs: live {lt.lots} vs model {bt.lots} (equity path)")
    r_l, r_b = per_trade_return(lt), per_trade_return(bt)
    return {
        "side": lt.side.value,
        "opened_ts_ns": lt.opened_ts_ns,
        "open_time_diff_ms": (lt.opened_ts_ns - bt.opened_ts_ns) / 1e6,
        "entry_live": lt.entry,
        "entry_model": bt.entry,
        "exit_live": lt.exit,
        "exit_model": bt.exit,
        "exit_reason_live_inferred": live_exit,
        "exit_reason_model": m.bt.exit_reason.value,
        "return_live": None if r_l is None else float(r_l),
        "return_model": None if r_b is None else float(r_b),
        "explanation": "; ".join(reasons) or "consistent within tolerance",
    }


def explain_live_only(
    t: ClosedTrade, bt_orders: Sequence[OrderRecord], tol_ns: int
) -> dict[str, Any]:
    near = [
        o
        for o in bt_orders
        if o.side is t.side and abs(o.decision_ns - t.opened_ts_ns) <= 60 * NS + tol_ns
    ]
    if near:
        o = min(near, key=lambda o: abs(o.decision_ns - t.opened_ts_ns))
        why = (
            f"model sent a {o.order_type.value} {(o.decision_ns - t.opened_ts_ns) / 1e9:+.1f} s "
            f"away that ended {o.state.value} ({o.reason}); live filled"
        )
    else:
        why = (
            "no model order nearby: different signal state (warmup, equity/risk path) or a "
            "data difference (recorded ticks vs the live feed)"
        )
    return {"side": t.side.value, "opened_ts_ns": t.opened_ts_ns, "explanation": why}


def explain_bt_only(t: TradeRecord, live: LiveData, tol_ns: int) -> dict[str, Any]:
    ts = t.trade.opened_ts_ns
    near_orders = [
        o
        for o in live.orders
        if o.side is t.trade.side and abs(o.created_ts_ns - t.signal_ts_ns) <= 60 * NS + tol_ns
    ]
    near_events = [e for e in live.risk_events if abs(e.ts_ns - t.signal_ts_ns) <= 60 * NS]
    if near_orders:
        o = min(near_orders, key=lambda o: abs(o.created_ts_ns - t.signal_ts_ns))
        why = f"live sent a {o.order_type.value} that ended {o.state} (no fill)"
    elif near_events:
        kinds = sorted({e.kind.value for e in near_events})
        why = f"no live order; risk events within 60 s: {', '.join(kinds)}"
    else:
        why = (
            "no live order and no risk event: Sharpe gate closed (shadow signal), engine "
            "down/disconnected, or a signal-state difference"
        )
    return {
        "side": t.trade.side.value,
        "opened_ts_ns": ts,
        "model_exit_reason": t.exit_reason.value,
        "explanation": why,
    }


# ---------------------------------------------------------------------------- report


def build_report(
    *,
    live: LiveData,
    bt: BacktestResult | None,
    ticks: TickArrays | None,
    settings: BacktestSettings,
    start_ns: int,
    end_ns: int,
    strategy_id: str,
    data_source: str,
    match_tolerance_s: float = 5.0,
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    tol = int(match_tolerance_s * NS)
    exec_rows = execution_rows(live, ticks)
    report: dict[str, Any] = {
        "kind": "live_vs_backtest",
        "strategy_id": strategy_id,
        "range_ns": [start_ns, end_ns],
        "data_source": data_source,
        "notes": [*live.notes, *notes],
        "live": {
            **trade_stats(live.trades),
            "orders": len(live.orders),
            "fill_rate_by_type": live_fill_rate(live),
            "equity_at_start": None if live.equity_at_start is None else str(live.equity_at_start),
            "risk_events": len(live.risk_events),
        },
        "spread": spread_stats(ticks),
        "slippage": slippage_summary(exec_rows, settings),
        "latency": latency_summary(live, ticks, settings),
        "executions": exec_rows,
    }
    if bt is None:
        report["backtest"] = None
        report["trades"] = None
        return report
    bt_trades = [t for t in bt.trades if t.trade.opened_ts_ns >= start_ns]
    bt_closed = [t.trade for t in bt_trades]
    report["backtest"] = {
        **trade_stats(bt_closed),
        "sharpe_per_trade_gate_check": gate_sharpe(gate_returns(bt_trades)),
        "orders": len(bt.orders),
        "fill_rate_by_type": bt_fill_rate(bt),
        "killed": bt.killed,
        "kill_reason": bt.kill_reason,
    }
    matches, live_only, bt_only = match_trades(live.trades, bt_trades, tol)
    threshold = settings.slippage_points
    report["trades"] = {
        "match_tolerance_s": match_tolerance_s,
        "matched": [
            explain_match(m, _order_for(m.live, live.orders, tol), threshold) for m in matches
        ],
        "live_only": [explain_live_only(t, bt.orders, tol) for t in live_only],
        "backtest_only": [explain_bt_only(t, live, tol) for t in bt_only],
        "match_rate_live": (len(matches) / len(live.trades)) if live.trades else None,
    }
    return report


def _f(x: Any, nd: int = 3) -> str:
    if x is None:
        return "n/a"
    if isinstance(x, float):
        return f"{x:.{nd}f}"
    return str(x)


def render_markdown(r: dict[str, Any]) -> str:
    lv, bt = r["live"], r.get("backtest")
    lines = [
        f"# Live vs backtest: {r['strategy_id']}",
        "",
        f"Range (UTC ns): {r['range_ns'][0]} .. {r['range_ns'][1]}  |  data: {r['data_source']}",
        "",
    ]
    if r["notes"]:
        lines += ["Notes:", *[f"- {n}" for n in r["notes"]], ""]
    lines += [
        "| metric (after costs) | live | backtest |",
        "|---|---|---|",
        f"| trades | {lv['n_trades']} | {_f((bt or {}).get('n_trades'))} |",
        f"| per-trade gate Sharpe | {_f(lv['sharpe_per_trade_gate'])} | "
        f"{_f((bt or {}).get('sharpe_per_trade_gate'))} |",
        f"| win rate | {_f(lv['win_rate'])} | {_f((bt or {}).get('win_rate'))} |",
        f"| net P&L USD | {lv['net_pnl_usd']} | {_f((bt or {}).get('net_pnl_usd'))} |",
        f"| LIMIT fill rate | {_f((lv['fill_rate_by_type'].get('LIMIT') or {}).get('fill_rate'))} "
        f"| {_f(((bt or {}).get('fill_rate_by_type') or {}).get('LIMIT', {}).get('fill_rate'))} |",
        "",
    ]
    sl, la, sp = r["slippage"], r["latency"], r["spread"]
    mk = sl["market_adverse_vs_fill_quote_usd"] or {}
    lines += [
        f"Slippage (market fills vs fill-time quote, USD/oz): median {_f(mk.get('p50'))}, "
        f"p90 {_f(mk.get('p90'))}, n {_f(mk.get('n'), 0)}; model {sl['model_slippage_points']}",
        f"Latency: model-comparable estimate {_f(la['model_comparable_estimate_ms'], 1)} ms "
        f"vs model {la['model_latency_ms']} ms ({la['estimate_definition']})",
        f"Spread (USD): {sp['n_ticks']} ticks; "
        + (
            "median {}, p75 {}, p90 {}".format(
                _f(sp["usd"]["p50"]), _f(sp["usd"]["p75"]), _f(sp["usd"]["p90"])
            )
            if sp["usd"]
            else "no ticks"
        ),
        "",
    ]
    tr = r.get("trades")
    if tr:
        lines += [
            f"Matched {len(tr['matched'])}, live-only {len(tr['live_only'])}, "
            f"backtest-only {len(tr['backtest_only'])} (tolerance {tr['match_tolerance_s']} s)",
            "",
            "| opened (ns) | side | live exit | model exit | explanation |",
            "|---|---|---|---|---|",
        ]
        for m in tr["matched"]:
            lines.append(
                f"| {m['opened_ts_ns']} | {m['side']} | {m['exit_reason_live_inferred']} | "
                f"{m['exit_reason_model']} | {m['explanation']} |"
            )
        for kind in ("live_only", "backtest_only"):
            for u in tr[kind]:
                lines.append(
                    f"| {u['opened_ts_ns']} | {u['side']} | {kind} | | {u['explanation']} |"
                )
    else:
        lines.append("Backtest re-run: not available (see notes).")
    return "\n".join(lines) + "\n"


def to_json(r: dict[str, Any]) -> str:
    def default(o: Any) -> Any:
        if isinstance(o, Decimal):
            return str(o)
        raise TypeError(type(o).__name__)

    return json.dumps(r, indent=2, default=default) + "\n"


def median_spread(r: dict[str, Any]) -> float | None:
    usd = r["spread"]["usd"]
    return None if usd is None else float(usd["p50"])


__all__ = [
    "LiveData",
    "LiveFill",
    "LiveOrder",
    "build_report",
    "load_live",
    "match_trades",
    "median_spread",
    "quote_at",
    "render_markdown",
    "to_json",
]
