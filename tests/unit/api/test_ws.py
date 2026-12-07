from __future__ import annotations

import json
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from engine.api.hub import CLIENT_QUEUE_MAX, Hub, envelope
from engine.api.mock_source import MockSource
from engine.api.models import WS_ADAPTER, WS_MODELS
from engine.bus import Bus
from engine.contracts import (
    TOPIC_PAYLOAD,
    KillState,
    LatencySample,
    RiskEvent,
    RiskEventKind,
    Severity,
    Tick,
    Topic,
)
from tests.unit.api.conftest import publish
from tests.unit.contracts.samples import ALL_SAMPLES

T0 = 1_765_000_000_000_000_000


def _tick(i: int) -> Tick:
    return Tick(ts_ns=T0 + i, recv_ts_ns=T0 + i, bid=D("2650.10") + i, ask=D("2650.25") + i)


def test_every_topic_has_an_envelope_and_all_samples_validate() -> None:
    assert set(WS_MODELS) == set(Topic)
    by_type = {v: k for k, v in TOPIC_PAYLOAD.items()}
    n = 0
    for sample in ALL_SAMPLES:
        topic = by_type.get(type(sample))
        if topic is None:
            continue
        msg = json.loads(envelope(topic, sample))
        assert set(msg) == {"type", "ts_ns", "data"}
        assert msg["type"] == topic.value
        assert isinstance(msg["ts_ns"], int)
        WS_ADAPTER.validate_python(msg)
        n += 1
    assert n >= 10


def test_envelope_decimals_are_strings_and_ts_falls_back_to_now() -> None:
    msg = json.loads(envelope(Topic.TICK, _tick(0)))
    assert msg["data"]["bid"] == "2650.10"
    assert msg["ts_ns"] == T0
    from engine.contracts import RiskAction, RiskActionKind

    act = RiskAction(kind=RiskActionKind.KILL, position_id=None, reason="x")
    assert json.loads(envelope(Topic.RISK_ACTION, act, now_ns=42))["ts_ns"] == 42


# ----------------------------------------------------------------- hub (deterministic)


class FakeClock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def _types(c) -> list[str]:  # type: ignore[no-untyped-def]
    out = []
    while not c.queue.empty():
        out.append(json.loads(c.queue.get_nowait())["type"])
    return out


def test_hub_throttles_ticks_but_not_other_topics() -> None:
    clock = FakeClock()
    hub = Hub(Bus(), tick_hz=4, clock=clock)
    c = hub.add()
    kill = KillState(killed=False, reason=None, ts_ns=T0)
    for i in range(100):  # 100 ticks inside one 250 ms window
        hub.on_event(Topic.TICK, _tick(i))
        hub.on_event(Topic.KILL, kill)
    types = _types(c)
    assert types.count("tick") == 1  # only the first went out immediately
    assert types.count("kill") == 100  # lossless, never coalesced
    clock.t += 0.26
    hub._flush_pending()
    assert json.loads(c.queue.get_nowait())["data"]["bid"] == "2749.10"  # the latest tick wins
    hub.on_event(Topic.TICK, _tick(200))  # interval elapsed since the flush? no: just flushed
    assert c.queue.empty()
    clock.t += 0.26
    hub.on_event(Topic.TICK, _tick(201))
    assert _types(c) == ["tick"]


def test_hub_rate_is_bounded_over_time() -> None:
    clock = FakeClock()
    hub = Hub(Bus(), tick_hz=4, clock=clock)
    c = hub.add()
    sent = 0
    for step in range(1000):  # 10 s of 100 Hz ticks
        clock.t += 0.01
        hub.on_event(Topic.TICK, _tick(step))
        if step % 25 == 24:
            hub._flush_pending()
        sent += _types(c).count("tick")
    assert 36 <= sent <= 41  # ~4 Hz over 10 s


def test_slow_client_is_cut_off_not_buffered_forever() -> None:
    hub = Hub(Bus(), tick_hz=4)
    slow = hub.add()
    fast = hub.add()
    ev = RiskEvent(kind=RiskEventKind.MARGIN_WARN, severity=Severity.WARN, ts_ns=T0, message="m")
    for _ in range(CLIENT_QUEUE_MAX + 1):
        hub.on_event(Topic.RISK_EVENT, ev)
        while not fast.queue.empty():
            fast.queue.get_nowait()
    assert slow.overflowed
    assert slow.queue.qsize() == 1
    assert slow.queue.get_nowait() is None  # sentinel: sender closes the socket
    assert not fast.overflowed


# --------------------------------------------------------------------------- over ws


def test_ws_pushes_bus_events_in_contract_shape(client: TestClient, bus: Bus) -> None:
    with client.websocket_connect("/ws") as ws:
        publish(client, bus, Topic.LATENCY, LatencySample(stage="send_to_ack", ms=1.5, ts_ns=T0))
        publish(client, bus, Topic.KILL, KillState(killed=True, reason="x", ts_ns=T0 + 1))
        got = [json.loads(ws.receive_text()), json.loads(ws.receive_text())]
    assert [g["type"] for g in got] == ["latency", "kill"]
    assert got[0] == {
        "type": "latency",
        "ts_ns": T0,
        "data": {"stage": "send_to_ack", "ms": 1.5, "ts_ns": T0},
    }
    for g in got:
        WS_ADAPTER.validate_python(g)


def test_ws_rejects_cross_origin(client: TestClient) -> None:
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/ws", headers={"origin": "http://evil.example"}) as ws,
    ):
        ws.receive_text()


def test_ws_allows_same_origin_and_no_origin(client: TestClient) -> None:
    with client.websocket_connect("/ws", headers={"origin": "http://testserver"}):
        pass
    with client.websocket_connect("/ws"):
        pass


def test_ws_clients_are_cleaned_up(client: TestClient) -> None:
    hub: Hub = client.app.state.hub  # type: ignore[attr-defined]
    with client.websocket_connect("/ws"):
        assert len(hub.clients) == 1
    import time

    deadline = time.monotonic() + 2
    while hub.clients and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not hub.clients


def test_full_mock_session_over_ws_validates_against_schema(client: TestClient, bus: Bus) -> None:
    """Replay the scripted session and validate EVERY message on the wire."""
    mock = MockSource(bus, speed=500.0)
    seen: list[dict] = []  # type: ignore[type-arg]
    with client.websocket_connect("/ws") as ws:
        assert client.portal is not None
        fut = client.portal.start_task_soon(mock.run)
        while True:
            msg = json.loads(ws.receive_text())
            WS_ADAPTER.validate_python(msg)
            seen.append(msg)
            if msg["type"] == "kill" and msg["data"]["killed"]:
                break
        fut.result(timeout=10)
    types = {m["type"] for m in seen}
    assert {"tick", "account", "positions", "order.report", "risk.event", "kill", "gate"} <= types
    ticks = sum(m["type"] == "tick" for m in seen)
    assert ticks < 300  # throttled: the script publishes >1000 ticks


def test_kill_button_round_trip_with_mock(client: TestClient, bus: Bus) -> None:
    """POST /kill -> RiskAction(KILL) on the bus -> mock fires the switch -> WS + /state."""
    mock = MockSource(bus, speed=20.0, script_kill_at_end=False)
    with client.websocket_connect("/ws") as ws:
        assert client.portal is not None
        idle = client.portal.start_task_soon(lambda: mock.run(idle=True))
        while json.loads(ws.receive_text())["type"] != "positions":
            pass
        r = client.post("/kill", json={"confirm": "KILL"})
        assert r.status_code == 202
        while True:
            msg = json.loads(ws.receive_text())
            if msg["type"] == "kill" and msg["data"]["killed"]:
                break
        assert msg["data"]["reason"].startswith("manual")
    state = client.get("/state").json()
    assert state["kill"]["killed"] is True
    assert client.post("/kill", json={"confirm": "KILL"}).json()["already_killed"] is True
    idle.cancel()  # the portal waits for its tasks on exit
