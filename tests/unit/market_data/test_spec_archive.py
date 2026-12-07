from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from engine.bus import Bus
from engine.market_data.service import MarketDataService
from engine.market_data.spec_archive import SpecArchive
from tests.fakes.fake_broker import FakeBroker
from tests.fakes.specs import xauusd_spec


def test_snapshots_only_on_change_and_lookup_by_time(tmp_path: Path) -> None:
    arch = SpecArchive(tmp_path, "XAUUSD")
    s1 = xauusd_spec()
    s2 = s1.model_copy(update={"commission_per_lot_side": Decimal("4.00")})
    p1 = arch.record(s1, 100)
    assert p1 is not None
    assert p1.name == "spec-100.json"
    assert arch.record(s1, 200) is None  # unchanged: no new file
    assert arch.record(s2, 300) is not None
    assert arch.at(50) is None
    assert arch.at(100) == s1
    assert arch.at(299) == s1
    assert arch.at(10**19) == s2
    # a restart continues from the newest snapshot (no duplicate on an unchanged spec)
    again = SpecArchive(tmp_path, "XAUUSD")
    assert again.record(s2, 400) is None
    assert sorted(p.name for p in (tmp_path / "XAUUSD" / "spec").iterdir()) == [
        "spec-100.json",
        "spec-300.json",
    ]


def test_market_data_service_archives_start_and_refresh(tmp_path: Path) -> None:
    broker = FakeBroker()
    arch = SpecArchive(tmp_path, "XAUUSD")
    t = iter([10, 20, 30])
    svc = MarketDataService(
        broker,
        Bus(),
        spec=broker.spec,
        timeframes=["5s"],
        spec_archive=arch,
        clock_ns=lambda: next(t),
    )
    assert arch.at(10) == broker.spec
    svc.update_spec(broker.spec)  # unchanged
    changed = broker.spec.model_copy(update={"max_lots": Decimal(10)})
    svc.update_spec(changed)
    assert svc.spec == changed
    assert arch.at(30) == changed
    assert len(list((tmp_path / "XAUUSD" / "spec").glob("spec-*.json"))) == 2
