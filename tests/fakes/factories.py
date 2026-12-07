"""Builders for contract objects in tests (owner: qa-verifier)."""

from __future__ import annotations

import uuid
from decimal import Decimal

from engine.contracts import OrderIntent, OrderType, Side, Signal
from tests.fakes.specs import WEDNESDAY_NOON_NS

TEST_NAMESPACE = uuid.UUID("0b8f7d0e-1c2a-4e3b-8a9d-7c6b5a4f3e2d")


def cid(n: int, seed: int = 0) -> uuid.UUID:
    """A deterministic client_order_id."""
    return uuid.uuid5(TEST_NAMESPACE, f"{seed}:{n}")


def make_signal(
    side: Side = Side.BUY,
    order_type: OrderType = OrderType.MARKET,
    *,
    limit_price: Decimal | str | None = None,
    sl: Decimal | str = "2640.00",
    tp: Decimal | str = "2670.00",
    ts_ns: int = WEDNESDAY_NOON_NS,
    ttl_ms: int = 60_000,
    strategy_id: str = "test",
    reason: str = "test",
) -> Signal:
    return Signal(
        strategy_id=strategy_id,
        ts_ns=ts_ns,
        side=side,
        order_type=order_type,
        limit_price=None if limit_price is None else Decimal(limit_price),
        sl=Decimal(sl),
        tp=Decimal(tp),
        ttl_ms=ttl_ms,
        confidence=0.5,
        reason=reason,
    )


def make_intent(
    side: Side = Side.BUY,
    order_type: OrderType = OrderType.MARKET,
    lots: Decimal | str = "0.01",
    *,
    limit_price: Decimal | str | None = None,
    sl: Decimal | str = "2640.00",
    tp: Decimal | str = "2670.00",
    n: int = 1,
    ttl_ms: int = 60_000,
    ts_ns: int | None = None,
    signal: Signal | None = None,
) -> OrderIntent:
    """An OrderIntent with a deterministic client_order_id ``cid(n)``. Each ``n`` gets a
    distinct signal timestamp so two intents never share an identical Signal by accident."""
    sig = signal or make_signal(
        side,
        order_type,
        limit_price=limit_price,
        sl=sl,
        tp=tp,
        ttl_ms=ttl_ms,
        ts_ns=ts_ns if ts_ns is not None else WEDNESDAY_NOON_NS + n,
    )
    return OrderIntent(
        client_order_id=cid(n),
        signal=sig,
        side=sig.side,
        order_type=sig.order_type,
        lots=Decimal(lots),
        limit_price=sig.limit_price,
        sl=sig.sl,
        tp=sig.tp,
        ttl_ms=sig.ttl_ms,
        label=f"test-{n}",
    )
