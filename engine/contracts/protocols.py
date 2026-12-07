"""Interfaces between modules (CONTRACTS §5)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from decimal import Decimal
from typing import Protocol, runtime_checkable

from engine.contracts.account import AccountState, ClosedTrade, Deal, Position, WorkingOrder
from engine.contracts.market import Bar, MarketState, SymbolSpec, Tick
from engine.contracts.orders import ExecutionReport, OrderIntent, RiskDecision, Signal
from engine.contracts.risk import RiskAction, RiskEvent


@runtime_checkable
class BrokerGateway(Protocol):
    """One implementation; internally hybrid (ADR-006): Open API read-only + FIX orders."""

    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def symbol_spec(self, name: str) -> SymbolSpec: ...
    def subscribe_ticks(self, symbol_id: int) -> AsyncIterator[Tick]: ...
    async def account_state(self) -> AccountState: ...
    async def expected_margin(self, symbol_id: int, lots: Decimal) -> Decimal: ...
    async def place(self, intent: OrderIntent) -> None: ...  # results arrive via events()
    async def cancel(self, broker_order_id: int) -> None: ...
    async def close_position(self, position_id: int, lots: Decimal | None = None) -> None: ...
    async def amend_sltp(self, position_id: int, sl: Decimal, tp: Decimal) -> None: ...
    async def reconcile(self) -> tuple[list[Position], list[WorkingOrder]]: ...
    async def deals_since(self, ts_ns: int) -> list[Deal]: ...  # ADR-017, chronological
    def events(self) -> AsyncIterator[ExecutionReport | AccountState]: ...


@runtime_checkable
class Strategy(Protocol):
    """Pure: state in, signal out. No I/O."""

    strategy_id: str

    def warmup(self, bars: Sequence[Bar]) -> None: ...
    def on_tick(self, tick: Tick) -> Signal | None: ...
    def on_bar(self, bar: Bar) -> Signal | None: ...


@runtime_checkable
class RiskEngine(Protocol):
    """Pure and deterministic: no I/O, no clock reads (``now_ns`` is passed in).

    Wiring rules (ADR-011): call ``check_limits`` on every account/positions/tick update AND
    before ``evaluate`` (evaluate fails closed if limits are stale). Every approval counts
    toward the orders-per-minute throttle. ``MarketState.connected`` means connected AND
    reconciled. Events are edge-triggered; actions are level-triggered (repeated while the
    condition holds), so action executors must be idempotent."""

    def evaluate(
        self,
        signal: Signal,
        account: AccountState,
        positions: Sequence[Position],
        spec: SymbolSpec,
        market: MarketState,
        expected_margin_per_min_lot: Decimal,
        now_ns: int,
        *,
        working_orders: Sequence[WorkingOrder] = (),
    ) -> RiskDecision: ...

    def check_limits(
        self,
        account: AccountState,
        closed_trades_today: Sequence[ClosedTrade],
        positions: Sequence[Position],
        market: MarketState,
        now_ns: int,
        *,
        working_orders: Sequence[WorkingOrder] = (),
    ) -> tuple[list[RiskEvent], list[RiskAction]]: ...


@runtime_checkable
class SharpeGate(Protocol):
    def update(self, trade: ClosedTrade) -> None: ...
    def is_enabled(self, strategy_id: str) -> bool: ...
    def ranking(self) -> list[tuple[str, float]]: ...
