"""Backtest metrics, all AFTER costs (owner: quant-research).

Definitions (also written into ``metrics.json`` under ``definitions``):
- ``pnl_net`` = gross (spread and slippage inside the prices) minus commission.
- ``sharpe_per_trade_gate`` (PRIMARY): the Sharpe gate's statistic (risk findings A17), computed
  with ``engine.gate.sharpe_gate.per_trade_return`` / ``rolling_sharpe`` so the numbers are
  identical: ``r = pnl_net / (lots x entry)`` (per unit of notional), mean / sample std,
  per trade, NOT annualised, over all trades. ``gate.sharpe_threshold`` is on this basis.
- ``sharpe_per_trade_equity``: same ratio on ``pnl_net / equity_at_entry``, the
  compounding unit that the Monte Carlo replays. NOT annualised.
- ``gate``: the gate replayed over the trade sequence. Before each trade k it looks at the
  previous ``window_trades`` trades and asks whether the gate would be open (n >= min_trades
  and Sharpe >= threshold). It assumes every trade was executed, i.e. no shadow feedback.
- ``sharpe_daily_annualised`` = mean(d) / std(d, ddof=1) * sqrt(252), where d are daily
  after-cost equity returns over trading days (broker sessions present in the data,
  including days without trades).
- Sortino uses downside deviation sqrt(mean(min(x, 0)^2)) over all observations, target 0.
- ``max_drawdown_pct`` is mark-to-market at every tick from the running peak equity.
- ``costs_pct_of_pre_cost_pnl`` = (pre-cost P&L - after-cost P&L) / pre-cost P&L, where
  pre-cost P&L is mid-to-mid at the actual fill ticks. Pre-cost numbers are reported ONLY
  next to the after-cost ones and are labelled ``pre_cost``.
- ``fill_rate`` = filled entry orders / entry orders sent to the broker.
"""

from __future__ import annotations

import math
from collections import Counter
from decimal import Decimal
from statistics import fmean, median, stdev
from typing import Any

from backtest.records import BacktestResult, TradeRecord
from engine.config import GateConfig
from engine.contracts import OrderState, OrderType
from engine.gate.sharpe_gate import per_trade_return, rolling_sharpe

TRADING_DAYS_PER_YEAR = 252
NS = 1_000_000_000

DEFINITIONS = {
    "sharpe_per_trade_gate": (
        "PRIMARY. Sharpe gate statistic (risk findings A17) over all trades: r = pnl_net / "
        "(lots x entry), mean / sample std, per trade, not annualised; computed with "
        "engine.gate.sharpe_gate"
    ),
    "sharpe_per_trade_equity": (
        "mean / sample std of pnl_net / equity at entry (the Monte Carlo compounding unit); "
        "per trade, not annualised"
    ),
    "gate": (
        "Sharpe gate replayed over the trade sequence (all trades assumed executed): before "
        "trade k, open iff the last window_trades trades number >= min_trades and their "
        "Sharpe >= threshold"
    ),
    "sharpe_daily_annualised": (
        "mean/std(ddof=1) of daily after-cost equity returns over trading days in the "
        "window (days without trades included) x sqrt(252)"
    ),
    "sortino": "mean / sqrt(mean(min(x,0)^2)), target 0, same units as the matching Sharpe",
    "max_drawdown_pct": "mark-to-market every tick, from running peak equity",
    "costs_pct_of_pre_cost_pnl": (
        "(pre-cost P&L - after-cost P&L) / pre-cost P&L; pre-cost = mid-to-mid at fill ticks"
    ),
    "fill_rate": "filled entry orders / entry orders sent",
    "pre_cost": "PRE-COST values, shown only for comparison with the after-cost ones",
}


def sharpe(xs: list[float]) -> float | None:
    if len(xs) < 2:
        return None
    sd = stdev(xs)
    if sd == 0 or not math.isfinite(sd):
        return None
    return fmean(xs) / sd


def sortino(xs: list[float]) -> float | None:
    if len(xs) < 2:
        return None
    dd = math.sqrt(fmean([min(x, 0.0) ** 2 for x in xs]))
    if dd == 0:
        return None
    return fmean(xs) / dd


def _money(x: Decimal) -> str:
    return str(x.quantize(Decimal("0.01")))


def _ratio(x: Decimal | float | None) -> float | None:
    return None if x is None else float(x)


def daily_returns(res: BacktestResult) -> list[float]:
    return [
        float(d.end_equity / d.start_equity - 1)
        for d in res.days
        if d.trading and d.start_equity > 0
    ]


def gate_returns(trades: list[TradeRecord]) -> list[Decimal]:
    """After-cost per-trade returns on the Sharpe gate's basis (``engine.gate``)."""
    out = [per_trade_return(t.trade) for t in trades]
    return [r for r in out if r is not None]


def gate_sharpe(returns: list[Decimal]) -> float | None:
    s = rolling_sharpe(returns)
    return None if s is None else float(s)


def gate_replay(trades: list[TradeRecord], cfg: GateConfig) -> dict[str, Any]:
    rets = gate_returns(trades)
    open_before: list[bool] = []
    for k in range(len(rets)):
        window = rets[max(0, k - cfg.window_trades) : k]
        s = rolling_sharpe(window)
        open_before.append(
            len(window) >= cfg.min_trades and s is not None and s >= cfg.sharpe_threshold
        )
    last = rets[-cfg.window_trades :]
    s_last = rolling_sharpe(last)
    gated_pnl = sum(
        (t.trade.pnl_net for t, ok in zip(trades, open_before, strict=False) if ok), Decimal(0)
    )
    return {
        "threshold": float(cfg.sharpe_threshold),
        "min_trades": cfg.min_trades,
        "window_trades": cfg.window_trades,
        "final_rolling_sharpe": None if s_last is None else float(s_last),
        "final_window_n": len(last),
        "open_at_end": len(last) >= cfg.min_trades
        and s_last is not None
        and s_last >= cfg.sharpe_threshold,
        "fraction_of_trades_gate_open": (sum(open_before) / len(open_before))
        if open_before
        else None,
        "net_pnl_usd_of_gate_open_trades": _money(gated_pnl),
    }


def _trade_block(trades: list[TradeRecord]) -> dict[str, Any]:
    n = len(trades)
    if n == 0:
        return {"n_trades": 0}
    rets = [float(t.ret_net) for t in trades]
    g_rets = gate_returns(trades)
    pnl = [t.trade.pnl_net for t in trades]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p <= 0]
    r_mult = [float(t.trade.pnl_net / t.initial_risk) for t in trades if t.initial_risk > 0]
    holds = [t.hold_ns / NS for t in trades]
    gross_win = sum(wins, Decimal(0))
    gross_loss = -sum(losses, Decimal(0))
    return {
        "n_trades": n,
        "win_rate": len(wins) / n,
        "expectancy_usd": _money(sum(pnl, Decimal(0)) / n),
        "expectancy_return_equity": fmean(rets),
        "expectancy_r": fmean(r_mult) if r_mult else None,
        "avg_win_usd": _money(gross_win / len(wins)) if wins else None,
        "avg_loss_usd": _money(-gross_loss / len(losses)) if losses else None,
        "profit_factor": float(gross_win / gross_loss) if gross_loss > 0 else None,
        "sharpe_per_trade_gate": gate_sharpe(g_rets),
        "sortino_per_trade_gate": sortino([float(r) for r in g_rets]),
        "sharpe_per_trade_equity": sharpe(rets),
        "sortino_per_trade_equity": sortino(rets),
        "avg_hold_s": fmean(holds),
        "median_hold_s": median(holds),
    }


def compute_metrics(res: BacktestResult, gate: GateConfig | None = None) -> dict[str, Any]:
    """All metrics for one run. ``gate`` (``RiskConfig.gate``) adds the gate replay."""
    trades = res.trades
    after = _trade_block(trades)
    daily = daily_returns(res)
    n_days = len(daily)
    sd = sharpe(daily)
    so = sortino(daily)
    ann = math.sqrt(TRADING_DAYS_PER_YEAR)

    pre_total = sum((t.pnl_pre_cost for t in trades), Decimal(0))
    net_total = sum((t.trade.pnl_net for t in trades), Decimal(0))
    commission = sum((t.commission for t in trades), Decimal(0))
    spread = sum((t.spread_cost for t in trades), Decimal(0))
    slippage = sum((t.slippage_cost for t in trades), Decimal(0))
    total_cost = pre_total - net_total
    pre_rets = [t.pnl_pre_cost / (t.trade.lots * t.trade.entry) for t in trades]

    entries = res.orders
    # Orders still in flight when the data ended, or refused locally by the gateway (never
    # sent), say nothing about fill probability.
    not_sent = {"end_of_data", "refused_locally_sltp_wrong_side"}
    sent = [o for o in entries if o.reason not in not_sent]
    filled = [o for o in entries if o.state is OrderState.FILLED]
    by_type: dict[str, dict[str, Any]] = {}
    for ot in OrderType:
        s_t = [o for o in sent if o.order_type is ot]
        if s_t:
            f_t = [o for o in s_t if o.state is OrderState.FILLED]
            by_type[ot.value] = {
                "sent": len(s_t),
                "filled": len(f_t),
                "fill_rate": len(f_t) / len(s_t),
            }

    out: dict[str, Any] = {
        "definitions": DEFINITIONS,
        "after_costs": {
            **after,
            "net_pnl_usd": _money(net_total),
            "total_return_pct": float((res.final_equity / res.initial_capital - 1) * 100),
            "final_equity_usd": _money(res.final_equity),
            "max_drawdown_pct": float(res.max_drawdown_pct * 100),
            "max_drawdown_usd": _money(res.max_drawdown_usd),
            "sharpe_daily_annualised": None if sd is None else sd * ann,
            "sortino_daily_annualised": None if so is None else so * ann,
            "n_trading_days": n_days,
            "trades_per_day": (len(trades) / n_days) if n_days else None,
        },
        "costs": {
            "commission_usd": _money(commission),
            "spread_usd": _money(spread),
            "slippage_usd": _money(slippage),
            "total_execution_and_commission_usd": _money(total_cost),
            "costs_pct_of_pre_cost_pnl": (
                float(total_cost / pre_total * 100) if pre_total > 0 else None
            ),
            "avg_cost_per_trade_usd": _money(total_cost / len(trades)) if trades else None,
        },
        "pre_cost": {
            "label": "PRE-COST (mid-to-mid at fill ticks); for comparison only",
            "net_pnl_usd": _money(pre_total),
            "sharpe_per_trade_gate": gate_sharpe(pre_rets),
        },
        "execution": {
            "orders_sent": len(sent),
            "orders_filled": len(filled),
            "fill_rate": (len(filled) / len(sent)) if sent else None,
            "by_type": by_type,
            "order_outcomes": dict(sorted(Counter(o.reason or "" for o in sent).items())),
            "exit_reasons": dict(sorted(Counter(t.exit_reason.value for t in trades).items())),
        },
        "decisions": {
            "signals": res.decisions.signals,
            "approved": res.decisions.approved,
            "rejected": res.decisions.rejected,
            "reject_reasons": dict(sorted(res.decisions.reject_reasons.items())),
            "shadow_signals": res.decisions.shadow_signals,
        },
        "risk": {
            "killed": res.killed,
            "kill_reason": res.kill_reason,
            "kill_ts_ns": res.kill_ts_ns,
            "events": dict(sorted(Counter(e.kind.value for e in res.risk_events).items())),
            "block_entries_actions": res.entries_blocked_actions,
        },
        "data": {
            "n_ticks": res.n_ticks,
            "first_ts_ns": res.first_ts_ns,
            "last_ts_ns": res.last_ts_ns,
            "trade_start_ns": res.trade_start_ns,
        },
    }
    if gate is not None:
        out["gate"] = gate_replay(trades, gate)
    return out
