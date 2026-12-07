"""Bus topics and their payload types (CONTRACTS §6)."""

from __future__ import annotations

from enum import StrEnum
from typing import Final

from pydantic import BaseModel

from engine.contracts.account import AccountState, ClosedTrade, PositionsSnapshot
from engine.contracts.market import Bar, Tick
from engine.contracts.orders import ExecutionReport, OrderIntent, RiskDecision, Signal
from engine.contracts.risk import RiskAction, RiskEvent
from engine.contracts.status import ConnectionStatus, GateStatus, KillState, LatencySample


class Topic(StrEnum):
    TICK = "tick"
    BAR = "bar"
    SIGNAL = "signal"
    RISK_DECISION = "risk.decision"
    ORDER_INTENT = "order.intent"
    ORDER_REPORT = "order.report"
    ACCOUNT = "account"
    POSITIONS = "positions"
    RISK_EVENT = "risk.event"
    RISK_ACTION = "risk.action"
    LATENCY = "latency"
    CONNECTION = "connection"
    GATE = "gate"
    KILL = "kill"  # additive: kill-switch state changes
    TRADE_CLOSED = "trade.closed"  # additive (ADR-012): a position fully closed


TOPIC_PAYLOAD: Final[dict[Topic, type[BaseModel]]] = {
    Topic.TICK: Tick,
    Topic.BAR: Bar,
    Topic.SIGNAL: Signal,
    Topic.RISK_DECISION: RiskDecision,
    Topic.ORDER_INTENT: OrderIntent,
    Topic.ORDER_REPORT: ExecutionReport,
    Topic.ACCOUNT: AccountState,
    Topic.POSITIONS: PositionsSnapshot,
    Topic.RISK_EVENT: RiskEvent,
    Topic.RISK_ACTION: RiskAction,
    Topic.LATENCY: LatencySample,
    Topic.CONNECTION: ConnectionStatus,
    Topic.GATE: GateStatus,
    Topic.KILL: KillState,
    Topic.TRADE_CLOSED: ClosedTrade,
}

LOSSY_TOPICS: Final[frozenset[Topic]] = frozenset({Topic.TICK, Topic.BAR, Topic.LATENCY})
"""Topics where a slow subscriber may drop the oldest items. Every other topic is lossless."""
