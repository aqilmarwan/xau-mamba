"""Payloads for status bus topics (CONTRACTS §6)."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from engine.contracts._base import Contract, TsNs


class LatencySample(Contract):
    stage: str  # e.g. "signal_to_send", "send_to_ack", "send_to_fill"
    ms: float = Field(ge=0.0)
    ts_ns: TsNs


class ConnectionState(StrEnum):
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    DOWN = "down"


class Link(StrEnum):
    """Which broker link a ConnectionStatus refers to (additive, ADR-006)."""

    OPENAPI = "openapi"
    FIX_TRADE = "fix_trade"
    FIX_QUOTE = "fix_quote"


class ConnectionStatus(Contract):
    state: ConnectionState
    ts_ns: TsNs
    link: Link = Link.OPENAPI


class GateStatus(Contract):
    strategy_id: str
    enabled: bool
    rolling_sharpe: float | None  # None until there are trades in the window
    n_trades: int = Field(ge=0)
    threshold: float
    min_trades: int = Field(ge=0)
    rank: int | None
    ts_ns: TsNs
    # Additive (ADR-015): how many of the n_trades in the window are backtest seeds rather
    # than real demo/live trades. 0 once real trades have pushed the seeds out.
    seeded_trades: int = Field(default=0, ge=0)


class KillState(Contract):
    killed: bool
    reason: str | None
    ts_ns: TsNs
