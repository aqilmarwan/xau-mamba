"""Records produced by a backtest run (owner: quant-research).

All money is ``Decimal`` USD. "Pre-cost" quantities are mid-to-mid and appear only next to
their after-cost counterparts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID

from backtest.fills import ExitReason
from engine.contracts import ClosedTrade, OrderState, OrderType, RiskEvent, Side


@dataclass(frozen=True, slots=True)
class TradeRecord:
    trade: ClosedTrade  # pnl_gross includes spread+slippage; costs = commission (+ swap, 0)
    exit_reason: ExitReason
    order_type: OrderType
    signal_ts_ns: int
    commission: Decimal  # both sides
    spread_cost: Decimal  # half-spread at entry fill + half-spread at exit fill, USD
    slippage_cost: Decimal  # explicit slippage on market-type fills, USD
    pnl_pre_cost: Decimal  # mid-to-mid at the fill ticks: PRE-COST, label it as such
    equity_before: Decimal  # account equity at entry, before this position
    initial_risk: Decimal  # |entry - SL| x size + round-trip commission, USD
    mae: Decimal  # worst unrealized P&L while open minus opening commission (<= 0), USD

    @property
    def ret_net(self) -> Decimal:
        """After-cost return on equity at entry."""
        return self.trade.pnl_net / self.equity_before

    @property
    def mae_ret(self) -> Decimal:
        return self.mae / self.equity_before

    @property
    def hold_ns(self) -> int:
        return self.trade.closed_ts_ns - self.trade.opened_ts_ns


@dataclass(slots=True)
class OrderRecord:
    order_id: int
    client_order_id: UUID
    strategy_id: str
    side: Side
    order_type: OrderType
    lots: Decimal
    limit_price: Decimal | None
    sl: Decimal
    tp: Decimal
    decision_ns: int
    arrival_ns: int
    expiry_ns: int | None
    ref_price: Decimal
    state: OrderState = OrderState.SENT
    reason: str | None = None
    fill_price: Decimal | None = None
    fill_ts_ns: int | None = None
    position_id: int | None = None
    cancel_at_ns: int | None = None


@dataclass(frozen=True, slots=True)
class EquitySample:
    ts_ns: int
    balance: Decimal
    equity: Decimal
    margin_used: Decimal
    open_positions: int


@dataclass(frozen=True, slots=True)
class DayRecord:
    day_ns: int  # trading-day start (engine.risk.filters.trading_day_start_ns)
    start_equity: Decimal
    end_equity: Decimal
    n_trades: int  # trades closed during the day
    trading: bool  # False for warmup-only days (before trade_start_ns)


@dataclass(slots=True)
class DecisionStats:
    signals: int = 0
    approved: int = 0
    rejected: int = 0
    reject_reasons: dict[str, int] = field(default_factory=dict)  # failed check name -> count
    shadow_signals: int = 0  # signals during warmup or after a kill (not evaluated)


@dataclass(frozen=True, slots=True)
class BacktestResult:
    strategy_id: str
    initial_capital: Decimal
    final_balance: Decimal
    final_equity: Decimal
    first_ts_ns: int
    last_ts_ns: int
    trade_start_ns: int
    n_ticks: int
    trades: list[TradeRecord]
    orders: list[OrderRecord]
    equity: list[EquitySample]
    days: list[DayRecord]
    risk_events: list[RiskEvent]
    decisions: DecisionStats
    max_drawdown_pct: Decimal  # mark-to-market, every tick, from running peak equity
    max_drawdown_usd: Decimal
    killed: bool
    kill_reason: str | None
    kill_ts_ns: int | None
    entries_blocked_actions: int
