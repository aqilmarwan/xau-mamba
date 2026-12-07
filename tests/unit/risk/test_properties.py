"""Hypothesis properties for BRIEF §5 invariants (risk-engine's own; qa-verifier writes an
independent set in tests/property/)."""

from __future__ import annotations

from decimal import Decimal as D

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from engine.config import SizingMode
from engine.contracts import OrderType, Position, Side, Signal
from engine.risk.sizing import size_full_margin
from tests.unit.risk.factories import (
    NOW,
    TIERS,
    account,
    cfg,
    engine,
    fresh,
    market,
    position,
    spec,
)

CFG_A = cfg()
CFG_B = cfg(sizing={"mode": SizingMode.FIXED_FRACTIONAL})

money = st.decimals(min_value=D("0.01"), max_value=D("100000"), places=2)
margin_per_min = st.decimals(min_value=D("0.01"), max_value=D("500"), places=2)
steps = st.sampled_from([(D("0.01"), D("0.01")), (D("0.10"), D("0.05")), (D("1"), D("0.5"))])
price_offsets = st.decimals(min_value=D("-30"), max_value=D("30"), places=2)
min_commissions = st.one_of(st.none(), st.decimals(min_value=D("0"), max_value=D("5"), places=2))


def expected_loss_at_sl(
    *, entry: D, sl: D, lots: D, spread: D, slippage: D, rate: D, minimum: D | None
) -> D:
    """Independent oracle for BRIEF §5.1 loss at SL with the ADR-014 minimum commission."""
    per_side = max(rate * lots, minimum if minimum is not None else D(0))
    return (abs(entry - sl) + spread + slippage) * D(100) * lots + 2 * per_side


PROPS = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@PROPS
@given(
    equity=money,
    used_frac=st.decimals(min_value=D(0), max_value=D("1.2"), places=3),
    n_open=st.integers(0, 3),
    em=margin_per_min,
    vol=steps,
    tiers=st.booleans(),
)
def test_sizing_never_exceeds_the_margin_budget(
    equity: D, used_frac: D, n_open: int, em: D, vol: tuple[D, D], tiers: bool
) -> None:
    min_lots, step = vol
    s = spec(min_lots=min_lots, step_lots=step, leverage_tiers=TIERS if tiers else [])
    budget = equity * CFG_A.sizing.margin_usage
    used = budget * used_frac
    r = size_full_margin(
        equity=equity,
        margin_used=used,
        open_positions=n_open,
        cfg=CFG_A.sizing,
        spec=s,
        price=D("2650"),
        expected_margin_per_min_lot=em,
    )
    if r.ok:
        broker_linear = r.lots / min_lots * em
        assert used + broker_linear <= budget
        assert broker_linear <= budget * CFG_A.sizing.tranches[n_open]
        assert r.lots % step == 0
        assert r.lots >= min_lots
    else:
        assert r.lots == 0
        assert r.reason.startswith("skip:")


def _signal(side: Side, sl_off: D, tp_off: D, market_order: bool) -> Signal:
    entry = D("2650.00")
    sgn = side.sign
    return Signal(
        strategy_id="s",
        ts_ns=NOW,
        side=side,
        order_type=OrderType.MARKET if market_order else OrderType.LIMIT,
        limit_price=None if market_order else entry,
        sl=entry - sgn * sl_off,
        tp=entry + sgn * tp_off,
        ttl_ms=1000,
        confidence=0.5,
        reason="prop",
    )


positions_st = st.lists(
    st.builds(
        lambda pid, pnl, has_sl, has_tp, side: position(
            pid,
            side,
            unrealized_pnl=pnl,
            **({} if has_sl else {"sl": None}),
            **({} if has_tp else {"tp": None}),
        ),
        st.integers(1, 1000),
        st.decimals(min_value=D("-50"), max_value=D("50"), places=2),
        st.booleans(),
        st.booleans(),
        st.sampled_from(list(Side)),
    ),
    max_size=3,
    unique_by=lambda p: p.position_id,
)


@PROPS
@given(
    equity=money,
    em=margin_per_min,
    side=st.sampled_from(list(Side)),
    sl_off=price_offsets,
    tp_off=price_offsets,
    market_order=st.booleans(),
    vol=steps,
    mode_b=st.booleans(),
    positions=positions_st,
    min_comm=min_commissions,
)
def test_engine_decisions_respect_volume_sl_tp_and_loss_invariants(
    equity: D,
    em: D,
    side: Side,
    sl_off: D,
    tp_off: D,
    market_order: bool,
    vol: tuple[D, D],
    mode_b: bool,
    positions: list[Position],
    min_comm: D | None,
) -> None:
    min_lots, step = vol
    s = spec(min_lots=min_lots, step_lots=step, min_commission_per_side=min_comm)
    config = CFG_B if mode_b else CFG_A
    acct = account(
        str(equity),
        start_capital=equity,
        day_start_equity=equity,
        peak_equity=equity,
    )
    e = engine(config, symbol=s)
    fresh(e, acct, positions=positions)
    sig = _signal(side, sl_off, tp_off, market_order)
    mkt = market()
    d = e.evaluate(sig, acct, positions, s, mkt, em, NOW)

    if not d.approved:
        assert d.lots == 0
        assert d.reasons
        assert not all(d.checks.values())
        return

    # volume is a positive multiple of the step within [min, max]
    assert d.lots >= min_lots
    assert d.lots <= s.max_lots
    assert d.lots % step == 0
    # SL and TP are attached and on the correct sides of the entry
    t = mkt.last_tick
    assert t is not None
    entry = (t.ask if side is Side.BUY else t.bid) if market_order else D("2650.00")
    assert d.sl == sig.sl
    assert d.tp == sig.tp
    if side is Side.BUY:
        assert d.sl < entry < d.tp
    else:
        assert d.tp < entry < d.sl
    # every open position is protected, same direction, and below max positions
    assert all(p.sl is not None and p.tp is not None for p in positions)
    assert all(p.side is side for p in positions)
    assert len(positions) < config.sizing.max_positions
    # loss at SL within the per-trade limit
    loss = expected_loss_at_sl(
        entry=entry,
        sl=d.sl,
        lots=d.lots,
        spread=mkt.spread,
        slippage=config.per_trade.slippage_buffer_points,
        rate=s.commission_per_lot_side,
        minimum=min_comm,
    )
    assert loss <= equity * config.per_trade.max_loss_per_trade_pct
    # margin within budget (linear broker figure)
    assert acct.margin_used + d.lots / min_lots * em <= equity * config.sizing.margin_usage


def _check_approved_invariants(
    d_lots: D, d_sl: D, d_tp: D, *, side: Side, entry: D, s_min: D, s_step: D, s_max: D
) -> None:
    assert s_min <= d_lots <= s_max
    assert d_lots % s_step == 0
    if side is Side.BUY:
        assert d_sl < entry < d_tp
    else:
        assert d_tp < entry < d_sl


@PROPS
@given(
    data=st.data(),
    equity=st.decimals(min_value=D("50"), max_value=D("100000"), places=2),
    em=st.decimals(min_value=D("1"), max_value=D("50"), places=2),
    side=st.sampled_from(list(Side)),
    sl_off=st.decimals(min_value=D("0.10"), max_value=D("15"), places=2),
    tp_off=st.decimals(min_value=D("0.10"), max_value=D("30"), places=2),
    vol=steps,
    mode_b=st.booleans(),
    tiers=st.booleans(),
    min_comm=min_commissions,
)
def test_realistic_signals_mostly_approved_and_always_within_limits(
    data: st.DataObject,
    equity: D,
    em: D,
    side: Side,
    sl_off: D,
    tp_off: D,
    vol: tuple[D, D],
    mode_b: bool,
    tiers: bool,
    min_comm: D | None,
) -> None:
    min_lots, step = vol
    s = spec(
        min_lots=min_lots,
        step_lots=step,
        leverage_tiers=TIERS if tiers else [],
        min_commission_per_side=min_comm,
    )
    config = CFG_B if mode_b else CFG_A
    n_open = data.draw(st.integers(0, 2), label="n_open")
    positions = [
        position(
            i + 1,
            side,
            lots=min_lots * data.draw(st.integers(1, 5), label="units"),
            entry_price=D("2645") if side is Side.BUY else D("2655"),
            sl=D("2645") if side is Side.BUY else D("2655"),
            unrealized_pnl=data.draw(
                st.decimals(min_value=D("0.01"), max_value=D("100"), places=2), label="pnl"
            ),
        )
        for i in range(n_open)
    ]
    used = sum((p.lots / min_lots * em for p in positions), D(0))
    acct = account(
        str(equity),
        start_capital=equity,
        day_start_equity=equity,
        peak_equity=equity,
        margin_used=used,
        margin_level_pct=(equity / used * 100) if used else None,
    )
    e = engine(config, symbol=s)
    fresh(e, acct, positions=positions)
    sig = _signal(side, sl_off, tp_off, market_order=False)
    mkt = market()
    d = e.evaluate(sig, acct, positions, s, mkt, em, NOW)
    if not d.approved:
        assert d.lots == 0
        assert all(r.startswith(("skip:", "block:")) for r in d.reasons)
        return
    _check_approved_invariants(
        d.lots,
        d.sl,
        d.tp,
        side=side,
        entry=D("2650.00"),
        s_min=min_lots,
        s_step=step,
        s_max=s.max_lots,
    )
    loss = expected_loss_at_sl(
        entry=D("2650.00"),
        sl=d.sl,
        lots=d.lots,
        spread=mkt.spread,
        slippage=config.per_trade.slippage_buffer_points,
        rate=s.commission_per_lot_side,
        minimum=min_comm,
    )
    assert loss <= equity * config.per_trade.max_loss_per_trade_pct
    assert used + d.lots / min_lots * em <= equity * config.sizing.margin_usage
