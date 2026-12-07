"""BRIEF §5.5 Sharpe gate and allocator."""

from __future__ import annotations

from decimal import Decimal as D

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from engine.config import GateConfig, load_risk
from engine.contracts import ClosedTrade, SharpeGate, Side
from engine.gate import SharpeGateImpl, SignalRoute
from engine.gate.sharpe_gate import per_trade_return, rolling_sharpe

BASE = load_risk().gate
T0 = 1_796_817_600_000_000_000


def gate_cfg(**kw: object) -> GateConfig:
    return BASE.model_copy(update=kw)


def tr(
    pnl: str, sid: str | None = "a", i: int = 0, lots: str = "1", entry: str = "1"
) -> ClosedTrade:
    p = D(pnl)
    return ClosedTrade(
        position_id=i,
        strategy_id=sid,
        side=Side.BUY,
        lots=D(lots),
        entry=D(entry),
        exit=D(entry),
        pnl_gross=p + D("0.5"),
        costs=D("0.5"),
        pnl_net=p,
        opened_ts_ns=T0 + i,
        closed_ts_ns=T0 + i + 1,
    )


def feed(g: SharpeGateImpl, sid: str, pnls: list[str]) -> None:
    for i, p in enumerate(pnls):
        g.update(tr(p, sid, i))


GOOD = ["2", "1"] * 15  # mean 1.5, sd 0.508 -> Sharpe 2.95
MEH = ["2", "-1"] * 15  # mean 0.5, sd 1.525 -> 0.33


def test_implements_sharpe_gate_protocol() -> None:
    assert isinstance(SharpeGateImpl(BASE), SharpeGate)


def test_rolling_sharpe_is_mean_over_sample_stdev() -> None:
    s = rolling_sharpe([D(1), D(2), D(3)])
    assert s == D(2)  # mean 2, sample sd 1
    assert rolling_sharpe([D(1)]) is None
    assert rolling_sharpe([D(1), D(1)]) is None  # zero dispersion: undefined


def test_return_is_net_pnl_per_notional() -> None:
    assert per_trade_return(tr("5", lots="0.10", entry="2500")) == D("0.02")
    assert per_trade_return(tr("5", lots="0", entry="2500")) is None


def test_sharpe_is_measured_after_costs() -> None:
    # gross P&L is positive on every trade but costs make the net alternate
    g = SharpeGateImpl(gate_cfg(min_trades=2))
    for i in range(10):
        net = "0.6" if i % 2 else "-0.4"
        g.update(tr(net, "a", i))
    s = g.sharpe("a")
    assert s is not None
    assert s == rolling_sharpe([D("-0.4"), D("0.6")] * 5)


def test_disabled_until_min_trades() -> None:
    g = SharpeGateImpl(BASE)  # min_trades 30, threshold 1.0
    feed(g, "a", GOOD[:29])
    assert not g.is_enabled("a")
    g.update(tr("2", "a", 99))
    assert g.n_trades("a") == 30
    assert g.is_enabled("a")


def test_disabled_below_threshold_and_shadow_signals() -> None:
    g = SharpeGateImpl(BASE)
    feed(g, "a", MEH)
    assert not g.is_enabled("a")
    assert g.route("a") is SignalRoute.SHADOW
    drop = SharpeGateImpl(gate_cfg(shadow_when_disabled=False))
    feed(drop, "a", MEH)
    assert drop.route("a") is SignalRoute.DROP


def test_threshold_is_inclusive() -> None:
    g = SharpeGateImpl(gate_cfg(sharpe_threshold=D(2), min_trades=3))
    for i, p in enumerate(["1", "2", "3"]):
        g.update(tr(p, "a", i))
    assert g.is_enabled("a")  # Sharpe exactly 2


def test_window_rolls_old_trades_out() -> None:
    g = SharpeGateImpl(gate_cfg(window_trades=30, min_trades=30))
    feed(g, "a", MEH)
    assert not g.is_enabled("a")
    feed(g, "a", GOOD)  # the 30 MEH trades roll out
    assert g.n_trades("a") == 30
    assert g.is_enabled("a")


def test_unknown_strategy_and_unattributed_trades() -> None:
    g = SharpeGateImpl(BASE, strategy_ids=["a"])
    assert not g.is_enabled("zzz")
    g.update(tr("1", None))
    assert g.n_trades("a") == 0
    st_ = g.status("a", T0)
    assert st_.enabled is False
    assert st_.rolling_sharpe is None
    assert st_.rank is None


def test_ranking_orders_enabled_strategies_and_top_owns_the_budget() -> None:
    g = SharpeGateImpl(BASE)
    feed(g, "a", GOOD)
    feed(g, "b", ["3", "1"] * 15)  # mean 2, sd 1.017 -> 1.97
    feed(g, "c", MEH)  # gated out
    ranking = g.ranking()
    assert [sid for sid, _ in ranking] == ["a", "b"]
    assert ranking[0][1] == pytest.approx(2.9516, rel=1e-3)
    assert g.top() == "a"
    assert g.may_execute("a")
    assert not g.may_execute("b")  # enabled but not top-ranked
    assert g.route("b") is SignalRoute.SHADOW
    assert g.route("a") is SignalRoute.EXECUTE
    status_b = g.status("b", T0)
    assert status_b.enabled is True
    assert status_b.rank == 2
    assert status_b.threshold == 1.0
    assert status_b.min_trades == 30


def test_ranking_ties_broken_by_strategy_id() -> None:
    g = SharpeGateImpl(BASE)
    feed(g, "z", GOOD)
    feed(g, "m", GOOD)
    assert [sid for sid, _ in g.ranking()] == ["m", "z"]


def test_seed_from_backtest_enables_the_gate() -> None:
    g = SharpeGateImpl(BASE)
    g.seed(tr(p, "a", i) for i, p in enumerate(GOOD))
    assert g.is_enabled("a")


@settings(max_examples=200, deadline=None)
@given(
    st.lists(st.decimals(min_value=D("-100"), max_value=D("100"), places=2), max_size=60),
    st.integers(0, 40),
)
def test_enabled_implies_min_trades_and_threshold(pnls: list[D], min_trades: int) -> None:
    g = SharpeGateImpl(gate_cfg(min_trades=min_trades))
    for i, p in enumerate(pnls):
        g.update(tr(str(p), "a", i))
    if g.is_enabled("a"):
        s = g.sharpe("a")
        assert s is not None
        assert s >= BASE.sharpe_threshold
        assert g.n_trades("a") >= min_trades
        assert g.ranking()[0][0] == "a"
    else:
        assert g.ranking() == []
        assert g.route("a") is SignalRoute.SHADOW


# ------------------------------------------------------------------ seeds (ADR-015)


def test_seeded_trades_counted_and_pushed_out_by_real_trades() -> None:
    g = SharpeGateImpl(gate_cfg(window_trades=30, min_trades=30))
    g.seed(tr(p, "a", i) for i, p in enumerate(GOOD))  # 30 backtest OOS trades
    assert g.is_enabled("a")
    st = g.status("a", T0)
    assert (st.n_trades, st.seeded_trades, st.enabled) == (30, 30, True)
    for i, p in enumerate(MEH[:10]):  # 10 real trades push out the 10 oldest seeds
        g.update(tr(p, "a", 100 + i))
    assert g.n_trades("a") == 30
    assert g.seeded_trades("a") == 20
    assert g.real_trades("a") == 10
    feed(g, "a", MEH)  # 30 more real trades: no seeds left
    assert g.status("a", T0).seeded_trades == 0
    assert not g.is_enabled("a")  # the real record decides once seeds are gone


def test_seed_after_real_trades_is_refused() -> None:
    g = SharpeGateImpl(BASE)
    g.update(tr("1", "a", 1))
    with pytest.raises(ValueError, match="seed before update"):
        g.seed([tr("1", "a", 2)])
    g.seed([tr("1", "b", 3)])  # other strategies are unaffected
    assert g.seeded_trades("b") == 1


def test_unseeded_gate_reports_zero_seeds() -> None:
    g = SharpeGateImpl(BASE)
    feed(g, "a", GOOD)
    assert g.status("a", T0).seeded_trades == 0
    assert g.status("zzz", T0).seeded_trades == 0
