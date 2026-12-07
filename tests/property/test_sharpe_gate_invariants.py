"""Sharpe gate invariants from BRIEF §5.5 (owner: qa-verifier).

Black-box through the ``SharpeGate`` protocol. Nothing here depends on how the Sharpe ratio
is normalised (per trade or annualised): only on its sign, on dispersion and on the rules
"after costs", "at least min_trades in the window", "rolling window" and "rank by Sharpe".
"""

from __future__ import annotations

import importlib
import os
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from engine.config import GateConfig, load_risk
from engine.contracts import ClosedTrade, SharpeGate, Side

D = Decimal
GATE = load_risk().gate
NOW = 1_796_817_600_000_000_000
_EXPLORE = os.environ.get("HYPOTHESIS_EXPLORE") == "1"
PROPS = settings(max_examples=300 if _EXPLORE else 60, derandomize=not _EXPLORE, deadline=None)


def make_gate(config: GateConfig = GATE, ids: tuple[str, ...] = ("a", "b")) -> SharpeGate:
    """Entry point: ``engine.gate.sharpe_gate.SharpeGateImpl(config, strategy_ids)``.
    ``QA_SHARPE_GATE="module:factory"`` overrides it (same signature)."""
    target = os.environ.get("QA_SHARPE_GATE", "engine.gate.sharpe_gate:SharpeGateImpl")
    module, _, name = target.partition(":")
    gate = getattr(importlib.import_module(module), name)(config, ids)
    assert isinstance(gate, SharpeGate)
    return gate


def trade(i: int, net: Decimal, *, sid: str = "a", costs: Decimal = Decimal("0.07")) -> ClosedTrade:
    """A 0.01-lot BUY with net P&L ``net`` after ``costs``."""
    gross = net + costs
    entry = D(2000)
    return ClosedTrade(
        position_id=10_000 + i,
        strategy_id=sid,
        side=Side.BUY,
        lots=D("0.01"),
        entry=entry,
        exit=entry + gross,  # 0.01 lot x 100 oz: 1 USD/oz move = 1 USD
        pnl_gross=gross,
        costs=costs,
        pnl_net=net,
        opened_ts_ns=NOW + i * 10**9,
        closed_ts_ns=NOW + i * 10**9 + 5 * 10**8,
    )


def steady_winners(n: int, start: int = 0, sid: str = "a") -> list[ClosedTrade]:
    """Consistently profitable after costs, with small but non-zero dispersion."""
    return [trade(start + i, D("5.00") + D("0.10") * (i % 3), sid=sid) for i in range(n)]


def feed(gate: SharpeGate, trades: list[ClosedTrade]) -> SharpeGate:
    for t in trades:
        gate.update(t)
    return gate


def test_steady_after_cost_winners_with_enough_trades_are_enabled() -> None:
    """Positive control: a clearly profitable strategy past min_trades trades."""
    n = max(GATE.min_trades, 2) + 5
    assert feed(make_gate(), steady_winners(n)).is_enabled("a")


@PROPS
@given(n=st.integers(0, GATE.min_trades - 1))
def test_fewer_than_min_trades_is_never_enabled(n: int) -> None:
    """BRIEF §5.5: trades only with at least min_trades in the window."""
    assert not feed(make_gate(), steady_winners(n)).is_enabled("a")


@PROPS
@given(
    nets=st.lists(
        st.decimals(D("-50"), D("-0.01"), places=2),
        min_size=GATE.min_trades,
        max_size=GATE.window_trades,
    )
)
def test_losing_after_costs_is_never_enabled(nets: list[Decimal]) -> None:
    """BRIEF §5.5, §12: Sharpe after costs. Every trade wins gross but loses net."""
    # Gross P&L is steadily positive (0.50-0.70, with dispersion): a gate computed on gross
    # instead of net would enable this strategy.
    trades = [
        trade(i, net, costs=-net + D("0.50") + D("0.10") * (i % 3)) for i, net in enumerate(nets)
    ]
    assert all(t.pnl_gross > 0 for t in trades)
    assert not feed(make_gate(), trades).is_enabled("a")


def test_the_window_rolls_good_trades_out() -> None:
    """BRIEF §5.5: a ROLLING Sharpe. A full window of losers after a good record disables."""
    w = GATE.window_trades
    gate = feed(make_gate(), steady_winners(w))
    assert gate.is_enabled("a")
    losers = [trade(w + i, D("-5.00") - D("0.10") * (i % 3)) for i in range(w)]
    assert not feed(gate, losers).is_enabled("a")


def test_the_window_rolls_bad_trades_out() -> None:
    w = GATE.window_trades
    losers = [trade(i, D("-5.00") - D("0.10") * (i % 3)) for i in range(w)]
    gate = feed(make_gate(), losers)
    assert not gate.is_enabled("a")
    assert feed(gate, steady_winners(w, start=w)).is_enabled("a")


def test_strategies_are_gated_independently() -> None:
    n = GATE.min_trades + 5
    gate = feed(make_gate(), steady_winners(n, sid="a"))
    feed(gate, [trade(1000 + i, D("-5.00") - D("0.10") * (i % 3), sid="b") for i in range(n)])
    assert gate.is_enabled("a")
    assert not gate.is_enabled("b")


def test_ranking_orders_by_sharpe() -> None:
    """BRIEF §5.5: rank strategies by gated Sharpe; the top one owns the margin budget."""
    n = GATE.min_trades + 5
    gate = make_gate()
    feed(gate, steady_winners(n, sid="a"))
    # "b" is profitable but much noisier: lower Sharpe under any normalisation.
    noisy = [trade(500 + i, D("12.00") if i % 2 else D("-1.00"), sid="b") for i in range(n)]
    feed(gate, noisy)
    ranking = gate.ranking()
    values = [v for _, v in ranking]
    assert values == sorted(values, reverse=True)
    ids = [sid for sid, _ in ranking]
    assert "a" in ids
    if "b" in ids:
        assert ids.index("a") < ids.index("b")
