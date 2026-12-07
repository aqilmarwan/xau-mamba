"""BRIEF §5.3 margin-level guard."""

from __future__ import annotations

from decimal import Decimal as D

from engine.contracts import RiskActionKind, RiskEventKind, Severity
from engine.risk.margin_guard import MarginZone, check_margin_level, margin_guard, worst_position
from tests.unit.risk.factories import (
    EM_MIN,
    NOW,
    S,
    account,
    cfg,
    engine,
    fresh,
    market,
    position,
    signal,
    spec,
)

MG = cfg().margin_guard


def acct_at(level: str):  # type: ignore[no-untyped-def]
    return account(margin_used=D("100"), margin_level_pct=D(level))


def test_margin_level_below_100_blocks_entries_and_warns() -> None:
    r = margin_guard(acct_at("99.9"), [position()], MG)
    assert r.zone is MarginZone.WARN
    assert r.close_position_id is None
    c = check_margin_level(acct_at("99.9"), MG)
    assert not c.passed
    assert c.reason == "block: margin level 99.9% < 100%"

    e = engine()
    p = position()
    ev, acts = e.check_limits(acct_at("95"), [], [p], market(), NOW)
    assert [(x.kind, x.severity) for x in ev] == [(RiskEventKind.MARGIN_WARN, Severity.WARN)]
    assert [a.kind for a in acts] == [RiskActionKind.BLOCK_ENTRIES]
    d = e.evaluate(signal(), acct_at("95"), [p], spec(), market(), EM_MIN, NOW)
    assert d.checks["margin_level"] is False


def test_margin_level_exactly_100_is_allowed() -> None:
    assert margin_guard(acct_at("100"), [position()], MG).zone is MarginZone.OK
    assert check_margin_level(acct_at("100"), MG).passed


def test_margin_level_below_70_closes_worst_position() -> None:
    ps = [
        position(1, unrealized_pnl=D("-5")),
        position(2, unrealized_pnl=D("-12")),
        position(3, unrealized_pnl=D("3")),
    ]
    r = margin_guard(acct_at("69.99"), ps, MG)
    assert r.zone is MarginZone.CLOSE
    assert r.close_position_id == 2

    e = engine()
    ev, acts = e.check_limits(acct_at("65"), [], ps, market(), NOW)
    assert [x.kind for x in ev] == [RiskEventKind.MARGIN_WARN, RiskEventKind.MARGIN_CLOSE]
    assert ev[1].severity is Severity.CRITICAL
    assert ev[1].message == ("margin level 65% < 70%: closing worst position 2 (pnl -12.00)")
    assert [(a.kind, a.position_id) for a in acts] == [
        (RiskActionKind.CLOSE_POSITION, 2),
        (RiskActionKind.BLOCK_ENTRIES, None),
    ]
    # next evaluation still below 70% after position 2 is gone: close the next worst
    ev2, acts2 = e.check_limits(acct_at("68"), [], [ps[0], ps[2]], market(), NOW + S)
    assert [x.kind for x in ev2] == [RiskEventKind.MARGIN_CLOSE]
    assert acts2[0].position_id == 1


def test_margin_level_exactly_70_only_warns() -> None:
    assert margin_guard(acct_at("70"), [position()], MG).zone is MarginZone.WARN


def test_worst_position_tie_breaks_by_volume_then_id() -> None:
    a = position(5, unrealized_pnl=D("-3"), lots=D("0.02"))
    b = position(4, unrealized_pnl=D("-3"), lots=D("0.05"))
    c = position(3, unrealized_pnl=D("-3"), lots=D("0.05"))
    assert worst_position([a, b, c]) == c
    assert worst_position([]) is None


def test_no_margin_in_use_is_ok() -> None:
    assert margin_guard(account(), [], MG).zone is MarginZone.OK
    assert check_margin_level(account(), MG).reason == "margin level n/a"


def test_below_70_without_reported_positions_closes_all() -> None:
    e = engine()
    _, acts = e.check_limits(acct_at("50"), [], [], market(), NOW)
    assert [a.kind for a in acts] == [RiskActionKind.CLOSE_ALL, RiskActionKind.BLOCK_ENTRIES]


def test_margin_guard_never_waits_for_broker_stop_out() -> None:
    # anywhere in [50, 70) we act; the broker would only act at 50
    for lvl in ("69", "60", "50.01", "40"):
        assert margin_guard(acct_at(lvl), [position()], MG).zone is MarginZone.CLOSE


def test_evaluate_allowed_again_once_margin_recovers() -> None:
    e = engine()
    fresh(e)
    d = e.evaluate(signal(), account(), [], spec(), market(), EM_MIN, NOW)
    assert d.checks["margin_level"] is True
