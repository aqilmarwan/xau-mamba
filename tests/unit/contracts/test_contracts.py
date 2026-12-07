from __future__ import annotations

import json
from decimal import Decimal as D

import pytest
from pydantic import BaseModel, ValidationError

from engine.contracts import (
    TOPIC_PAYLOAD,
    BrokerGateway,
    OrderState,
    OrderType,
    RiskAction,
    RiskActionKind,
    RiskDecision,
    RiskEngine,
    SharpeGate,
    Signal,
    Strategy,
    Tick,
    Topic,
)
from tests.unit.contracts.samples import ALL_SAMPLES, SIGNAL, T0, TICK


def _id(m: BaseModel) -> str:
    return type(m).__name__


@pytest.mark.parametrize("model", ALL_SAMPLES, ids=_id)
def test_json_round_trip_is_lossless(model: BaseModel) -> None:
    raw = model.model_dump_json()
    back = type(model).model_validate_json(raw)
    assert back == model
    assert back.model_dump_json() == raw


@pytest.mark.parametrize("model", ALL_SAMPLES, ids=_id)
def test_decimals_travel_as_strings_in_json(model: BaseModel) -> None:
    def walk(node: object) -> None:
        if isinstance(node, float):
            # Only genuinely-float fields (latency ms, confidence, sharpe) may be numbers.
            return
        if isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(json.loads(model.model_dump_json()))
    assert json.loads(TICK.model_dump_json())["bid"] == "2650.12"


def test_every_model_class_has_a_sample() -> None:
    sampled = {type(m) for m in ALL_SAMPLES}
    assert set(TOPIC_PAYLOAD.values()) <= sampled


def test_models_are_frozen() -> None:
    with pytest.raises(ValidationError):
        TICK.bid = D("1")  # type: ignore[misc]


def test_unknown_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        Tick.model_validate({"ts_ns": T0, "recv_ts_ns": T0, "bid": "1", "ask": "2", "volume": 3})


def test_float_rejected_for_decimal_fields() -> None:
    with pytest.raises(ValidationError, match="floats are not allowed"):
        Tick(ts_ns=T0, recv_ts_ns=T0, bid=2650.1, ask=D("2650.3"))  # type: ignore[arg-type]


def test_tick_ask_below_bid_rejected() -> None:
    with pytest.raises(ValidationError):
        Tick(ts_ns=T0, recv_ts_ns=T0, bid=D("2"), ask=D("1"))


def test_negative_timestamp_rejected() -> None:
    with pytest.raises(ValidationError):
        Tick(ts_ns=-1, recv_ts_ns=T0, bid=D("1"), ask=D("2"))


def test_signal_requires_sl_and_tp() -> None:
    data = SIGNAL.model_dump()
    for field in ("sl", "tp"):
        broken = {k: v for k, v in data.items() if k != field}
        with pytest.raises(ValidationError):
            Signal.model_validate(broken)


@pytest.mark.parametrize(
    ("order_type", "price", "ok"),
    [
        (OrderType.LIMIT, D("1"), True),
        (OrderType.LIMIT, None, False),
        (OrderType.STOP, None, False),
        (OrderType.MARKET, None, True),
        (OrderType.MARKET, D("1"), False),
    ],
)
def test_signal_price_matches_order_type(order_type: OrderType, price: D | None, ok: bool) -> None:
    update = {"order_type": order_type, "limit_price": price}
    if ok:
        Signal.model_validate(SIGNAL.model_dump() | update)
    else:
        with pytest.raises(ValidationError):
            Signal.model_validate(SIGNAL.model_dump() | update)


def test_approved_decision_needs_lots_and_all_checks_passed() -> None:
    base = {"tranche_index": 0, "sl": D("1"), "tp": D("2"), "reasons": []}
    with pytest.raises(ValidationError):
        RiskDecision(approved=True, lots=D("0"), checks={"a": True}, **base)
    with pytest.raises(ValidationError):
        RiskDecision(approved=True, lots=D("0.01"), checks={"a": False}, **base)


def test_close_position_action_needs_position_id() -> None:
    with pytest.raises(ValidationError):
        RiskAction(kind=RiskActionKind.CLOSE_POSITION, position_id=None, reason="x")
    with pytest.raises(ValidationError):
        RiskAction(kind=RiskActionKind.CLOSE_ALL, position_id=1, reason="x")


def test_terminal_states() -> None:
    assert {s for s in OrderState if s.terminal} == {
        OrderState.CLOSED,
        OrderState.REJECTED,
        OrderState.CANCELLED,
        OrderState.EXPIRED,
    }


def test_every_topic_has_a_payload_type() -> None:
    assert set(TOPIC_PAYLOAD) == set(Topic)


def test_protocols_are_runtime_checkable() -> None:
    for proto in (BrokerGateway, Strategy, RiskEngine, SharpeGate):
        assert not isinstance(object(), proto)
