"""BRIEF §11 pre-flight "reconciliation clean" (go-live checklist C-10): a position at startup
that no configured strategy placed (opened by hand, or by another tool) blocks arming with a
CRITICAL RECONCILE_MISMATCH. The engine's own positions from an earlier run (ADR-014 label)
are fine."""

from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from engine.contracts import RiskEventKind, Severity, Side
from engine.orders.manager import make_label
from tests.fault.harness import STRATEGY_ID, FaultHarness

D = Decimal


@pytest.mark.parametrize(
    "label",
    [None, "manual", make_label("someone_else", uuid.uuid4()), f"{STRATEGY_ID}:not-a-uuid"],
)
async def test_unattributed_position_at_startup_blocks_arming(
    tmp_path: Path, label: str | None
) -> None:
    h = FaultHarness(tmp_path)
    h.broker.seed_position(Side.BUY, "0.01", "2000.00", sl="1990", tp="2020", label=label)
    await h.start()
    try:
        assert not h.engine.armed
        assert any("unattributed" in e for e in h.engine.preflight_errors)
        crit = [
            e
            for e in h.events
            if e.kind is RiskEventKind.RECONCILE_MISMATCH and e.severity is Severity.CRITICAL
        ]
        assert len(crit) == 1
        sig = h.signal(Side.BUY)
        await h.run_for(1.0)
        assert h.placed() == 0, "no strategy order may be sent while not armed"
        assert h.decision_for(sig) is None
    finally:
        await h.stop()


async def test_own_position_from_an_earlier_run_arms_normally(tmp_path: Path) -> None:
    h = FaultHarness(tmp_path)
    h.broker.seed_position(
        Side.BUY,
        "0.01",
        "2000.00",
        sl="1990",
        tp="2020",
        strategy_id=STRATEGY_ID,
        label=make_label(STRATEGY_ID, uuid.uuid4()),
    )
    await h.start()
    try:
        assert h.engine.armed
        assert h.engine.preflight_errors == []
        assert RiskEventKind.RECONCILE_MISMATCH not in h.event_kinds()
    finally:
        await h.stop()


async def test_flat_start_arms(tmp_path: Path) -> None:
    h = FaultHarness(tmp_path)
    await h.start()
    try:
        assert h.engine.armed
        assert RiskEventKind.RECONCILE_MISMATCH not in h.event_kinds()
    finally:
        await h.stop()
