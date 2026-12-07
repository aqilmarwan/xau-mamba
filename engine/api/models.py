"""API-only models (REST bodies/responses and the WebSocket envelope).

Domain payloads are never redefined here: they are imported from ``engine.contracts``.
These models feed the OpenAPI schema, from which the dashboard's TypeScript types are
generated (``dashboard/package.json`` script ``gen:types``).
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, Field, TypeAdapter, create_model

from engine.contracts import (
    TOPIC_PAYLOAD,
    AccountState,
    ConnectionStatus,
    Contract,
    Dec,
    GateStatus,
    KillState,
    MarketState,
    Position,
    Topic,
    TsNs,
    WorkingOrder,
)


class StateResponse(Contract):
    """``GET /state``: everything the live page needs to render before the WS delivers."""

    ts_ns: TsNs
    account: AccountState | None
    positions: list[Position]
    working_orders: list[WorkingOrder]
    market: MarketState
    gate: list[GateStatus]
    connections: list[ConnectionStatus]
    kill: KillState


class KillRequest(Contract):
    confirm: Literal["KILL"]


class KillResponse(Contract):
    accepted: bool
    already_killed: bool
    kill: KillState


class EquityPoint(Contract):
    ts_ns: TsNs
    equity: Dec
    balance: Dec


class LatencyPercentiles(Contract):
    n: int
    p50: float
    p95: float
    p99: float


class LatencySummary(Contract):
    stages: dict[str, LatencyPercentiles]


class LimitsView(Contract):
    """``GET /limits`` (additive to CONTRACTS §7): thresholds the UI draws against.
    Percentages are fractions (0.25 = 25%), except the margin ones which are percent."""

    env: Literal["demo", "live"]
    symbol: str
    display_tz: str
    daily_loss_pct: Dec
    trailing_dd_kill_pct: Dec
    hard_loss_kill_pct: Dec
    margin_warn_pct: Dec
    margin_close_pct: Dec
    max_spread: Dec
    stale_after_seconds: Dec
    ws_tick_hz: float
    sharpe_threshold: Dec


class BacktestRun(Contract):
    run_id: str
    meta: dict[str, Any]
    metrics: dict[str, Any]


class BacktestDetail(BacktestRun):
    equity: list[EquityPoint]
    n_trades: int


# ------------------------------------------------------------------ WebSocket envelope


def _env(topic: Topic, payload: type[BaseModel]) -> type[Contract]:
    name = "Ws" + "".join(p.capitalize() for p in topic.value.split("."))
    fields: dict[str, Any] = {
        "type": (Literal[topic.value], ...),
        "ts_ns": (TsNs, ...),
        "data": (payload, ...),
    }
    return create_model(name, __base__=Contract, **fields)


WS_MODELS: dict[Topic, type[Contract]] = {t: _env(t, p) for t, p in TOPIC_PAYLOAD.items()}
"""One envelope model per bus topic: ``{"type": topic, "ts_ns": int, "data": payload}``."""

_WS_UNION: Any = Union[tuple(WS_MODELS.values())]  # noqa: UP007
WS_ADAPTER: TypeAdapter[Any] = TypeAdapter(Annotated[_WS_UNION, Field(discriminator="type")])
"""Validates any WebSocket message (tests, schema generation)."""
