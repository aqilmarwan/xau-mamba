from __future__ import annotations

import asyncio
from collections import Counter

from engine.api.mock_source import MockSource
from engine.bus import Bus
from engine.contracts import (
    KillState,
    RiskAction,
    RiskActionKind,
    RiskEvent,
    RiskEventKind,
    Topic,
)


async def _noop_sleep(_s: float) -> None:
    await asyncio.sleep(0)


async def _collect(bus: Bus, mock: MockSource) -> list[tuple[Topic, object]]:
    seen: list[tuple[Topic, object]] = []
    sub = bus.subscribe(*Topic)
    await mock.run()
    sub.close()
    async for item in sub:
        seen.append(item)
    return seen


async def test_script_exercises_every_ui_scenario() -> None:
    bus = Bus()
    mock = MockSource(bus, sleep=_noop_sleep)
    seen = await _collect(bus, mock)
    topics = Counter(t for t, _ in seen)
    for t in (
        Topic.TICK,
        Topic.ACCOUNT,
        Topic.POSITIONS,
        Topic.SIGNAL,
        Topic.RISK_DECISION,
        Topic.ORDER_INTENT,
        Topic.ORDER_REPORT,
        Topic.RISK_EVENT,
        Topic.RISK_ACTION,
        Topic.LATENCY,
        Topic.CONNECTION,
        Topic.GATE,
        Topic.KILL,
    ):
        assert topics[t] > 0, t
    kinds = {p.kind for t, p in seen if isinstance(p, RiskEvent)}
    assert {
        RiskEventKind.MARGIN_WARN,
        RiskEventKind.MARGIN_CLOSE,
        RiskEventKind.DAILY_LIMIT,
        RiskEventKind.DISCONNECTED,
        RiskEventKind.SPREAD_BLOCK,
        RiskEventKind.ORDER_REJECTED,
        RiskEventKind.KILL_SWITCH,
    } <= kinds
    kills = [p for _, p in seen if isinstance(p, KillState)]
    assert kills[0].killed is False
    assert kills[-1].killed is True


async def test_margin_levels_cross_100_and_70() -> None:
    bus = Bus()
    seen = await _collect(bus, MockSource(bus, sleep=_noop_sleep))
    levels = [
        p.margin_level_pct
        for t, p in seen
        if t is Topic.ACCOUNT and p.margin_level_pct is not None  # type: ignore[attr-defined]
    ]
    assert any(lv > 100 for lv in levels)
    assert any(70 < lv < 100 for lv in levels)
    assert any(lv < 70 for lv in levels)


async def test_deterministic_for_seed() -> None:
    async def run() -> list[str]:
        bus = Bus()
        mock = MockSource(bus, sleep=_noop_sleep, seed=3, now_ns=lambda: 1_000_000_000_000)
        seen = await _collect(bus, mock)
        return [f"{t}:{p.model_dump_json()}" for t, p in seen if t is not Topic.ORDER_INTENT]  # type: ignore[attr-defined]

    assert await run() == await run()


async def test_external_kill_action_triggers_kill_state() -> None:
    bus = Bus()
    gate = asyncio.Event()

    async def sleep(_s: float) -> None:
        await asyncio.sleep(0)
        if gate.is_set():
            return

    mock = MockSource(bus, sleep=sleep, script_kill_at_end=True)
    sub = bus.subscribe(Topic.KILL, Topic.RISK_EVENT)
    task = asyncio.create_task(mock.run())
    # Wait for the script to start, then fire the kill as the API would.
    for _ in range(50):
        await asyncio.sleep(0)
    bus.publish(
        Topic.RISK_ACTION,
        RiskAction(kind=RiskActionKind.KILL, position_id=None, reason="manual: dashboard"),
    )
    await task
    sub.close()
    reasons = [p.reason async for _, p in sub if isinstance(p, KillState) and p.killed]
    assert reasons == ["manual: dashboard"]
    assert mock.positions == []
