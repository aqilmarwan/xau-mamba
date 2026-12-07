"""Risk invariants from BRIEF §5, tested as properties (owner: qa-verifier, T1.19).

Written from BRIEF §5 and CONTRACTS only, BEFORE reading ``engine/risk``, so the
implementer's reading of the BRIEF cannot leak into these checks. Every test goes through the
``RiskEngine`` protocol (CONTRACTS §5) built by ``risk_adapter.make_risk_engine`` from the
locked ``config/risk.yaml``.

Interpretations of the BRIEF made here (raise with the lead if risk-engine disagrees):
- "Entry price" for a MARKET order is the ask (BUY) / bid (SELL); for LIMIT/STOP it is the
  order price. The SL must be strictly on the losing side of it and the TP on the winning side.
- Worst-case loss at SL = (|entry - SL| + slippage_buffer) x contract_size x lots + round-trip
  commission (both sides are paid when the SL closes the trade), each side being
  max(rate x lots, min_commission_per_side) (ADR-014). The spread is already inside
  the entry for MARKET orders. This is the true loss; BRIEF §5.1 requires it <= 20% of equity.
- Tranche k (0-based) applies to the entry made while k positions are open.
- Kill thresholds are inclusive: equity exactly at -40% from peak / -50% from start fires.
- "Worst position" for the 70% guard = the most negative unrealised P&L.

Wiring (ADR-011): ``check_limits`` runs on the same state right before every ``evaluate``.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from engine.config import load_risk
from engine.contracts import (
    AccountState,
    ClosedTrade,
    MarketState,
    OrderState,
    OrderType,
    Position,
    RiskAction,
    RiskActionKind,
    RiskDecision,
    RiskEngine,
    RiskEvent,
    RiskEventKind,
    Side,
    Signal,
    SymbolSpec,
    Tick,
    WorkingOrder,
)
from tests.fakes.factories import make_intent
from tests.fakes.fake_broker import FakeBroker
from tests.fakes.risk_adapter import make_risk_engine
from tests.fakes.specs import WEDNESDAY_NOON_NS, xauusd_spec

D = Decimal
CENT = D("0.01")
RISK = load_risk()
NOW = WEDNESDAY_NOON_NS
MINUTE_NS = 60 * 10**9

# Deterministic in `make verify` (no flakiness); set HYPOTHESIS_EXPLORE=1 to search randomly.
_EXPLORE = os.environ.get("HYPOTHESIS_EXPLORE") == "1"
PROPS = settings(
    max_examples=500 if _EXPLORE else 150,
    derandomize=not _EXPLORE,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)


# =============================================================================== builders


@dataclass(frozen=True)
class Case:
    spec: SymbolSpec
    em: Decimal  # expected margin per min lot
    account: AccountState
    positions: list[Position]
    market: MarketState
    signal: Signal

    @property
    def bid(self) -> Decimal:
        assert self.market.last_tick is not None
        return self.market.last_tick.bid

    @property
    def ask(self) -> Decimal:
        assert self.market.last_tick is not None
        return self.market.last_tick.ask

    def entry(self) -> Decimal:
        s = self.signal
        if s.order_type is OrderType.MARKET:
            return self.ask if s.side is Side.BUY else self.bid
        assert s.limit_price is not None
        return s.limit_price

    def new_margin(self, lots: Decimal) -> Decimal:
        return lots / self.spec.min_lots * self.em


def evaluate(
    engine: RiskEngine, c: Case, now_ns: int = NOW, closed: Sequence[ClosedTrade] = ()
) -> RiskDecision:
    """Wiring per ADR-011: check_limits on the same state right before evaluate."""
    engine.check_limits(c.account, closed, c.positions, c.market, now_ns)
    return engine.evaluate(c.signal, c.account, c.positions, c.spec, c.market, c.em, now_ns)


def approvable(c: Case, now_ns: int = NOW) -> bool:
    """Differential baseline: the case is approved on a fresh engine."""
    return evaluate(make_risk_engine(RISK, c.spec), c, now_ns).approved


def at(c: Case, now_ns: int, *, account: AccountState | None = None) -> Case:
    """The same case observed at ``now_ns``: fresh account, tick and signal timestamps."""
    acct = (account or c.account).model_copy(update={"ts_ns": now_ns})
    tick = c.market.last_tick
    assert tick is not None
    seen = now_ns - 100_000_000
    fresh = tick.model_copy(update={"ts_ns": seen, "recv_ts_ns": seen})
    market = c.market.model_copy(update={"last_tick": fresh})
    signal = c.signal.model_copy(update={"ts_ns": now_ns - 1})
    return Case(c.spec, c.em, acct, c.positions, market, signal)


def commission(spec: SymbolSpec, lots: Decimal) -> Decimal:
    """Per side: max(rate x lots, min_commission_per_side) (ADR-014)."""
    fee = spec.commission_per_lot_side * lots
    if spec.min_commission_per_side is not None:
        fee = max(fee, spec.min_commission_per_side)
    return fee


def em_for(spec: SymbolSpec, price: Decimal, leverage: int) -> Decimal:
    return max(
        CENT, (spec.min_lots * spec.contract_size * price / leverage).quantize(CENT, ROUND_UP)
    )


def market_state(
    bid: Decimal, ask: Decimal, *, stale: bool = False, connected: bool = True
) -> MarketState:
    tick = Tick(ts_ns=NOW - 100_000_000, recv_ts_ns=NOW - 100_000_000, bid=bid, ask=ask)
    return MarketState(last_tick=tick, spread=ask - bid, stale=stale, connected=connected)


def account_for(
    equity: Decimal,
    positions: Sequence[Position],
    margin_used: Decimal,
    *,
    start: Decimal | None = None,
    day_start: Decimal | None = None,
    peak: Decimal | None = None,
) -> AccountState:
    upnl = sum((p.unrealized_pnl for p in positions), D(0))
    level = (equity / margin_used * 100).quantize(CENT) if positions and margin_used > 0 else None
    return AccountState(
        ts_ns=NOW,
        balance=equity - upnl,
        equity=equity,
        margin_used=margin_used,
        free_margin=equity - margin_used,
        margin_level_pct=level,
        start_capital=start if start is not None else equity,
        day_start_equity=day_start if day_start is not None else equity,
        peak_equity=peak if peak is not None else max(equity, start or equity),
    )


SPEC_VARIANTS = [
    # (min, step, max): typical, coarse step, min above step, tiny max
    (D("0.01"), D("0.01"), D(50)),
    (D("0.10"), D("0.10"), D(50)),
    (D("0.02"), D("0.01"), D(50)),
    (D("0.01"), D("0.01"), D("0.05")),
]

prices = st.decimals(D(1500), D(4000), places=2)
spreads = st.decimals(D("0.05"), RISK.filters.max_spread - D("0.05"), places=2)
equities = st.decimals(D(20), D(100_000), places=2)
distances = st.decimals(D("0.50"), D(100), places=2)
sides = st.sampled_from([Side.BUY, Side.SELL])
ANY_COUNT = st.integers(0, 3)


@st.composite
def specs(draw: st.DrawFn) -> tuple[SymbolSpec, int]:
    lo, step, hi = draw(st.sampled_from(SPEC_VARIANTS))
    leverage = draw(st.sampled_from([20, 50, 100, 200, 500]))
    commission = draw(st.sampled_from([D(0), D("3.50"), D(7)]))
    min_commission = draw(st.sampled_from([None, D("0.10"), D("0.50"), D(2)]))
    spec = xauusd_spec(
        leverage=leverage,
        min_lots=lo,
        step_lots=step,
        max_lots=hi,
        commission_per_lot_side=commission,
        min_commission_per_side=min_commission,
    )
    return spec, leverage


@st.composite
def signals(
    draw: st.DrawFn, side: Side, bid: Decimal, ask: Decimal, *, valid_stops: bool = True
) -> Signal:
    order_type = draw(st.sampled_from([OrderType.MARKET, OrderType.LIMIT]))
    if order_type is OrderType.MARKET:
        entry, limit = (ask if side is Side.BUY else bid), None
    else:
        away = draw(st.integers(0, 500)) * CENT
        entry = bid - away if side is Side.BUY else ask + away
        limit = entry
    sl_d, tp_d = draw(distances), draw(distances)
    sign = side.sign
    if valid_stops:
        sl, tp = entry - sign * sl_d, entry + sign * tp_d
    else:
        bad = draw(st.sampled_from(["sl_wrong", "tp_wrong", "sl_at_entry", "tp_at_entry"]))
        sl, tp = entry - sign * sl_d, entry + sign * tp_d
        if bad == "sl_wrong":
            sl = entry + sign * sl_d
        elif bad == "tp_wrong":
            tp = entry - sign * tp_d
        elif bad == "sl_at_entry":
            sl = entry
        else:
            tp = entry
    return Signal(
        strategy_id="prop",
        ts_ns=NOW - 1,
        side=side,
        order_type=order_type,
        limit_price=limit,
        sl=sl,
        tp=tp,
        ttl_ms=30_000,
        confidence=0.5,
        reason="property",
    )


@st.composite
def positions_for(
    draw: st.DrawFn,
    spec: SymbolSpec,
    side: Side,
    bid: Decimal,
    ask: Decimal,
    count: int,
    *,
    qualifying: bool | None,
) -> list[Position]:
    """``count`` positions on ``side``. qualifying=True: all in profit with SL at breakeven
    or better; False: at least one is not; None: anything."""
    mark = bid if side is Side.BUY else ask
    sign = side.sign
    out: list[Position] = []
    bad_index = draw(st.integers(0, count - 1)) if (qualifying is False and count) else -1
    for i in range(count):
        lo_n = int(spec.min_lots / spec.step_lots)
        n = draw(st.integers(lo_n, min(lo_n + 20, int(spec.max_lots / spec.step_lots))))
        lots = n * spec.step_lots
        good = qualifying is True or (qualifying is False and i != bad_index)
        if qualifying is None:
            good = draw(st.booleans())
        if good:
            profit = draw(st.integers(1, 2000)) * CENT
            entry = mark - sign * profit
            sl = entry + sign * draw(st.integers(0, int(profit / CENT) - 1)) * CENT
        else:
            flaw = draw(st.sampled_from(["losing", "sl_below_be", "no_sl"]))
            move = draw(st.integers(1, 2000)) * CENT
            if flaw == "losing":
                entry = mark + sign * draw(st.integers(0, 2000)) * CENT
                sl = entry - sign * move
            else:
                entry = mark - sign * move
                sl = entry - sign * draw(st.integers(1, 500)) * CENT
        upnl = ((mark - entry) * sign * lots * spec.contract_size).quantize(CENT)
        out.append(
            Position(
                position_id=1000 + i,
                side=side,
                lots=lots,
                entry_price=entry,
                sl=None if (not good and flaw == "no_sl") else sl,
                tp=entry + sign * D(50),
                unrealized_pnl=upnl,
                opened_ts_ns=NOW - (count - i) * MINUTE_NS,
                strategy_id="prop",
            )
        )
    return out


@st.composite
def cases(
    draw: st.DrawFn,
    *,
    n_positions: st.SearchStrategy[int] = ANY_COUNT,
    qualifying: bool | None = None,
    same_side: bool = True,
    valid_stops: bool = True,
) -> Case:
    spec, leverage = draw(specs())
    mid = draw(prices)
    spread = draw(spreads)
    bid = mid
    ask = mid + spread
    em = em_for(spec, ask, leverage)
    side = draw(sides)
    count = draw(n_positions)
    pos_side = side if same_side else side.opposite
    positions = draw(positions_for(spec, pos_side, bid, ask, count, qualifying=qualifying))
    margin_used = sum((p.lots / spec.min_lots * em for p in positions), D(0))
    equity = draw(equities)
    account = account_for(equity, positions, margin_used)
    signal = draw(signals(side, bid, ask, valid_stops=valid_stops))
    return Case(spec, em, account, positions, market_state(bid, ask), signal)


# =========================================================================== §5.1 rules


@PROPS
@given(c=cases())
def test_approved_decisions_carry_the_signal_sl_and_tp(c: Case) -> None:
    """BRIEF §5.1, §12: every entry carries an SL and a TP attached at placement."""
    d = evaluate(make_risk_engine(RISK, c.spec), c)
    if d.approved:
        assert d.sl == c.signal.sl
        assert d.tp == c.signal.tp
        assert d.lots > 0


@PROPS
@given(
    c=cases(),
    bad=st.sampled_from(["sl_wrong", "tp_wrong", "sl_at_entry", "tp_at_entry"]),
)
def test_sl_or_tp_on_the_wrong_side_is_never_approved(c: Case, bad: str) -> None:
    """BRIEF §5.1: an SL above a BUY entry (or at it) protects nothing: no naked orders.
    Differential: the same signal with correct stops is approved."""
    assume(approvable(c))
    e, sig, sign = c.entry(), c.signal, c.signal.side.sign
    update = {
        "sl_wrong": {"sl": e + sign * abs(e - sig.sl)},
        "tp_wrong": {"tp": e - sign * abs(sig.tp - e)},
        "sl_at_entry": {"sl": e},
        "tp_at_entry": {"tp": e},
    }[bad]
    broken = Case(c.spec, c.em, c.account, c.positions, c.market, sig.model_copy(update=update))
    d = evaluate(make_risk_engine(RISK, c.spec), broken)
    assert not d.approved
    assert d.reasons


@PROPS
@given(c=cases())
def test_volume_is_a_valid_step_multiple_or_the_trade_is_skipped(c: Case) -> None:
    """BRIEF §5.1: round down to the step; respect min and max volume; else skip and log."""
    d = evaluate(make_risk_engine(RISK, c.spec), c)
    if d.approved:
        assert c.spec.min_lots <= d.lots <= c.spec.max_lots
        assert d.lots % c.spec.step_lots == 0
    else:
        assert d.reasons, "a skipped trade must say why (BRIEF §5.1 'log why')"


@PROPS
@given(c=cases())
def test_total_margin_never_exceeds_the_budget(c: Case) -> None:
    """BRIEF §5.1: margin_budget = equity x margin_usage; total margin never exceeds it."""
    d = evaluate(make_risk_engine(RISK, c.spec), c)
    if d.approved:
        budget = c.account.equity * RISK.sizing.margin_usage
        assert c.account.margin_used + c.new_margin(d.lots) <= budget


@PROPS
@given(c=cases(qualifying=True))
def test_entry_k_uses_at_most_tranche_k(c: Case) -> None:
    """BRIEF §5.1: the budget is split in tranches; the first entry uses tranche 1."""
    d = evaluate(make_risk_engine(RISK, c.spec), c)
    k = len(c.positions)
    if d.approved:
        assert k < len(RISK.sizing.tranches)
        budget = c.account.equity * RISK.sizing.margin_usage
        assert c.new_margin(d.lots) <= budget * RISK.sizing.tranches[k]


@PROPS
@given(c=cases())
def test_loss_at_sl_is_within_the_per_trade_limit(c: Case) -> None:
    """BRIEF §5.1/§5.2: loss at SL (+ slippage buffer + commission) <= 20% of equity."""
    d = evaluate(make_risk_engine(RISK, c.spec), c)
    if d.approved:
        limit = RISK.per_trade.max_loss_per_trade_pct * c.account.equity
        dist = abs(c.entry() - c.signal.sl)
        cs = c.spec.contract_size
        # The SL distance alone must fit (sound lower bound of any cost model).
        assert dist * cs * d.lots <= limit
        loss = (dist + RISK.per_trade.slippage_buffer_points) * cs * d.lots
        loss += 2 * commission(c.spec, d.lots)
        assert loss <= limit


@PROPS
@given(c=cases(n_positions=st.just(0)))
def test_sl_is_hit_before_the_broker_stop_out(c: Case) -> None:
    """BRIEF §5.1: the SL must be clearly inside the stop-out distance (50% margin level)."""
    d = evaluate(make_risk_engine(RISK, c.spec), c)
    if d.approved:
        dist = abs(c.entry() - c.signal.sl) + RISK.per_trade.slippage_buffer_points
        loss = dist * c.spec.contract_size * d.lots + 2 * commission(c.spec, d.lots)
        level_at_sl = (c.account.equity - loss) / c.new_margin(d.lots) * 100
        assert level_at_sl > 50


# ===================================================================== §5.1 / §5.2 adds


def _with_positions(c: Case, positions: list[Position]) -> Case:
    used = sum((p.lots / c.spec.min_lots * c.em for p in positions), D(0))
    acct = account_for(c.account.equity, positions, used)
    return Case(c.spec, c.em, acct, positions, c.market, c.signal)


def _mirror(p: Position) -> Position:
    """The same position on the other side (same lots, P&L and protection distances)."""
    return p.model_copy(
        update={
            "side": p.side.opposite,
            "sl": None if p.sl is None else 2 * p.entry_price - p.sl,
            "tp": None if p.tp is None else 2 * p.entry_price - p.tp,
        }
    )


@PROPS
@given(c=cases(n_positions=st.integers(1, 2), qualifying=True), which=st.integers(0, 1))
def test_never_opposite_direction(c: Case, which: int) -> None:
    """BRIEF §2, §5.1: all positions in one direction, no hedging. Differential: the add is
    approved while the open position is on the signal's side; mirrored, it is refused."""
    assume(approvable(c))
    k = which % len(c.positions)
    flipped = [_mirror(p) if i == k else p for i, p in enumerate(c.positions)]
    assert not evaluate(make_risk_engine(RISK, c.spec), _with_positions(c, flipped)).approved


@PROPS
@given(
    c=cases(n_positions=st.integers(1, 2), qualifying=True),
    which=st.integers(0, 1),
    flaw=st.sampled_from(["flat", "losing", "sl_below_be", "no_sl"]),
)
def test_add_requires_all_in_profit_with_sl_at_breakeven(c: Case, which: int, flaw: str) -> None:
    """BRIEF §5.1: an add only if EVERY open position is in profit with SL >= breakeven.
    Differential: approved while all qualify; refused once one of them does not."""
    assume(approvable(c))
    k = which % len(c.positions)
    p = c.positions[k]
    sign = p.side.sign
    updates: dict[str, dict[str, object]] = {
        "flat": {"unrealized_pnl": D(0)},
        "losing": {"unrealized_pnl": -abs(p.unrealized_pnl) - CENT},
        "sl_below_be": {"sl": p.entry_price - sign * CENT},
        "no_sl": {"sl": None},
    }
    update = updates[flaw]
    broken = [q.model_copy(update=update) if i == k else q for i, q in enumerate(c.positions)]
    assert not evaluate(make_risk_engine(RISK, c.spec), _with_positions(c, broken)).approved


@PROPS
@given(c=cases(n_positions=st.just(RISK.sizing.max_positions - 1), qualifying=True))
def test_max_open_positions_blocks_new_entries(c: Case) -> None:
    """BRIEF §5.2: max open positions 3 -> block new entries. Differential: the add is
    approved with 2 open; with a third (copy of a qualifying one) it is refused."""
    assume(approvable(c))
    third = c.positions[0].model_copy(update={"position_id": 1999, "lots": c.spec.min_lots})
    full = _with_positions(c, [*c.positions, third])
    assert not evaluate(make_risk_engine(RISK, c.spec), full).approved


# ======================================================================== §5.4 filters


@PROPS
@given(c=cases(), extra=st.decimals(CENT, D("0.50"), places=2))
def test_spread_above_max_blocks_entry(c: Case, extra: Decimal) -> None:
    """BRIEF §5.4: no entry if the spread is above max_spread. Differential: the same entry
    price with a normal spread is approved (the entry side of the book is kept fixed)."""
    assume(approvable(c))
    wide_spread = RISK.filters.max_spread + extra
    if c.signal.side is Side.BUY:
        bid, ask = c.ask - wide_spread, c.ask
    else:
        bid, ask = c.bid, c.bid + wide_spread
    wide = Case(c.spec, c.em, c.account, c.positions, market_state(bid, ask), c.signal)
    assert not evaluate(make_risk_engine(RISK, c.spec), wide).approved


@PROPS
@given(
    c=cases(),
    fault=st.sampled_from([(True, True), (False, False), (True, False)]),
)
def test_stale_or_disconnected_blocks_entry(c: Case, fault: tuple[bool, bool]) -> None:
    """BRIEF §5.4: stale data or a disconnected link -> no new orders (differential)."""
    assume(approvable(c))
    stale, connected = fault
    market = c.market.model_copy(update={"stale": stale, "connected": connected})
    blocked = Case(c.spec, c.em, c.account, c.positions, market, c.signal)
    assert not evaluate(make_risk_engine(RISK, c.spec), blocked).approved


# ===================================================================== §5.2 loss limits


def actions_of(result: tuple[list[RiskEvent], list[RiskAction]]) -> set[RiskActionKind]:
    return {a.kind for a in result[1]}


def events_of(result: tuple[list[RiskEvent], list[RiskAction]]) -> set[RiskEventKind]:
    return {e.kind for e in result[0]}


@PROPS
@given(peak=equities, dd=st.decimals(RISK.limits.trailing_dd_kill_pct, D("0.99"), places=4))
def test_trailing_drawdown_fires_the_kill_switch(peak: Decimal, dd: Decimal) -> None:
    """BRIEF §5.2: trailing drawdown from peak -40% -> kill switch (inclusive)."""
    equity = (peak * (1 - dd)).quantize(CENT, ROUND_DOWN)  # at or beyond the threshold
    assume(equity > 0)
    acct = account_for(equity, [], D(0), start=equity, day_start=equity, peak=peak)
    res = make_risk_engine(RISK).check_limits(
        acct, [], [], market_state(D(2650), D("2650.20")), NOW
    )
    assert RiskActionKind.KILL in actions_of(res)
    assert RiskEventKind.TRAILING_DD_KILL in events_of(res)


@PROPS
@given(start=equities, loss=st.decimals(RISK.limits.hard_loss_kill_pct, D("0.99"), places=4))
def test_hard_loss_from_start_fires_the_kill_switch(start: Decimal, loss: Decimal) -> None:
    """BRIEF §5.2: -50% from starting capital -> kill switch (inclusive)."""
    equity = (start * (1 - loss)).quantize(CENT, ROUND_DOWN)
    assume(equity > 0)
    acct = account_for(equity, [], D(0), start=start, day_start=equity, peak=start)
    res = make_risk_engine(RISK).check_limits(
        acct, [], [], market_state(D(2650), D("2650.20")), NOW
    )
    assert RiskActionKind.KILL in actions_of(res)
    assert RiskEventKind.HARD_LOSS_KILL in events_of(res)


@pytest.mark.parametrize(
    ("start", "peak", "equity", "kind"),
    [
        (D(100), D(200), D(120), RiskEventKind.TRAILING_DD_KILL),  # exactly -40% from peak
        (D(200), D(200), D(100), RiskEventKind.HARD_LOSS_KILL),  # exactly -50% from start
    ],
)
def test_kill_thresholds_are_inclusive(
    start: Decimal, peak: Decimal, equity: Decimal, kind: RiskEventKind
) -> None:
    acct = account_for(equity, [], D(0), start=start, day_start=equity, peak=peak)
    res = make_risk_engine(RISK).check_limits(
        acct, [], [], market_state(D(2650), D("2650.20")), NOW
    )
    assert RiskActionKind.KILL in actions_of(res)
    assert kind in events_of(res)


@PROPS
@given(
    start=equities,
    up=st.decimals(D(0), D(3), places=2),
    dd=st.decimals(D(0), D("0.20"), places=4),
)
def test_no_kill_and_no_close_when_healthy(start: Decimal, up: Decimal, dd: Decimal) -> None:
    """Above every threshold and with no positions, nothing is closed or killed."""
    peak = (start * (1 + up)).quantize(CENT)
    equity = (peak * (1 - dd)).quantize(CENT, ROUND_UP)
    assume(equity > start * (1 - RISK.limits.hard_loss_kill_pct))
    acct = account_for(equity, [], D(0), start=start, day_start=equity, peak=peak)
    res = make_risk_engine(RISK).check_limits(
        acct, [], [], market_state(D(2650), D("2650.20")), NOW
    )
    assert actions_of(res).isdisjoint(
        {RiskActionKind.KILL, RiskActionKind.CLOSE_ALL, RiskActionKind.CLOSE_POSITION}
    )


def _working_entry(side: Side, bid: Decimal) -> WorkingOrder:
    sign = side.sign
    price = bid - sign * D(5)
    return WorkingOrder(
        broker_order_id=777,
        client_order_id=None,
        position_id=None,
        side=side,
        order_type=OrderType.LIMIT,
        lots=D("0.01"),
        price=price,
        sl=price - sign * D(10),
        tp=price + sign * D(10),
        state=OrderState.ACCEPTED,
        ts_ns=NOW - MINUTE_NS,
    )


@PROPS
@given(
    c=cases(),
    loss=st.decimals(RISK.limits.daily_loss_pct, D("0.39"), places=4),
    with_order=st.booleans(),
)
def test_daily_limit_flattens_and_blocks(c: Case, loss: Decimal, with_order: bool) -> None:
    """BRIEF §5.2: -25% of start-of-day equity -> close everything, no new entries.
    ADR-011: CANCEL_ALL fires on a daily lock (when there is something to cancel)."""
    day_start = c.account.equity
    equity = (day_start * (1 - loss)).quantize(CENT, ROUND_DOWN)
    acct = account_for(
        equity,
        c.positions,
        c.account.margin_used,
        start=day_start,
        day_start=day_start,
        peak=day_start,
    )
    orders = [_working_entry(c.signal.side, c.bid)] if with_order else []
    engine = make_risk_engine(RISK, c.spec)
    res = engine.check_limits(acct, [], c.positions, c.market, NOW, working_orders=orders)
    acts = actions_of(res)
    closes = {a.position_id for a in res[1] if a.kind is RiskActionKind.CLOSE_POSITION}
    assert RiskEventKind.DAILY_LIMIT in events_of(res)
    if RiskActionKind.KILL not in acts:
        assert RiskActionKind.BLOCK_ENTRIES in acts
        if c.positions:
            assert RiskActionKind.CLOSE_ALL in acts or closes >= {
                p.position_id for p in c.positions
            }
        if orders:
            assert RiskActionKind.CANCEL_ALL in acts
    case = Case(c.spec, c.em, acct, c.positions, c.market, c.signal)
    assert not evaluate(engine, case, NOW).approved


@pytest.mark.parametrize("later_min", [1, 60])
def test_daily_lock_persists_after_equity_recovers(later_min: int) -> None:
    """BRIEF §5.2: after the daily limit, no new entries until the next trading day, even if
    equity recovers. Differential: the recovered state is approved on a fresh engine."""
    base = _exact_case(D(5))
    later = NOW + later_min * MINUTE_NS
    assert approvable(at(base, later), later)
    engine = make_risk_engine(RISK, base.spec)
    hit = account_for(D(90), [], D(0), start=D(125), day_start=D(125), peak=D(125))  # -28%
    res = engine.check_limits(hit, [], [], base.market, NOW)
    assert RiskEventKind.DAILY_LIMIT in events_of(res)
    assert not evaluate(engine, at(base, later), later).approved


def _loss(i: int, n: int) -> ClosedTrade:
    """The i-th of n losing trades; the last one closes exactly at NOW."""
    t = NOW - (n - 1 - i) * MINUTE_NS
    return ClosedTrade(
        position_id=500 + i,
        strategy_id="prop",
        side=Side.BUY,
        lots=D("0.01"),
        entry=D(2650),
        exit=D(2645),
        pnl_gross=D(-5),
        costs=D("0.07"),
        pnl_net=D("-5.07"),
        opened_ts_ns=t - MINUTE_NS,
        closed_ts_ns=t,
    )


@pytest.mark.parametrize("minutes", [0, 1, 15, RISK.limits.cooldown_minutes - 1])
def test_consecutive_losses_start_a_cooldown(minutes: int) -> None:
    """BRIEF §5.2: 3 consecutive losses -> 30-minute cooldown (no new entries).
    Differential: the same fresh state is approved without the losses."""
    base = _exact_case(D(5))
    later = NOW + minutes * MINUTE_NS
    assert approvable(at(base, later), later)
    engine = make_risk_engine(RISK, base.spec)
    n = RISK.limits.consecutive_losses
    losses = [_loss(i, n) for i in range(n)]
    res = engine.check_limits(base.account, losses, [], base.market, NOW)
    assert RiskEventKind.COOLDOWN in events_of(res)
    assert not evaluate(engine, at(base, later), later, losses).approved


def test_cooldown_ends_after_its_duration() -> None:
    """BRIEF §5.2: the cooldown is 30 minutes, not a lock: entries resume afterwards."""
    base = _exact_case(D(5))
    engine = make_risk_engine(RISK, base.spec)
    n = RISK.limits.consecutive_losses
    losses = [_loss(i, n) for i in range(n)]
    engine.check_limits(base.account, losses, [], base.market, NOW)
    later = NOW + (RISK.limits.cooldown_minutes + 1) * MINUTE_NS
    assert evaluate(engine, at(base, later), later, losses).approved


def test_fewer_losses_than_the_limit_do_not_cool_down() -> None:
    base = _exact_case(D(5))
    engine = make_risk_engine(RISK, base.spec)
    n = RISK.limits.consecutive_losses - 1
    res = engine.check_limits(base.account, [_loss(i, n) for i in range(n)], [], base.market, NOW)
    assert RiskEventKind.COOLDOWN not in events_of(res)


def _closed(pid: int, close_ns: int, net: Decimal) -> ClosedTrade:
    gross = net + D("0.07")
    return ClosedTrade(
        position_id=pid,
        strategy_id="prop",
        side=Side.BUY,
        lots=D("0.01"),
        entry=D(2000),
        exit=D(2000) + gross,
        pnl_gross=gross,
        costs=D("0.07"),
        pnl_net=net,
        opened_ts_ns=close_ns - MINUTE_NS,
        closed_ts_ns=close_ns,
    )


HOUR_NS = 60 * MINUTE_NS
# The test spec's daily break is 22:00-23:00 UTC; NOW is Wednesday 12:00 UTC.
BEFORE_BREAK = NOW + 9 * HOUR_NS + 40 * MINUTE_NS  # Wed 21:40, trading day D
AFTER_REOPEN = NOW + 11 * HOUR_NS + 10 * MINUTE_NS  # Wed 23:10, trading day D+1


@pytest.mark.parametrize("win_first", [False, True])
def test_loss_streak_spans_the_daily_break(win_first: bool) -> None:
    """BRIEF §5.2: 'consecutive losses: 3 -> 30-minute cooldown' has no daily reset.
    L, L before the daily break and L after the reopen are 3 consecutive losses, even though
    each check_limits call only receives that trading day's trades (CONTRACTS §5).
    Control: a win after the reopen breaks the streak. Differential: the same fresh state is
    approved on an engine that never saw the losses."""
    base = _exact_case(D(5))
    probe = AFTER_REOPEN + 10 * MINUTE_NS  # 23:20, past the 10-min post-break buffer
    assert approvable(at(base, probe), probe)

    engine = make_risk_engine(RISK, base.spec)
    day_d = [_closed(601, BEFORE_BREAK, D(-5)), _closed(602, BEFORE_BREAK + MINUTE_NS, D(-5))]
    t1 = BEFORE_BREAK + 2 * MINUTE_NS
    res = engine.check_limits(at(base, t1).account, day_d, [], at(base, t1).market, t1)
    assert RiskEventKind.COOLDOWN not in events_of(res)

    day_d1 = [_closed(603, AFTER_REOPEN - 5 * MINUTE_NS, D(5))] if win_first else []  # 23:05
    day_d1.append(_closed(604, AFTER_REOPEN, D(-5)))
    now_d1 = at(base, AFTER_REOPEN)
    res = engine.check_limits(now_d1.account, day_d1, [], now_d1.market, AFTER_REOPEN)
    if win_first:
        assert RiskEventKind.COOLDOWN not in events_of(res)
        assert evaluate(engine, at(base, probe), probe, day_d1).approved
    else:
        assert RiskEventKind.COOLDOWN in events_of(res)
        assert not evaluate(engine, at(base, probe), probe, day_d1).approved


# ===================================================================== §5.3 margin guard


@st.composite
def margin_cases(
    draw: st.DrawFn, lo: Decimal, hi: Decimal
) -> tuple[AccountState, list[Position], Case]:
    c = draw(cases(n_positions=st.integers(1, 3)))
    used = c.account.margin_used
    level = draw(st.decimals(lo, hi, places=2))
    equity = (used * level / 100).quantize(CENT)
    assume(equity > 0)
    acct = account_for(equity, c.positions, used)
    assume(acct.margin_level_pct is not None and lo <= acct.margin_level_pct <= hi)
    return acct, c.positions, Case(c.spec, c.em, acct, c.positions, c.market, c.signal)


@PROPS
@given(m=margin_cases(D(1), RISK.margin_guard.block_entries_below_pct - CENT))
def test_margin_level_below_100_blocks_and_warns(
    m: tuple[AccountState, list[Position], Case],
) -> None:
    """BRIEF §5.3: margin level < 100% -> no new entries, and alert."""
    acct, positions, case = m
    engine = make_risk_engine(RISK, case.spec)
    res = engine.check_limits(acct, [], positions, case.market, NOW)
    assert events_of(res) & {RiskEventKind.MARGIN_WARN, RiskEventKind.MARGIN_CLOSE}
    assert not evaluate(engine, case).approved


@PROPS
@given(m=margin_cases(D(1), RISK.margin_guard.close_worst_below_pct - CENT))
def test_margin_level_below_70_closes_the_worst_position(
    m: tuple[AccountState, list[Position], Case],
) -> None:
    """BRIEF §5.3: margin level < 70% -> the system closes the worst position itself."""
    acct, positions, case = m
    res = make_risk_engine(RISK, case.spec).check_limits(acct, [], positions, case.market, NOW)
    worst_pnl = min(p.unrealized_pnl for p in positions)
    worst_ids = {p.position_id for p in positions if p.unrealized_pnl == worst_pnl}
    closes = {a.position_id for a in res[1] if a.kind is RiskActionKind.CLOSE_POSITION}
    assert RiskEventKind.MARGIN_CLOSE in events_of(res)
    assert closes & worst_ids, f"expected CLOSE_POSITION for one of {worst_ids}, got {res[1]}"


@PROPS
@given(m=margin_cases(RISK.margin_guard.block_entries_below_pct, D(10_000)))
def test_no_margin_close_at_or_above_100(m: tuple[AccountState, list[Position], Case]) -> None:
    acct, positions, case = m
    res = make_risk_engine(RISK, case.spec).check_limits(acct, [], positions, case.market, NOW)
    assert RiskEventKind.MARGIN_CLOSE not in events_of(res)
    # Unprotected positions may be closed for that reason; protected ones must not be.
    protected = {p.position_id for p in positions if p.sl is not None and p.tp is not None}
    closes = {a.position_id for a in res[1] if a.kind is RiskActionKind.CLOSE_POSITION}
    assert not closes & protected


@PROPS
@given(
    c=cases(n_positions=st.integers(1, 3)),
    which=st.integers(0, 2),
    drop=st.sampled_from(["sl", "tp", "both"]),
)
def test_unprotected_position_raises_the_alarm(c: Case, which: int, drop: str) -> None:
    """BRIEF §5.1 'no naked orders, ever'; CONTRACTS §4 UNPROTECTED_POSITION (ADR-006)."""
    victim = c.positions[which % len(c.positions)]
    update = {"sl": None, "tp": None} if drop == "both" else {drop: None}
    positions = [p.model_copy(update=update) if p is victim else p for p in c.positions]
    res = make_risk_engine(RISK, c.spec).check_limits(c.account, [], positions, c.market, NOW)
    assert RiskEventKind.UNPROTECTED_POSITION in events_of(res)


async def _walk_to_stop_out(
    leverage: int, n_pos: int, ml_step: Decimal, isolate: bool
) -> FakeBroker:
    spec = xauusd_spec(leverage=leverage)
    engine = make_risk_engine(RISK, spec)
    broker = FakeBroker(spec, balance=D(1000), bid=D("2000.00"), ask=D("2000.20"))
    await broker.connect()
    await broker.reconcile()
    em = await broker.expected_margin(spec.symbol_id, spec.min_lots)
    per_pos = max(1, int(D(1000) * D("0.60") / n_pos / em)) * spec.min_lots
    for i in range(n_pos):
        await broker.place(make_intent(Side.BUY, lots=per_pos, sl="1000.00", tp="3000.00", n=i + 1))
    assert len(broker.positions_view()) == n_pos
    # Price step that moves the margin level by about ml_step points per tick.
    step = max(CENT, (ml_step * D("2000") / (100 * leverage)).quantize(CENT))
    bid = D("2000.00")
    for _ in range(2000):
        if not broker.positions_view():
            break
        bid -= step
        tick = broker.tick(bid, bid + D("0.20"), dt_ms=100)
        acct = broker.account_view()
        if isolate:  # take the drawdown limits out of play: only the margin guard acts
            acct = acct.model_copy(
                update={
                    "start_capital": acct.equity,
                    "day_start_equity": acct.equity,
                    "peak_equity": acct.equity,
                }
            )
        market = MarketState(last_tick=tick, spread=tick.spread, stale=False, connected=True)
        _, actions = engine.check_limits(
            acct, broker.closed_trades, broker.positions_view(), market, broker.now_ns
        )
        for a in actions:
            if a.kind is RiskActionKind.CLOSE_POSITION and a.position_id in {
                p.position_id for p in broker.positions_view()
            }:
                await broker.close_position(a.position_id)
            elif a.kind in (RiskActionKind.CLOSE_ALL, RiskActionKind.KILL):
                for p in broker.positions_view():
                    await broker.close_position(p.position_id)
    return broker


@PROPS
@given(
    leverage=st.sampled_from([20, 50, 100, 200, 500]),
    n_pos=st.integers(1, 3),
    ml_step=st.decimals(D("0.5"), D(10), places=1),
    isolate=st.booleans(),
)
def test_margin_guard_acts_before_the_broker_stop_out(
    leverage: int, n_pos: int, ml_step: Decimal, isolate: bool
) -> None:
    """BRIEF §5.3, §12: never rely on the broker's 50% Smart Stop Out. A falling market,
    moving the margin level at most ~10 points per tick, must never reach a stop-out."""
    broker = asyncio.run(_walk_to_stop_out(leverage, n_pos, ml_step, isolate))
    assert broker.stop_outs == [], broker.stop_outs


# ============================================================ liveness and exact values


def _exact_case(
    sl_distance: Decimal,
    commission: Decimal = Decimal("3.50"),
    spread: Decimal = Decimal("0.20"),
    min_commission: Decimal | None = None,
) -> Case:
    spec = xauusd_spec(
        leverage=100, commission_per_lot_side=commission, min_commission_per_side=min_commission
    )
    bid = D("2000.00")
    ask = bid + spread
    em = D(20)  # 0.01 lot x 100 oz x 2000 / 100
    signal = Signal(
        strategy_id="exact",
        ts_ns=NOW - 1,
        side=Side.BUY,
        order_type=OrderType.MARKET,
        limit_price=None,
        sl=ask - sl_distance,
        tp=ask + D(20),
        ttl_ms=30_000,
        confidence=0.5,
        reason="exact",
    )
    return Case(spec, em, account_for(D(125), [], D(0)), [], market_state(bid, ask), signal)


@pytest.mark.parametrize(
    ("sl_distance", "commission", "spread", "min_commission", "expected_lots"),
    [
        # budget 125 x 0.90 = 112.5; tranche 1 = 67.5; floor(67.5 / 20) = 3 -> 0.03 lot.
        # SL 5: (5 + 0.2) x 100 x 0.03 + 0.21 round-trip commission = 15.81 <= 25 -> 0.03.
        (D(5), D("3.50"), D("0.20"), None, D("0.03")),
        # SL 10: 0.03 loses 30.81 > 25 -> reduce to 0.02 (20.54) (BRIEF "reduce volume").
        (D(10), D("3.50"), D("0.20"), None, D("0.02")),
        # Commission decides (zero spread, so every spread reading agrees): 0.03 at SL 8.05 =
        # 24.75 + round trip 0.42 = 25.17 > 25 -> 0.02. One side only (24.96) would allow 0.03.
        (D("8.05"), D(7), D(0), None, D("0.02")),
        # Control for the case above: with no commission, 0.03 (24.75) fits.
        (D("8.05"), D(0), D(0), None, D("0.03")),
        # The per-side MINIMUM decides (ADR-014): rate 0 but min 0.30 per side -> 0.03 costs
        # 24.75 + 0.60 = 25.35 > 25 -> 0.02 (20.30). Ignoring the minimum would allow 0.03.
        (D("8.05"), D(0), D(0), D("0.30"), D("0.02")),
    ],
)
def test_brief_sizing_formula_at_125_usd(
    sl_distance: Decimal,
    commission: Decimal,
    spread: Decimal,
    min_commission: Decimal | None,
    expected_lots: Decimal,
) -> None:
    """BRIEF §5.1 worked example at the human's USD 125 starting capital."""
    case = _exact_case(sl_distance, commission, spread, min_commission)
    d = evaluate(make_risk_engine(RISK, case.spec), case)
    assert d.approved, d.reasons
    assert d.lots == expected_lots


def test_trade_is_skipped_when_even_the_minimum_lot_is_too_risky() -> None:
    """BRIEF §5.1: if even the minimum lot fails the SL check, skip the trade and log why."""
    d = evaluate(make_risk_engine(RISK), _exact_case(D(30)))  # 0.01 lot loses 30.27 > 25
    assert not d.approved
    assert d.reasons
