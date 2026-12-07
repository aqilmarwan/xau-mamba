"""DefaultRiskEngine as a whole: protocol, every check recorded, purity, determinism."""

from __future__ import annotations

import builtins
import time
from decimal import Decimal as D
from typing import Any

import pytest

from engine.contracts import RiskEngine, Side
from engine.risk import CHECK_NAMES, DefaultRiskEngine
from tests.unit.risk.factories import (
    EM_MIN,
    MIN,
    NOW,
    S,
    account,
    engine,
    fresh,
    market,
    position,
    signal,
    spec,
    tick,
    trade,
)


def test_implements_risk_engine_protocol() -> None:
    assert isinstance(engine(), RiskEngine)


def test_approved_decision_records_every_check_as_passed() -> None:
    e = engine()
    fresh(e)
    d = e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW)
    assert d.approved
    assert tuple(d.checks) == CHECK_NAMES
    assert all(d.checks.values())
    assert d.sl == D("2648.00")
    assert d.tp == D("2654.00")
    assert d.tranche_index == 0
    assert d.reasons[0] == "approved"
    assert d.reasons[-1] == "loss at SL 24.70 (19.8% of equity), margin level at SL 189.2%"


def test_rejected_decision_records_every_check_and_zero_lots() -> None:
    e = engine()
    fresh(e)
    d = e.evaluate(
        signal(), account(), [], spec(), market(connected=False, stale=True), EM_MIN, NOW
    )
    assert not d.approved
    assert d.lots == 0
    assert tuple(d.checks) == CHECK_NAMES
    assert d.checks["connected"] is False
    assert d.checks["stale_data"] is False
    # every reason is a readable line for a failed check, nothing for passed ones
    assert d.reasons == [
        "block: disconnected or reconciliation not complete",
        "block: market data flagged stale",
    ]


def test_evaluate_fails_closed_until_check_limits_has_run() -> None:
    e = engine()
    d = e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW)
    assert d.checks["limits_fresh"] is False
    assert "block: check_limits has not run yet" in d.reasons
    fresh(e, now=NOW - 6 * S)
    d = e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW)
    assert d.checks["limits_fresh"] is False
    assert "block: check_limits last ran 6.0 s ago" in d.reasons


def test_no_clock_reads_and_no_io(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("risk engine must not read the clock or do I/O")

    for name in ("time", "time_ns", "monotonic", "monotonic_ns", "perf_counter", "sleep"):
        monkeypatch.setattr(time, name, boom)
    monkeypatch.setattr(builtins, "open", boom)
    e = engine()
    trades = [trade("-1", NOW - 3 * MIN, i) for i in range(3)]
    e.check_limits(account(), trades, [position()], market(), NOW)
    e.evaluate(signal(), account(), [position()], spec(), market(), EM_MIN, NOW)


def _script(e: DefaultRiskEngine) -> list[Any]:
    out: list[Any] = []
    for i in range(30):
        now = NOW + i * 7 * S
        eq = D(125) - D(i) * D("1.3")
        acct = account(
            str(eq), ts_ns=now, margin_used=D("5.3"), margin_level_pct=eq / D("5.3") * 100
        )
        mkt = market(last_tick=tick(at=now))
        pos = [position(1, unrealized_pnl=D(i % 5 - 2))]
        trades = [trade(str(j % 3 - 1), now - (10 - j) * S, j) for j in range(i % 6)]
        out.append(e.check_limits(acct, trades, pos, mkt, now))
        side = Side.BUY if i % 4 else Side.SELL
        out.append(e.evaluate(signal(side), acct, pos, spec(), mkt, EM_MIN, now))
    return out


def test_same_inputs_same_decisions() -> None:
    assert _script(engine()) == _script(engine())


def test_check_limits_quiet_when_everything_is_fine() -> None:
    assert engine().check_limits(account(), [], [position()], market(), NOW) == ([], [])


def test_engine_without_spec_fails_closed_until_spec_known() -> None:
    from engine.config import NewsCalendar, load_risk
    from engine.contracts import RiskActionKind, RiskEventKind

    e = DefaultRiskEngine(load_risk(), NewsCalendar())
    assert isinstance(e, RiskEngine)
    assert e.spec is None
    ev, acts = e.check_limits(account(), [], [position()], market(), NOW)
    assert [(x.kind, x.message) for x in ev] == [
        (RiskEventKind.SESSION_BLOCK, "block: symbol spec not known yet")
    ]
    assert [a.kind for a in acts] == [RiskActionKind.BLOCK_ENTRIES]
    # evaluate always carries a spec; afterwards check_limits uses it
    d = e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW)
    assert d.approved, d.reasons
    assert e.check_limits(account(), [], [position()], market(), NOW + S) == ([], [])


def test_failed_check_limits_does_not_count_as_fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """If check_limits raises part-way (bad input, bug), evaluate must still fail closed on
    limits_fresh: freshness is recorded only when a check_limits call completes."""
    import engine.risk.engine as eng_mod

    e = engine()

    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("margin guard exploded")

    monkeypatch.setattr(eng_mod, "margin_guard", boom)
    with pytest.raises(RuntimeError, match="exploded"):
        e.check_limits(account(), [], [], market(), NOW)
    d = e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW)
    assert d.checks["limits_fresh"] is False
    assert "block: check_limits has not run yet" in d.reasons
    monkeypatch.undo()
    fresh(e)
    assert e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW).approved
