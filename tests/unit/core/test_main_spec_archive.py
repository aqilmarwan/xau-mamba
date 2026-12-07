"""main.py wiring of the SymbolSpec archive (T3.3 support): the real engine writes the spec in
force next to the recorded ticks at startup, and a new snapshot when the periodic refresh sees
a changed spec."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from engine.market_data.spec_archive import SpecArchive
from tests.fault.harness import FaultHarness


async def test_engine_archives_spec_at_startup_and_on_change(tmp_path: Path) -> None:
    h = FaultHarness(tmp_path)
    await h.start()
    try:
        spec = h.broker.spec
        archive_dir = tmp_path / "ticks" / spec.name / "spec"
        assert len(list(archive_dir.glob("spec-*.json"))) == 1
        start_ns = h.broker.now_ns

        # unchanged spec on refresh: no new snapshot
        await h.engine._refresh_spec()
        assert len(list(archive_dir.glob("spec-*.json"))) == 1

        # the broker changes the spec: refresh adopts it and snapshots it
        h.broker.advance(1_000)
        changed = spec.model_copy(
            update={"commission_per_lot_side": spec.commission_per_lot_side + Decimal(1)}
        )
        h.broker.spec = changed
        await h.engine._refresh_spec()
        assert len(list(archive_dir.glob("spec-*.json"))) == 2
        assert h.engine.market_data.spec == changed

        archive = SpecArchive(tmp_path / "ticks", spec.name)
        assert archive.at(start_ns) == spec
        assert archive.at(h.broker.now_ns) == changed
    finally:
        await h.stop()
