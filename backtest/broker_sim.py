"""Simulated broker for tick replay (owner: quant-research).

Models what the broker does on its side of the wire, at server time (tick ``ts_ns``):
order arrival after latency, conservative fills (``backtest.fills``), server-side SL/TP,
TTL expiry, margin checks at fill, and the broker's Smart Stop Out. The account is treated as
HEDGED (positions are independent; margin is the sum over positions, which is conservative).
Fills are all-or-nothing: recorded ticks carry no size, so partial fills are not modelled.

Processing order on each tick (all at the tick's server time):
1. Fills deferred from the previous tick (triggered SL/TP and STOP entries) use this tick as
   the "next tick".
2. Close requests (risk engine / kill switch) whose arrival time has passed fill at market.
3. Cancels that have arrived; entry orders arriving now (MARKET fills; LIMIT/STOP rest unless
   already marketable); resting orders expire or fill.
4. SL/TP of positions opened on an EARLIER tick are checked (never on their fill tick).
5. Smart Stop Out if the margin level is below ``broker_stop_out_pct``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal

from backtest.cost_model import CostModel, MarginModel
from backtest.fills import (
    ExitReason,
    limit_is_marketable,
    limit_trades_through,
    protective_trigger,
    stop_fill_price,
    stop_triggered,
)
from backtest.records import OrderRecord, TradeRecord
from backtest.settings import BacktestSettings, MarketableLimitRule, MarketSlTpMode, TpFillRule
from engine.contracts import (
    ClosedTrade,
    OrderIntent,
    OrderState,
    OrderType,
    Position,
    Side,
    SymbolSpec,
    Tick,
    WorkingOrder,
)
from engine.strategies.base import price_step


@dataclass(slots=True)
class _PendingExit:
    reason: ExitReason
    level: Decimal
    trigger_px: Decimal
    slip: bool


@dataclass(slots=True)
class _Pos:
    position_id: int
    side: Side
    lots: Decimal
    entry: Decimal
    sl: Decimal
    tp: Decimal
    opened_ns: int
    opened_tick: int
    strategy_id: str
    margin: Decimal
    entry_mid: Decimal
    entry_spread: Decimal
    entry_slip: Decimal
    commission_open: Decimal
    equity_before: Decimal
    order_type: OrderType
    signal_ts_ns: int
    worst_unrealized: Decimal
    pending_exit: _PendingExit | None = None
    close_at_ns: int | None = None
    close_reason: ExitReason | None = None


def _sltp_straddles(side: Side, sl: Decimal, tp: Decimal, ref: Decimal) -> bool:
    """True if SL and TP sit on the correct sides of ``ref`` for an entry on ``side``."""
    if side is Side.BUY:
        return sl < ref < tp
    return tp < ref < sl


class SimBroker:
    def __init__(
        self,
        spec: SymbolSpec,
        cost: CostModel,
        margin: MarginModel,
        settings: BacktestSettings,
    ) -> None:
        self._spec = spec
        self._cost = cost
        self._margin = margin
        self._s = settings
        self._step = price_step(spec.digits)
        self._through = settings.limit_through_points or self._step
        self._cs = spec.contract_size
        self.balance = settings.initial_capital
        self.positions: dict[int, _Pos] = {}
        self.orders: list[OrderRecord] = []
        self.trades: list[TradeRecord] = []
        self._working: list[OrderRecord] = []
        self._stop_trig: dict[int, Decimal] = {}
        self._next_pid = 1
        self._tick_no = 0

    # ------------------------------------------------------------------ requests

    def submit(
        self, intent: OrderIntent, *, decision_ns: int, arrival_ns: int, ref_price: Decimal
    ) -> OrderRecord:
        expiry = (
            None
            if intent.order_type is OrderType.MARKET
            else decision_ns + intent.ttl_ms * 1_000_000
        )
        rec = OrderRecord(
            order_id=len(self.orders) + 1,
            client_order_id=intent.client_order_id,
            strategy_id=intent.signal.strategy_id,
            side=intent.side,
            order_type=intent.order_type,
            lots=intent.lots,
            limit_price=intent.limit_price,
            sl=intent.sl,
            tp=intent.tp,
            decision_ns=decision_ns,
            arrival_ns=arrival_ns,
            expiry_ns=expiry,
            ref_price=ref_price,
        )
        self.orders.append(rec)
        if intent.order_type is OrderType.MARKET and not _sltp_straddles(
            intent.side, intent.sl, intent.tp, ref_price
        ):
            # The gateway converts MARKET SL/TP to distances from the send-time quote and
            # refuses the order locally (never sent) when SL/TP is on the wrong side of it.
            rec.state = OrderState.REJECTED
            rec.reason = "refused_locally_sltp_wrong_side"
            return rec
        self._working.append(rec)
        return rec

    def request_close(self, position_id: int, arrival_ns: int, reason: ExitReason) -> bool:
        pos = self.positions.get(position_id)
        if pos is None or pos.close_at_ns is not None:
            return False
        pos.close_at_ns = arrival_ns
        pos.close_reason = reason
        return True

    def request_close_all(self, arrival_ns: int, reason: ExitReason) -> None:
        for pid in list(self.positions):
            self.request_close(pid, arrival_ns, reason)

    def request_cancel_all(self, arrival_ns: int) -> None:
        for o in self._working:
            if o.cancel_at_ns is None:
                o.cancel_at_ns = arrival_ns

    @property
    def has_working_orders(self) -> bool:
        return bool(self._working)

    @property
    def has_pending_closes(self) -> bool:
        return any(p.close_at_ns is not None for p in self.positions.values())

    # ------------------------------------------------------------------ account

    def unrealized(self, tick: Tick) -> Decimal:
        total = Decimal(0)
        for p in self.positions.values():
            total += self._cost.pnl(p.side, p.lots, p.entry, self._cost.mark_price(tick, p.side))
        return total

    def equity(self, tick: Tick) -> Decimal:
        return self.balance + self.unrealized(tick)

    @property
    def margin_used(self) -> Decimal:
        return sum((p.margin for p in self.positions.values()), Decimal(0))

    def side_notional(self, side: Side) -> Decimal:
        return sum(
            (p.lots * self._cs * p.entry for p in self.positions.values() if p.side is side),
            Decimal(0),
        )

    def margin_level_pct(self, tick: Tick) -> Decimal | None:
        used = self.margin_used
        if used <= 0:
            return None
        return (self.equity(tick) / used * 100).quantize(Decimal("0.01"))

    def position_models(self, tick: Tick) -> list[Position]:
        out = []
        for p in self.positions.values():
            upnl = self._cost.pnl(p.side, p.lots, p.entry, self._cost.mark_price(tick, p.side))
            out.append(
                Position(
                    position_id=p.position_id,
                    side=p.side,
                    lots=p.lots,
                    entry_price=p.entry,
                    sl=p.sl,
                    tp=p.tp,
                    unrealized_pnl=upnl,
                    opened_ts_ns=p.opened_ns,
                    strategy_id=p.strategy_id,
                )
            )
        return out

    def working_order_models(self) -> list[WorkingOrder]:
        """Entry orders not yet filled/cancelled, including ones still in flight (SENT), as
        the order manager would report them to the risk engine (ADR-011)."""
        return [
            WorkingOrder(
                broker_order_id=o.order_id,
                client_order_id=o.client_order_id,
                position_id=None,
                side=o.side,
                order_type=o.order_type,
                lots=o.lots,
                price=o.limit_price,
                sl=o.sl,
                tp=o.tp,
                state=o.state,
                ts_ns=o.decision_ns,
            )
            for o in self._working
        ]

    # ------------------------------------------------------------------ tick processing

    def on_tick(self, tick: Tick) -> int:
        """Process one tick on the broker side. Returns the number of fills and closes."""
        self._tick_no += 1
        t = tick.ts_ns
        cost = self._cost
        events = 0

        # 1. deferred fills: this tick is the "next tick"
        for pos in list(self.positions.values()):
            pe = pos.pending_exit
            if pe is None:
                continue
            close_side = pos.side.opposite
            px = stop_fill_price(
                close_side, pe.level, pe.trigger_px, cost.executable_price(tick, close_side)
            )
            self._close(pos, px, tick, pe.reason, slip=pe.slip)
            events += 1
        for o in list(self._working):
            trig = self._stop_trig.pop(o.order_id, None)
            if trig is None:
                continue
            assert o.limit_price is not None
            px = stop_fill_price(o.side, o.limit_price, trig, cost.executable_price(tick, o.side))
            events += self._fill_entry(o, px, tick, slip=True)

        # 2. close requests that have reached the broker
        for pos in list(self.positions.values()):
            if pos.close_at_ns is not None and pos.close_at_ns <= t:
                close_side = pos.side.opposite
                reason = pos.close_reason or ExitReason.RISK_CLOSE
                self._close(pos, cost.executable_price(tick, close_side), tick, reason, slip=True)
                events += 1

        # 3. cancels, arrivals, expiries and resting-order fills
        for o in list(self._working):
            if o.order_id in self._stop_trig:
                continue  # triggered STOP: fills on the next tick
            if o.cancel_at_ns is not None and o.cancel_at_ns <= t:
                self._finish_order(o, OrderState.CANCELLED, "cancelled")
                continue
            if o.state is OrderState.SENT:
                if o.arrival_ns > t:
                    continue
                events += self._on_arrival(o, tick)
                continue
            if o.expiry_ns is not None and t >= o.expiry_ns:
                self._finish_order(o, OrderState.EXPIRED, "ttl")
                continue
            assert o.limit_price is not None
            exe = cost.executable_price(tick, o.side)
            if o.order_type is OrderType.LIMIT:
                if limit_trades_through(o.side, o.limit_price, exe, self._through):
                    events += self._fill_entry(o, o.limit_price, tick, slip=False)
            elif stop_triggered(o.side, o.limit_price, exe):
                self._stop_trig[o.order_id] = exe

        # 4. server-side SL/TP
        for pos in list(self.positions.values()):
            if pos.opened_tick == self._tick_no or pos.pending_exit is not None:
                continue
            close_side = pos.side.opposite
            exe = cost.executable_price(tick, close_side)
            upnl = cost.pnl(pos.side, pos.lots, pos.entry, exe)
            if upnl < pos.worst_unrealized:
                pos.worst_unrealized = upnl
            hit = protective_trigger(pos.side, pos.sl, pos.tp, exe, self._through)
            if hit is ExitReason.TP and self._s.tp_fill is TpFillRule.LIMIT_PRICE:
                self._close(pos, pos.tp, tick, hit, slip=False)
                events += 1
            elif hit is ExitReason.SL:
                pos.pending_exit = _PendingExit(hit, pos.sl, exe, slip=True)
            elif hit is ExitReason.TP:
                pos.pending_exit = _PendingExit(hit, pos.tp, exe, slip=False)

        # 5. broker Smart Stop Out
        while self.positions:
            lvl = self.margin_level_pct(tick)
            if lvl is None or lvl >= self._s.broker_stop_out_pct:
                break
            worst = min(
                self.positions.values(),
                key=lambda p: (
                    cost.pnl(p.side, p.lots, p.entry, cost.mark_price(tick, p.side)),
                    p.position_id,
                ),
            )
            exe = cost.executable_price(tick, worst.side.opposite)
            self._close(worst, exe, tick, ExitReason.STOP_OUT, slip=True)
            events += 1
        return events

    def finish(self, tick: Tick) -> None:
        """End of data: resolve deferred exits without a next tick, close what is left at
        market on the last tick, and cancel working orders."""
        cost = self._cost
        for pos in list(self.positions.values()):
            close_side = pos.side.opposite
            pe = pos.pending_exit
            if pe is not None:
                px = stop_fill_price(close_side, pe.level, pe.trigger_px, None)
                self._close(pos, px, tick, pe.reason, slip=pe.slip)
            else:
                exe = cost.executable_price(tick, close_side)
                self._close(pos, exe, tick, ExitReason.END_OF_DATA, slip=True)
        for o in list(self._working):
            self._stop_trig.pop(o.order_id, None)
            self._finish_order(o, OrderState.CANCELLED, "end_of_data")

    # ------------------------------------------------------------------ internals

    def _on_arrival(self, o: OrderRecord, tick: Tick) -> int:
        cost = self._cost
        exe = cost.executable_price(tick, o.side)
        if o.order_type is OrderType.MARKET:
            return self._fill_entry(o, exe, tick, slip=True)
        assert o.limit_price is not None
        if o.expiry_ns is not None and tick.ts_ns >= o.expiry_ns:
            self._finish_order(o, OrderState.EXPIRED, "ttl_before_arrival")
            return 0
        if o.order_type is OrderType.LIMIT:
            wrong_side = limit_is_marketable(o.side, o.limit_price, exe)
        else:
            wrong_side = stop_triggered(o.side, o.limit_price, exe)
        if wrong_side:
            if self._s.marketable_limit is MarketableLimitRule.REJECT:
                self._finish_order(o, OrderState.REJECTED, "price_on_wrong_side_at_arrival")
                return 0
            return self._fill_entry(o, exe, tick, slip=True)
        o.state = OrderState.ACCEPTED
        return 0

    def _finish_order(self, o: OrderRecord, state: OrderState, reason: str) -> None:
        o.state = state
        o.reason = reason
        self._working.remove(o)

    def _fill_entry(self, o: OrderRecord, price: Decimal, tick: Tick, *, slip: bool) -> int:
        cost = self._cost
        slip_amt = cost.slippage if slip else Decimal(0)
        fill = cost.slip(price, o.side) if slip else price
        eq = self.equity(tick)
        need = self._margin.incremental_margin(self.side_notional(o.side), o.lots, fill)
        if need > eq - self.margin_used:
            self._finish_order(o, OrderState.REJECTED, "insufficient_margin")
            return 0
        if o.order_type is OrderType.MARKET and self._s.market_sltp is MarketSlTpMode.RELATIVE:
            sl = (fill + (o.sl - o.ref_price)).quantize(self._step, ROUND_HALF_EVEN)
            tp = (fill + (o.tp - o.ref_price)).quantize(self._step, ROUND_HALF_EVEN)
        else:
            sl, tp = o.sl, o.tp
        comm = cost.commission(o.lots)
        self.balance -= comm
        pid = self._next_pid
        self._next_pid += 1
        self.positions[pid] = _Pos(
            position_id=pid,
            side=o.side,
            lots=o.lots,
            entry=fill,
            sl=sl,
            tp=tp,
            opened_ns=tick.ts_ns,
            opened_tick=self._tick_no,
            strategy_id=o.strategy_id,
            margin=need,
            entry_mid=tick.mid,
            entry_spread=Decimal(0) if cost.frictionless else tick.spread,
            entry_slip=slip_amt,
            commission_open=comm,
            equity_before=eq,
            order_type=o.order_type,
            signal_ts_ns=o.decision_ns,
            worst_unrealized=cost.pnl(o.side, o.lots, fill, cost.mark_price(tick, o.side)),
        )
        o.fill_price = fill
        o.fill_ts_ns = tick.ts_ns
        o.position_id = pid
        o.sl, o.tp = sl, tp
        self._finish_order(o, OrderState.FILLED, "filled")
        return 1

    def _close(
        self, pos: _Pos, price: Decimal, tick: Tick, reason: ExitReason, *, slip: bool
    ) -> None:
        cost = self._cost
        close_side = pos.side.opposite
        slip_amt = cost.slippage if slip else Decimal(0)
        px = cost.slip(price, close_side) if slip else price
        gross = cost.pnl(pos.side, pos.lots, pos.entry, px)
        if gross < pos.worst_unrealized:
            pos.worst_unrealized = gross
        comm_close = cost.commission(pos.lots)
        self.balance += gross - comm_close
        commission = pos.commission_open + comm_close
        size = pos.lots * self._cs
        exit_spread = Decimal(0) if cost.frictionless else tick.spread
        trade = ClosedTrade(
            position_id=pos.position_id,
            strategy_id=pos.strategy_id,
            side=pos.side,
            lots=pos.lots,
            entry=pos.entry,
            exit=px,
            pnl_gross=gross,
            costs=commission,
            pnl_net=gross - commission,
            opened_ts_ns=pos.opened_ns,
            closed_ts_ns=tick.ts_ns,
        )
        self.trades.append(
            TradeRecord(
                trade=trade,
                exit_reason=reason,
                order_type=pos.order_type,
                signal_ts_ns=pos.signal_ts_ns,
                commission=commission,
                spread_cost=(pos.entry_spread + exit_spread) / 2 * size,
                slippage_cost=(pos.entry_slip + slip_amt) * size,
                pnl_pre_cost=(tick.mid - pos.entry_mid) * pos.side.sign * size,
                equity_before=pos.equity_before,
                initial_risk=abs(pos.entry - pos.sl) * size + 2 * pos.commission_open,
                mae=min(pos.worst_unrealized, Decimal(0)) - pos.commission_open,
            )
        )
        del self.positions[pos.position_id]
