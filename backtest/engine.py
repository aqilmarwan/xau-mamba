"""Event-driven tick replay (owner: quant-research).

Runs a ``Strategy`` and a ``RiskEngine`` (the same protocol objects the live engine uses)
against recorded or synthetic ticks, through ``SimBroker`` with costs and latency.

Per tick, in order:
1. The broker processes the tick at server time (fills, SL/TP, expiries, stop-out).
2. Trading-day rollover (``day_start_equity``), peak equity and mark-to-market drawdown.
3. ``RiskEngine.check_limits`` (every tick while positions are open, and whenever something
   changed); its actions are sent to the broker with the same latency as orders.
4. Bars closed by this tick are passed to ``Strategy.on_bar``, then the tick to
   ``Strategy.on_tick``. Each signal goes through ``RiskEngine.evaluate``; approved ones become
   ``OrderIntent``s that reach the broker ``latency_ms`` after this tick's server timestamp,
   so they can only ever fill on later ticks.

Nothing reads the wall clock or unseeded randomness: same data + settings + seed -> identical
results. ``now_ns`` given to the risk engine is the tick's local receive time, as live.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from decimal import Decimal

from backtest.broker_sim import SimBroker
from backtest.cost_model import CostModel, LatencyModel, MarginModel
from backtest.fills import ExitReason
from backtest.records import (
    BacktestResult,
    DayRecord,
    DecisionStats,
    EquitySample,
)
from backtest.settings import BacktestSettings
from engine.contracts import (
    AccountState,
    ClosedTrade,
    MarketState,
    OrderIntent,
    RiskActionKind,
    RiskEngine,
    RiskEvent,
    Signal,
    Strategy,
    SymbolSpec,
    Tick,
)
from engine.market_data.bars import BarBuilder
from engine.risk.filters import next_trading_day_start_ns, trading_day_start_ns

_ORDER_NS = uuid.UUID("6f1d8a52-6c43-4c55-9a3e-2b8f0f0e7a11")


class Backtester:
    def __init__(
        self,
        strategy: Strategy,
        risk: RiskEngine,
        spec: SymbolSpec,
        settings: BacktestSettings,
        *,
        trade_start_ns: int | None = None,
    ) -> None:
        if not isinstance(strategy, Strategy):
            raise TypeError("strategy does not satisfy engine.contracts.Strategy")
        if not isinstance(risk, RiskEngine):
            raise TypeError("risk does not satisfy engine.contracts.RiskEngine")
        self.strategy = strategy
        self.risk = risk
        self.spec = spec
        self.s = settings
        self.trade_start_ns = trade_start_ns
        self.cost = CostModel.from_spec(
            spec,
            slippage_points=settings.slippage_points,
            commission_rounding=settings.commission_rounding,
            frictionless=settings.frictionless,
        )
        self.margin = MarginModel.from_spec(spec)
        self.latency = LatencyModel(settings.latency_ms, settings.latency_jitter_ms, settings.seed)
        self.broker = SimBroker(spec, self.cost, self.margin, settings)
        self.bars = BarBuilder(settings.timeframes)

        cap = settings.initial_capital
        self._day_key: int | None = None
        self._next_day_ns = -1  # cache: the day key can only change at or after this time
        self._day_start_equity = cap
        self._day_trades_from = 0
        self._peak = cap
        self._max_dd_pct = Decimal(0)
        self._max_dd_usd = Decimal(0)
        self._days: list[DayRecord] = []
        self._equity: list[EquitySample] = []
        self._last_sample_ns = -1
        self._risk_events: list[RiskEvent] = []
        self._stats = DecisionStats()
        self._killed = False
        self._kill_reason: str | None = None
        self._kill_ts: int | None = None
        self._blocks = 0
        self._n_orders = 0

    # ------------------------------------------------------------------ helpers

    def _account(self, tick: Tick, equity: Decimal) -> AccountState:
        used = self.broker.margin_used
        lvl = None if used <= 0 else (equity / used * 100).quantize(Decimal("0.01"))
        return AccountState(
            ts_ns=tick.ts_ns,
            balance=self.broker.balance,
            equity=equity,
            margin_used=used,
            free_margin=equity - used,
            margin_level_pct=lvl,
            start_capital=self.s.initial_capital,
            day_start_equity=self._day_start_equity,
            peak_equity=self._peak,
        )

    @staticmethod
    def _market(tick: Tick) -> MarketState:
        return MarketState(last_tick=tick, spread=tick.spread, stale=False, connected=True)

    def _closed_today(self) -> list[ClosedTrade]:
        return [r.trade for r in self.broker.trades[self._day_trades_from :]]

    def _sample(self, tick: Tick, equity: Decimal) -> None:
        self._equity.append(
            EquitySample(
                ts_ns=tick.ts_ns,
                balance=self.broker.balance,
                equity=equity,
                margin_used=self.broker.margin_used,
                open_positions=len(self.broker.positions),
            )
        )
        self._last_sample_ns = tick.ts_ns

    def _kill(self, tick: Tick, reason: str) -> None:
        if not self._killed:
            self._killed = True
            self._kill_reason = reason
            self._kill_ts = tick.ts_ns
        arrival = self.latency.arrival_ns(tick.ts_ns)
        self.broker.request_cancel_all(arrival)
        self.broker.request_close_all(arrival, ExitReason.KILL)

    def _apply_limits(self, tick: Tick, equity: Decimal) -> None:
        account = self._account(tick, equity)
        events, actions = self.risk.check_limits(
            account,
            self._closed_today(),
            self.broker.position_models(tick),
            self._market(tick),
            tick.recv_ts_ns,
            working_orders=self.broker.working_order_models(),
        )
        self._risk_events.extend(events)
        for a in actions:
            if a.kind is RiskActionKind.KILL:
                self._kill(tick, a.reason)
            elif a.kind is RiskActionKind.CLOSE_ALL:
                self.broker.request_close_all(
                    self.latency.arrival_ns(tick.ts_ns), ExitReason.RISK_CLOSE
                )
            elif a.kind is RiskActionKind.CLOSE_POSITION:
                assert a.position_id is not None
                self.broker.request_close(
                    a.position_id, self.latency.arrival_ns(tick.ts_ns), ExitReason.RISK_CLOSE
                )
            elif a.kind is RiskActionKind.CANCEL_ALL:
                self.broker.request_cancel_all(self.latency.arrival_ns(tick.ts_ns))
            elif a.kind is RiskActionKind.BLOCK_ENTRIES:
                # Advisory: evaluate() itself refuses entries while blocked. Counted per tick
                # (actions are level-triggered, ADR-011).
                self._blocks += 1

    def _handle_signal(self, sig: Signal | None, tick: Tick, trading: bool) -> None:
        if sig is None:
            return
        if sig.strategy_id != self.strategy.strategy_id:
            raise ValueError(f"signal strategy_id {sig.strategy_id!r} != strategy's")
        if not trading:
            self._stats.shadow_signals += 1
            return
        self._stats.signals += 1
        equity = self.broker.equity(tick)
        ref = self.cost.executable_price(tick, sig.side)
        decision = self.risk.evaluate(
            sig,
            self._account(tick, equity),
            self.broker.position_models(tick),
            self.spec,
            self._market(tick),
            self.margin.margin(self.spec.min_lots, ref),
            tick.recv_ts_ns,
            working_orders=self.broker.working_order_models(),
        )
        if not decision.approved:
            self._stats.rejected += 1
            # Count by failed check name (reasons are free text with numbers in them).
            failed = [name for name, ok in decision.checks.items() if not ok]
            for r in failed or ["unspecified"]:
                self._stats.reject_reasons[r] = self._stats.reject_reasons.get(r, 0) + 1
            return
        self._stats.approved += 1
        self._n_orders += 1
        intent = OrderIntent(
            client_order_id=uuid.uuid5(_ORDER_NS, f"{self.s.seed}:{self._n_orders}"),
            signal=sig,
            side=sig.side,
            order_type=sig.order_type,
            lots=decision.lots,
            limit_price=sig.limit_price,
            sl=decision.sl,
            tp=decision.tp,
            ttl_ms=sig.ttl_ms,
            label=sig.strategy_id,
        )
        self.broker.submit(
            intent,
            decision_ns=tick.ts_ns,
            arrival_ns=self.latency.arrival_ns(tick.ts_ns),
            ref_price=ref,
        )

    # ------------------------------------------------------------------ main loop

    def run(self, ticks: Iterable[Tick]) -> BacktestResult:
        broker = self.broker
        first_ts: int | None = None
        last: Tick | None = None
        n = 0
        sample_ns = self.s.equity_sample_s * 1_000_000_000
        trade_start = self.trade_start_ns
        prev_equity = self.s.initial_capital
        prev_ts = -1
        for tick in ticks:
            if last is not None and tick.ts_ns < last.ts_ns:
                raise ValueError("ticks must be in non-decreasing ts_ns order")
            n += 1
            if first_ts is None:
                first_ts = tick.ts_ns
            n_trades_before = len(broker.trades)
            events = broker.on_tick(tick)
            equity = broker.equity(tick)

            # Same boundary and clock as the risk engine (daily lock, closed_trades_today):
            # the reopen after the daily break, evaluated at now_ns = local receive time.
            now = tick.recv_ts_ns
            if now >= self._next_day_ns or now < (self._day_key or 0):
                day = trading_day_start_ns(self.spec.schedule, now)
                self._next_day_ns = next_trading_day_start_ns(self.spec.schedule, now)
            else:
                day = self._day_key if self._day_key is not None else -1
            new_day = day != self._day_key
            if new_day:
                self._close_day(prev_equity, prev_ts)
                self._day_key = day
                self._day_start_equity = equity
                self._day_trades_from = n_trades_before

            if equity > self._peak:
                self._peak = equity
            dd = self._peak - equity
            if dd > self._max_dd_usd:
                self._max_dd_usd = dd
            if self._peak > 0 and dd / self._peak > self._max_dd_pct:
                self._max_dd_pct = dd / self._peak

            # ADR-011: limits are evaluated on every tick update, hence also before any
            # evaluate() on this tick. Actions are level-triggered; executors are idempotent.
            self._apply_limits(tick, equity)
            if self._killed and (broker.positions or broker.has_working_orders):
                # Anything that slipped through (e.g. a STOP entry triggered pre-kill) is
                # flattened too; requests are idempotent.
                self._kill(tick, self._kill_reason or "kill")

            trading = not self._killed and (trade_start is None or tick.ts_ns >= trade_start)
            for bar in self.bars.update(tick):
                self._handle_signal(self.strategy.on_bar(bar), tick, trading)
            self._handle_signal(self.strategy.on_tick(tick), tick, trading)

            if (
                last is None
                or events
                or new_day
                or (broker.positions and tick.ts_ns - self._last_sample_ns >= sample_ns)
            ):
                self._sample(tick, equity)
            last = tick
            prev_equity = equity
            prev_ts = tick.ts_ns
            if self._killed and not broker.positions and not broker.has_working_orders:
                break

        if last is None or first_ts is None:
            raise ValueError("no ticks")
        broker.finish(last)
        final_equity = broker.balance
        self._close_day(final_equity, last.ts_ns)
        self._sample(last, final_equity)
        return BacktestResult(
            strategy_id=self.strategy.strategy_id,
            initial_capital=self.s.initial_capital,
            final_balance=broker.balance,
            final_equity=final_equity,
            first_ts_ns=first_ts,
            last_ts_ns=last.ts_ns,
            trade_start_ns=trade_start if trade_start is not None else first_ts,
            n_ticks=n,
            trades=list(broker.trades),
            orders=list(broker.orders),
            equity=self._equity,
            days=self._days,
            risk_events=self._risk_events,
            decisions=self._stats,
            max_drawdown_pct=self._max_dd_pct,
            max_drawdown_usd=self._max_dd_usd,
            killed=self._killed,
            kill_reason=self._kill_reason,
            kill_ts_ns=self._kill_ts,
            entries_blocked_actions=self._blocks,
        )

    def _close_day(self, end_equity: Decimal, last_ts_ns: int) -> None:
        if self._day_key is None:
            return
        n_closed = len(self.broker.trades) - self._day_trades_from
        trading = self.trade_start_ns is None or last_ts_ns >= self.trade_start_ns
        self._days.append(
            DayRecord(self._day_key, self._day_start_equity, end_equity, n_closed, trading)
        )


def run_backtest(
    ticks: Iterable[Tick],
    strategy: Strategy,
    risk: RiskEngine,
    spec: SymbolSpec,
    settings: BacktestSettings,
    *,
    trade_start_ns: int | None = None,
) -> BacktestResult:
    """Convenience wrapper: one fresh ``Backtester`` per run."""
    return Backtester(strategy, risk, spec, settings, trade_start_ns=trade_start_ns).run(ticks)
