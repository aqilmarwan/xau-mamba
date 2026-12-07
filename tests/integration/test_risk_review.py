"""Failing tests for docs/reviews/risk_review.md findings (owner: qa-verifier, T2.10).

Each test is ``xfail(strict=True)`` with the finding id and owner until the owner fixes it;
the marker is then removed (a fix makes the test XPASS, which fails ``make verify`` until the
marker goes, so the review stays in sync with the code).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from engine.config import load_risk
from engine.contracts import OrderState, OrderType, Position, RiskActionKind, Side, WorkingOrder
from tests.fakes.risk_adapter import make_risk_engine
from tests.property.test_risk_invariants import (
    MINUTE_NS,
    NOW,
    Case,
    _exact_case,
    account_for,
    approvable,
    at,
    evaluate,
)

D = Decimal
RISK = load_risk()
HOUR_NS = 60 * MINUTE_NS


# ------------------------------------------------------------------------------- R-1


def _add_case() -> tuple[Case, Position]:
    """An add: one BUY 0.02 position in profit with SL at breakeven, BUY MARKET signal."""
    base = _exact_case(D(5))  # bid 2000.00 / ask 2000.20, em 20 per 0.01, equity 125
    pos = Position(
        position_id=4242,
        side=Side.BUY,
        lots=D("0.02"),
        entry_price=D("1990.00"),
        sl=D("1990.00"),
        tp=D("2050.00"),
        unrealized_pnl=D("20.00"),
        opened_ts_ns=NOW - 10 * MINUTE_NS,
        strategy_id="exact",
        label="exact:0",
    )
    acct = account_for(D(125), [pos], D(40))
    return Case(base.spec, base.em, acct, [pos], base.market, base.signal), pos


@pytest.mark.xfail(strict=True, reason="R-1 (risk-engine): partially filled entry not working")
def test_r1_partially_filled_entry_order_blocks_adds() -> None:
    """ADR-011 'a working entry order blocks adds'; BRIEF §5.1 total margin <= budget.
    Open API links a partially filled order to its position (positionId), so the
    WorkingOrder has position_id set. It is still a working ENTRY: its unfilled remainder
    can fill later, and its margin is not in AccountState.margin_used."""
    case, pos = _add_case()
    assert approvable(case), "baseline: the add is approved with no working order"
    partial = WorkingOrder(
        broker_order_id=9001,
        client_order_id=None,
        position_id=pos.position_id,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        lots=D("0.03"),  # unfilled remainder
        price=D("1990.00"),
        sl=D("1985.00"),
        tp=D("2050.00"),
        state=OrderState.PARTIALLY_FILLED,
        ts_ns=NOW - 10 * MINUTE_NS,
    )
    engine = make_risk_engine(RISK, case.spec)
    engine.check_limits(
        case.account, [], case.positions, case.market, NOW, working_orders=[partial]
    )
    d = engine.evaluate(
        case.signal,
        case.account,
        case.positions,
        case.spec,
        case.market,
        case.em,
        NOW,
        working_orders=[partial],
    )
    assert not d.approved, d.reasons


def _partial_entry(pos: Position) -> WorkingOrder:
    return WorkingOrder(
        broker_order_id=9001,
        client_order_id=None,
        position_id=pos.position_id,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        lots=D("0.03"),
        price=D("1990.00"),
        sl=D("1985.00"),
        tp=D("2050.00"),
        state=OrderState.PARTIALLY_FILLED,
        ts_ns=NOW - 10 * MINUTE_NS,
    )


@pytest.mark.xfail(strict=True, reason="R-1 (risk-engine): partial remainder not cancelled")
def test_r1_daily_lock_cancels_a_partially_filled_entry() -> None:
    """BRIEF §5.2 daily limit: close EVERYTHING. The unfilled remainder of a partially
    filled entry must be cancelled too, or it can still fill during the lock (ADR-011:
    CANCEL_ALL fires on a daily lock)."""
    case, pos = _add_case()
    hit = account_for(D(90), [pos], D(40), start=D(125), day_start=D(125), peak=D(125))
    engine = make_risk_engine(RISK, case.spec)
    _, actions = engine.check_limits(
        hit, [], [pos], case.market, NOW, working_orders=[_partial_entry(pos)]
    )
    kinds = {a.kind for a in actions}
    assert RiskActionKind.CLOSE_ALL in kinds
    assert RiskActionKind.CANCEL_ALL in kinds


# ------------------------------------------------------------------------------- R-2

# Test spec schedule: daily break 22:00-23:00 UTC. NOW = Wednesday 12:00 UTC.
BREACH = NOW + 2 * HOUR_NS  # Wed 14:00, trading day D
REOPEN = NOW + 11 * HOUR_NS  # Wed 23:00, trading day D+1 starts
PROBE = REOPEN + 15 * MINUTE_NS  # Wed 23:15, past the 10-min post-break buffer


@pytest.mark.xfail(strict=True, reason="R-2 (risk-engine): stale pre-boundary account re-locks")
def test_r2_daily_lock_is_not_relatched_by_a_pre_boundary_account() -> None:
    """BRIEF §5.2: after the daily limit, no entries until the NEXT trading day. At the
    reopen, the first check_limits can still see an AccountState from before the boundary
    (day_start_equity not rolled yet, e.g. taken at 22:59:58, within the 5 s freshness).
    That snapshot must not latch a brand-new lock for the whole of day D+1."""
    base = _exact_case(D(5))
    engine = make_risk_engine(RISK, base.spec)
    hit = account_for(D(90), [], D(0), start=D(125), day_start=D(125), peak=D(125))  # -28%
    at_breach = at(base, BREACH, account=hit)
    engine.check_limits(at_breach.account, [], [], at_breach.market, BREACH)

    # First call after the reopen with a snapshot from 2 s before the boundary.
    stale = hit.model_copy(update={"ts_ns": REOPEN - 2 * 10**9})
    engine.check_limits(stale, [], [], at(base, REOPEN + 10**9).market, REOPEN + 10**9)

    # The portfolio rolls day_start_equity at the boundary: equity 90 is the new day start.
    rolled = account_for(D(90), [], D(0), start=D(125), day_start=D(90), peak=D(125))
    new_day = at(base, PROBE, account=rolled)
    assert approvable(new_day, PROBE), "baseline: day D+1 state is approved on a fresh engine"
    assert evaluate(engine, new_day, PROBE).approved
