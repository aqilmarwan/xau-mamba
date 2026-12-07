"""Shared contracts. The ONLY place these types are defined (CLAUDE.md, CONTRACTS.md)."""

from engine.contracts._base import Contract, Dec, ExecutionRoute, OrderType, Side, TsNs
from engine.contracts.account import (
    AccountState,
    ClosedTrade,
    Deal,
    Position,
    PositionsSnapshot,
    WorkingOrder,
)
from engine.contracts.market import (
    Bar,
    ClosedWindow,
    LeverageTier,
    MarketState,
    SessionInterval,
    SymbolSpec,
    Tick,
)
from engine.contracts.orders import (
    ExecutionReport,
    OrderIntent,
    OrderState,
    RiskDecision,
    Signal,
)
from engine.contracts.protocols import BrokerGateway, RiskEngine, SharpeGate, Strategy
from engine.contracts.risk import RiskAction, RiskActionKind, RiskEvent, RiskEventKind, Severity
from engine.contracts.status import (
    ConnectionState,
    ConnectionStatus,
    GateStatus,
    KillState,
    LatencySample,
    Link,
)
from engine.contracts.topics import LOSSY_TOPICS, TOPIC_PAYLOAD, Topic

__all__ = [
    "LOSSY_TOPICS",
    "TOPIC_PAYLOAD",
    "AccountState",
    "Bar",
    "BrokerGateway",
    "ClosedTrade",
    "ClosedWindow",
    "ConnectionState",
    "ConnectionStatus",
    "Contract",
    "Deal",
    "Dec",
    "ExecutionReport",
    "ExecutionRoute",
    "GateStatus",
    "KillState",
    "LatencySample",
    "LeverageTier",
    "Link",
    "MarketState",
    "OrderIntent",
    "OrderState",
    "OrderType",
    "Position",
    "PositionsSnapshot",
    "RiskAction",
    "RiskActionKind",
    "RiskDecision",
    "RiskEngine",
    "RiskEvent",
    "RiskEventKind",
    "SessionInterval",
    "Severity",
    "SharpeGate",
    "Side",
    "Signal",
    "Strategy",
    "SymbolSpec",
    "Tick",
    "Topic",
    "TsNs",
    "WorkingOrder",
]
