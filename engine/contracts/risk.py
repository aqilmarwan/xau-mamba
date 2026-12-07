"""Risk events and actions (CONTRACTS §4)."""

from __future__ import annotations

from enum import StrEnum
from typing import Self

from pydantic import model_validator

from engine.contracts._base import Contract, TsNs


class RiskEventKind(StrEnum):
    DAILY_LIMIT = "DAILY_LIMIT"
    COOLDOWN = "COOLDOWN"
    TRAILING_DD_KILL = "TRAILING_DD_KILL"
    HARD_LOSS_KILL = "HARD_LOSS_KILL"
    MARGIN_WARN = "MARGIN_WARN"
    MARGIN_CLOSE = "MARGIN_CLOSE"
    SPREAD_BLOCK = "SPREAD_BLOCK"
    SESSION_BLOCK = "SESSION_BLOCK"
    NEWS_BLOCK = "NEWS_BLOCK"
    STALE_DATA = "STALE_DATA"
    DISCONNECTED = "DISCONNECTED"
    RECONCILE_MISMATCH = "RECONCILE_MISMATCH"
    KILL_SWITCH = "KILL_SWITCH"
    ORDER_REJECTED = "ORDER_REJECTED"
    UNPROTECTED_POSITION = "UNPROTECTED_POSITION"  # additive (ADR-006)
    GATE_NOT_SEEDED = "GATE_NOT_SEEDED"  # additive (ADR-015): no backtest seed, shadow only


class Severity(StrEnum):
    INFO = "info"
    WARN = "warn"
    CRITICAL = "critical"


class RiskEvent(Contract):
    kind: RiskEventKind
    severity: Severity
    ts_ns: TsNs
    message: str


class RiskActionKind(StrEnum):
    CLOSE_POSITION = "CLOSE_POSITION"
    CLOSE_ALL = "CLOSE_ALL"
    CANCEL_ALL = "CANCEL_ALL"
    BLOCK_ENTRIES = "BLOCK_ENTRIES"
    KILL = "KILL"  # run the kill switch (cancel all, close all, stop, persist flag)


class RiskAction(Contract):
    kind: RiskActionKind
    position_id: int | None
    reason: str

    @model_validator(mode="after")
    def _check(self) -> Self:
        if (self.kind is RiskActionKind.CLOSE_POSITION) != (self.position_id is not None):
            raise ValueError("position_id is required for CLOSE_POSITION and only for it")
        return self
