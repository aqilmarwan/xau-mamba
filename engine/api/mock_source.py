"""Scripted offline session for building and testing the UI without a broker.

Publishes onto a real ``Bus`` exactly like the engine will (same topics, same payload
types), so swapping it for the real components needs no API change. The numbers are a UI
fixture, not a market simulation: the margin squeeze is scripted so every gauge zone and
alert is exercised. Deterministic for a given ``seed``.

Timeline (virtual seconds): connect and gate status; 10 Hz ticks; a LIMIT order is placed,
filled and closed at TP; a second order is left pending; a spread block; a disconnect and
reconnect; a three-position build-up; a margin squeeze below 100% (MARGIN_WARN) and 70%
(MARGIN_CLOSE plus a close action); the daily loss limit; and finally a manual KILL (from
the dashboard ``POST /kill``, or scripted at the end), which publishes ``KillState``.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from decimal import Decimal as D
from uuid import UUID

from engine.bus import Bus
from engine.contracts import (
    AccountState,
    ClosedTrade,
    ConnectionState,
    ConnectionStatus,
    ExecutionReport,
    GateStatus,
    KillState,
    LatencySample,
    OrderIntent,
    OrderState,
    OrderType,
    Position,
    PositionsSnapshot,
    RiskAction,
    RiskActionKind,
    RiskDecision,
    RiskEvent,
    RiskEventKind,
    Severity,
    Side,
    Signal,
    Tick,
    Topic,
    WorkingOrder,
)

STRATEGY = "momentum_v1"
START_CAPITAL = D("125")
TICK_DT = 0.1
OZ_PER_LOT = D("100")
LEVERAGE = D("500")

Sleep = Callable[[float], Awaitable[object]]


def _q(x: float | D) -> D:
    return D(str(x)).quantize(D("0.01"))


class _Killed(Exception):
    """Internal: the kill switch fired, stop the scripted session."""


class MockSource:
    def __init__(
        self,
        bus: Bus,
        *,
        speed: float = 1.0,
        seed: int = 7,
        sleep: Sleep = asyncio.sleep,
        now_ns: Callable[[], int] = time.time_ns,
        script_kill_at_end: bool = True,
    ) -> None:
        self.bus = bus
        self.speed = speed
        self.rng = random.Random(seed)
        self._sleep = sleep
        self._now = now_ns
        self.script_kill_at_end = script_kill_at_end
        self.price = D("2650.00")
        self.balance = START_CAPITAL
        self.peak = START_CAPITAL
        self.day_start = START_CAPITAL
        self.positions: list[Position] = []
        self.working: list[WorkingOrder] = []
        self.killed = False
        self._next_pos = 1000
        self._next_order = 5000
        self._seq = 0
        self._equity_override: D | None = None
        self._margin_override: D | None = None
        self.spread = D("0.15")

    # ------------------------------------------------------------------ primitives

    def _cid(self) -> UUID:
        self._seq += 1
        return UUID(int=self.rng.getrandbits(128) | 1 << 64 | self._seq, version=4)

    async def _wait(self, seconds: float) -> None:
        await self._sleep(seconds / self.speed)
        if self.killed:
            raise _Killed  # the scripted session ends the moment the kill switch fires

    def _unrealized(self) -> D:
        return sum(
            (
                (self.price - p.entry_price) * p.side.sign * p.lots * OZ_PER_LOT
                for p in self.positions
            ),
            D(0),
        )

    def _publish_account(self) -> None:
        equity = (
            self._equity_override
            if self._equity_override is not None
            else (self.balance + self._unrealized())
        )
        lots = sum((p.lots for p in self.positions), D(0))
        margin = (
            self._margin_override
            if self._margin_override is not None
            else lots * OZ_PER_LOT * self.price / LEVERAGE
        )
        level = (equity / margin * 100) if margin > 0 else None
        self.peak = max(self.peak, equity)
        self.bus.publish(
            Topic.ACCOUNT,
            AccountState(
                ts_ns=self._now(),
                balance=_q(self.balance),
                equity=_q(equity),
                margin_used=_q(margin),
                free_margin=_q(equity - margin),
                margin_level_pct=None if level is None else _q(level),
                start_capital=START_CAPITAL,
                day_start_equity=_q(self.day_start),
                peak_equity=_q(self.peak),
            ),
        )

    def _publish_positions(self) -> None:
        marked = [
            p.model_copy(
                update={
                    "unrealized_pnl": _q(
                        (self.price - p.entry_price) * p.side.sign * p.lots * OZ_PER_LOT
                    )
                }
            )
            for p in self.positions
        ]
        self.bus.publish(
            Topic.POSITIONS,
            PositionsSnapshot(ts_ns=self._now(), positions=marked, working_orders=self.working),
        )

    def _tick(self, drift: float = 0.0, vol: float = 0.12) -> None:
        self.price = max(D("100"), _q(self.price + D(str(self.rng.gauss(drift, vol)))))
        now = self._now()
        self.bus.publish(
            Topic.TICK,
            Tick(
                ts_ns=now,
                recv_ts_ns=now + 150_000_000,
                bid=self.price,
                ask=self.price + self.spread,
            ),
        )
        self._publish_account()

    async def _ticks(self, seconds: float, *, drift: float = 0.0, vol: float = 0.12) -> None:
        for i in range(int(seconds / TICK_DT)):
            self._tick(drift, vol)
            if i % 10 == 0:
                self._publish_positions()
                self.bus.publish(
                    Topic.LATENCY,
                    LatencySample(
                        stage="send_to_ack", ms=190 + self.rng.random() * 40, ts_ns=self._now()
                    ),
                )
            await self._wait(TICK_DT)

    def _event(self, kind: RiskEventKind, sev: Severity, msg: str) -> None:
        self.bus.publish(
            Topic.RISK_EVENT, RiskEvent(kind=kind, severity=sev, ts_ns=self._now(), message=msg)
        )

    def _conn(self, state: ConnectionState) -> None:
        self.bus.publish(Topic.CONNECTION, ConnectionStatus(state=state, ts_ns=self._now()))

    def _gate(self, sharpe: float | None, enabled: bool, n: int) -> None:
        self.bus.publish(
            Topic.GATE,
            GateStatus(
                strategy_id=STRATEGY,
                enabled=enabled,
                rolling_sharpe=sharpe,
                n_trades=n,
                threshold=1.0,
                min_trades=30,
                rank=1 if enabled else None,
                seeded_trades=min(30, n),
                ts_ns=self._now(),
            ),
        )

    def _kill_state(self, reason: str | None) -> None:
        self.killed = reason is not None
        self.bus.publish(
            Topic.KILL, KillState(killed=self.killed, reason=reason, ts_ns=self._now())
        )

    # --------------------------------------------------------------------- orders

    def _signal(self, side: Side, otype: OrderType, limit: D | None) -> Signal:
        ref = limit if limit is not None else self.price
        return Signal(
            strategy_id=STRATEGY,
            ts_ns=self._now(),
            side=side,
            order_type=otype,
            limit_price=limit,
            sl=_q(ref - side.sign * D("2.0")),
            tp=_q(ref + side.sign * D("4.0")),
            ttl_ms=5000,
            confidence=0.72,
            reason="breakout above 15s range",
        )

    def _intent(self, sig: Signal, lots: D) -> OrderIntent:
        self.bus.publish(Topic.SIGNAL, sig)
        self.bus.publish(
            Topic.RISK_DECISION,
            RiskDecision(
                approved=True,
                lots=lots,
                tranche_index=len(self.positions),
                sl=sig.sl,
                tp=sig.tp,
                reasons=[],
                checks={"sl_tp_present": True, "spread": True, "margin": True},
            ),
        )
        intent = OrderIntent(
            client_order_id=self._cid(),
            signal=sig,
            side=sig.side,
            order_type=sig.order_type,
            lots=lots,
            limit_price=sig.limit_price,
            sl=sig.sl,
            tp=sig.tp,
            ttl_ms=sig.ttl_ms,
            label=STRATEGY,
        )
        self.bus.publish(Topic.ORDER_INTENT, intent)
        return intent

    def _report(
        self,
        intent: OrderIntent,
        state: OrderState,
        *,
        order_id: int,
        position_id: int | None = None,
        fill: D | None = None,
        error: str | None = None,
    ) -> None:
        filled = intent.lots if state is OrderState.FILLED else D(0)
        self.bus.publish(
            Topic.ORDER_REPORT,
            ExecutionReport(
                client_order_id=intent.client_order_id,
                broker_order_id=order_id,
                position_id=position_id,
                state=state,
                filled_lots=filled,
                fill_price=fill,
                ts_ns=self._now(),
                send_ts_ns=self._now() - 200_000_000,
                ack_latency_ms=205.0 if state is not OrderState.REJECTED else None,
                error=error,
                exec_id=f"mock:{intent.client_order_id}:{state.value}",
            ),
        )

    async def _open(self, side: Side, lots: D) -> Position:
        sig = self._signal(side, OrderType.MARKET, None)
        intent = self._intent(sig, lots)
        order_id = self._next_order = self._next_order + 1
        self._report(intent, OrderState.SENT, order_id=order_id)
        await self._wait(0.2)
        self._report(intent, OrderState.ACCEPTED, order_id=order_id)
        await self._wait(0.1)
        entry = self.price + (self.spread if side is Side.BUY else D(0))
        pos_id = self._next_pos = self._next_pos + 1
        pos = Position(
            position_id=pos_id,
            side=side,
            lots=lots,
            entry_price=entry,
            sl=sig.sl,
            tp=sig.tp,
            unrealized_pnl=D(0),
            opened_ts_ns=self._now(),
            strategy_id=STRATEGY,
        )
        self.positions.append(pos)
        self._report(intent, OrderState.FILLED, order_id=order_id, position_id=pos_id, fill=entry)
        self._publish_positions()
        return pos

    def _close(self, pos: Position, reason: str) -> None:
        pnl = (self.price - pos.entry_price) * pos.side.sign * pos.lots * OZ_PER_LOT
        self.balance += pnl
        self.bus.publish(
            Topic.TRADE_CLOSED,
            ClosedTrade(
                position_id=pos.position_id,
                strategy_id=pos.strategy_id,
                side=pos.side,
                lots=pos.lots,
                entry=pos.entry_price,
                exit=self.price,
                pnl_gross=_q(pnl),
                costs=_q(pos.lots * 7),
                pnl_net=_q(pnl - pos.lots * 7),
                opened_ts_ns=pos.opened_ts_ns,
                closed_ts_ns=self._now(),
            ),
        )
        self.positions = [p for p in self.positions if p.position_id != pos.position_id]
        self._publish_positions()
        self._publish_account()
        del reason

    # ------------------------------------------------------------------ the script

    async def run(self, *, idle: bool = False) -> None:
        """Play the scripted session once; with ``idle`` keep ticking until cancelled."""
        listener = asyncio.create_task(self._listen_for_kill())
        try:
            await self._script()
            while idle:
                if not self.killed:
                    self._tick()
                await self._sleep(TICK_DT / self.speed)
        finally:
            listener.cancel()

    async def _listen_for_kill(self) -> None:
        with self.bus.subscribe(Topic.RISK_ACTION) as sub:
            async for _topic, payload in sub:
                if isinstance(payload, RiskAction) and payload.kind is RiskActionKind.KILL:
                    self._do_kill(payload.reason)

    def _do_kill(self, reason: str) -> None:
        if self.killed:
            return
        for p in list(self.positions):
            self._close(p, "kill")
        self.working = []
        self._equity_override = self._margin_override = None
        self._event(RiskEventKind.KILL_SWITCH, Severity.CRITICAL, f"kill switch fired: {reason}")
        self._kill_state(reason)
        self._publish_positions()
        self._publish_account()

    async def _script(self) -> None:
        try:
            await self._phases()
        except _Killed:
            return

    async def _phases(self) -> None:
        self._kill_state(None)
        self._conn(ConnectionState.CONNECTED)
        self._gate(1.42, True, 34)
        self._publish_account()
        self._publish_positions()
        await self._ticks(3, drift=0.0)

        # 1. one trade, in profit, closed at TP
        pos = await self._open(Side.BUY, D("0.02"))
        await self._ticks(4, drift=0.35)
        self._close(pos, "tp")
        await self._ticks(1)

        # 2. a pending limit order that stays working
        sig = self._signal(Side.BUY, OrderType.LIMIT, self.price - D("0.80"))
        intent = self._intent(sig, D("0.01"))
        oid = self._next_order = self._next_order + 1
        self.working = [
            WorkingOrder(
                broker_order_id=oid,
                client_order_id=intent.client_order_id,
                position_id=None,
                side=Side.BUY,
                order_type=OrderType.LIMIT,
                lots=D("0.01"),
                price=sig.limit_price,
                sl=sig.sl,
                tp=sig.tp,
                state=OrderState.ACCEPTED,
                ts_ns=self._now(),
            )
        ]
        self._report(intent, OrderState.ACCEPTED, order_id=oid)
        self._publish_positions()
        await self._ticks(2)

        # 3. a rejected order and a spread block
        rej = self._intent(self._signal(Side.SELL, OrderType.MARKET, None), D("0.01"))
        self._report(rej, OrderState.REJECTED, order_id=0, error="MARKET_CLOSED")
        self._event(RiskEventKind.ORDER_REJECTED, Severity.WARN, "order rejected: MARKET_CLOSED")
        self.spread = D("0.62")
        self._event(RiskEventKind.SPREAD_BLOCK, Severity.WARN, "spread 0.62 > max 0.50")
        await self._ticks(2)
        self.spread = D("0.15")

        # 4. disconnect and recover
        self._conn(ConnectionState.RECONNECTING)
        self._event(RiskEventKind.DISCONNECTED, Severity.WARN, "openapi link lost, reconnecting")
        await self._wait(2)
        self._conn(ConnectionState.CONNECTED)
        await self._ticks(2)

        # 5. build three positions, then squeeze the margin
        self.working = []
        for lots in (D("0.02"), D("0.01"), D("0.01")):
            await self._open(Side.BUY, lots)
            await self._ticks(1, drift=0.1)
        await self._ticks(2)
        self._margin_override = D("100")
        for equity, note in (("118", None), ("98", "warn"), ("85", None), ("65", "close")):
            self._equity_override = D(equity)
            if note == "warn":
                self._event(RiskEventKind.MARGIN_WARN, Severity.WARN, "margin level 98% < 100%")
            if note == "close":
                self._event(RiskEventKind.MARGIN_CLOSE, Severity.CRITICAL, "margin level 65% < 70%")
                worst = self.positions[0]
                self.bus.publish(
                    Topic.RISK_ACTION,
                    RiskAction(
                        kind=RiskActionKind.CLOSE_POSITION,
                        position_id=worst.position_id,
                        reason="margin < 70%",
                    ),
                )
            await self._ticks(2.5, drift=-0.2)

        # 6. recover and hit the daily loss limit
        self._equity_override = self._margin_override = None
        for p in list(self.positions):
            self._close(p, "margin")
        self.balance = _q(self.day_start * D("0.74"))
        self._publish_account()
        self._event(RiskEventKind.DAILY_LIMIT, Severity.CRITICAL, "daily loss limit reached: -26%")
        self._gate(0.61, False, 36)
        await self._ticks(3)
        self._event(RiskEventKind.STALE_DATA, Severity.WARN, "no ticks for 6s (scripted)")
        await self._ticks(1)

        # 7. kill: from the dashboard if it arrives within the grace window, else scripted
        if self.script_kill_at_end:
            for _ in range(int(5 / TICK_DT)):
                self._tick()
                await self._wait(TICK_DT)
            if not self.killed:
                self._do_kill("scripted trailing drawdown kill (mock)")
