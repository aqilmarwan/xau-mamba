"""Shared fixtures for backtest tests. Every SymbolSpec here is SYNTHETIC test data."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from decimal import Decimal as D

import pytest

from backtest.data import TickArrays
from backtest.settings import BacktestSettings
from backtest.synthetic import (
    SYNTHETIC_REGIMES,
    Regime,
    SyntheticConfig,
    daily_break_schedule,
    generate_ticks,
)
from engine.config import NewsCalendar, RiskConfig, load_config, load_risk
from engine.contracts import (
    AccountState,
    Bar,
    ClosedTrade,
    LeverageTier,
    MarketState,
    OrderType,
    Position,
    RiskAction,
    RiskDecision,
    RiskEvent,
    SessionInterval,
    Side,
    Signal,
    SymbolSpec,
    Tick,
    WorkingOrder,
)
from engine.risk import DefaultRiskEngine
from engine.strategies.base import BaseStrategy, build_signal

MS = 1_000_000
S = 1_000_000_000
T0 = 1_767_571_200 * S  # Monday 2026-01-05 00:00:00 UTC


BREAK = daily_break_schedule(21 * 3600, 3600)  # SYNTHETIC: weekday break 21:00-22:00 UTC


def synth_spec(
    commission: str = "3.5",
    leverage: int = 500,
    schedule: Sequence[SessionInterval] = (),
) -> SymbolSpec:
    """SYNTHETIC spec for tests. Not the broker's XAUUSD spec. Commission is explicit."""
    return SymbolSpec(
        symbol_id=0,
        name="SYNTH-XAU",
        digits=2,
        pip_position=1,
        contract_size=D(100),
        min_lots=D("0.01"),
        step_lots=D("0.01"),
        max_lots=D(50),
        commission_per_lot_side=D(commission),
        leverage_tiers=[LeverageTier(notional_upto=D(1_000_000), leverage=leverage)],
        schedule=list(schedule),
    )


def real_risk(spec: SymbolSpec) -> DefaultRiskEngine:
    """The real risk engine (T1.14) with the locked risk.yaml and no news events."""
    return DefaultRiskEngine(load_risk(), NewsCalendar(), spec)


def tick(t_ms: int, bid: str, ask: str) -> Tick:
    ts = T0 + t_ms * MS
    return Tick(ts_ns=ts, recv_ts_ns=ts + 95 * MS, bid=D(bid), ask=D(ask))


def settings(**kw: object) -> BacktestSettings:
    """Settings from config/default.yaml, with latency and slippage pinned to the values the
    hand calculations in these tests assume (200 ms, 0.05 USD/oz)."""
    base: dict[str, object] = {
        "initial_capital": D(1000),
        "latency_ms": 200,
        "slippage_points": D("0.05"),
        "timeframes": ("1s",),
    }
    base.update(kw)
    capital = base.pop("initial_capital")
    assert isinstance(capital, D)
    return BacktestSettings.from_config(
        load_config().engine.backtest, initial_capital=capital, **base
    )


class ScriptedStrategy:
    """Emits ``signals[i]`` on the i-th tick (0-based) it sees, via on_tick."""

    def __init__(self, signals: dict[int, Callable[[Tick], Signal]], sid: str = "scripted"):
        self.strategy_id = sid
        self._signals = signals
        self._n = -1
        self.bars: list[Bar] = []
        self.ticks: list[Tick] = []

    def warmup(self, bars: Sequence[Bar]) -> None:
        return None

    def on_tick(self, t: Tick) -> Signal | None:
        self._n += 1
        self.ticks.append(t)
        f = self._signals.get(self._n)
        return None if f is None else f(t)

    def on_bar(self, bar: Bar) -> Signal | None:
        self.bars.append(bar)
        return None


def signal(
    t: Tick,
    side: Side,
    order_type: OrderType,
    *,
    limit: str | None = None,
    sl: str,
    tp: str,
    ttl_ms: int = 60_000,
    sid: str = "scripted",
) -> Signal:
    return Signal(
        strategy_id=sid,
        ts_ns=t.ts_ns,
        side=side,
        order_type=order_type,
        limit_price=None if limit is None else D(limit),
        sl=D(sl),
        tp=D(tp),
        ttl_ms=ttl_ms,
        confidence=0.5,
        reason="test",
    )


class FixedLotRisk:
    """Test double: approves every signal with a fixed size; no limits."""

    def __init__(self, lots: str = "0.10") -> None:
        self.lots = D(lots)
        self.evaluated: list[tuple[Signal, AccountState, int]] = []
        self.evaluated_working: list[int] = []
        self.limit_calls: list[tuple[int, int]] = []  # (now_ns, number of working orders)

    def evaluate(
        self,
        signal: Signal,
        account: AccountState,
        positions: Sequence[Position],
        spec: SymbolSpec,
        market: MarketState,
        expected_margin_per_min_lot: D,
        now_ns: int,
        *,
        working_orders: Sequence[WorkingOrder] = (),
    ) -> RiskDecision:
        self.evaluated.append((signal, account, now_ns))
        self.evaluated_working.append(len(working_orders))
        return RiskDecision(
            approved=True,
            lots=self.lots,
            tranche_index=0,
            sl=signal.sl,
            tp=signal.tp,
            reasons=[],
            checks={"test": True},
        )

    def check_limits(
        self,
        account: AccountState,
        closed_trades_today: Sequence[ClosedTrade],
        positions: Sequence[Position],
        market: MarketState,
        now_ns: int,
        *,
        working_orders: Sequence[WorkingOrder] = (),
    ) -> tuple[list[RiskEvent], list[RiskAction]]:
        self.limit_calls.append((now_ns, len(working_orders)))
        return [], []


@pytest.fixture
def risk_cfg() -> RiskConfig:
    return load_risk()


class BreakoutToy(BaseStrategy):
    """Toy bar-driven strategy for engine tests (NOT a candidate strategy): breakout of the
    last ``n`` 15s closes -> LIMIT entry 0.20 inside the close, SL 2.00, TP 3.00."""

    def __init__(self, n: int = 8) -> None:
        super().__init__("toy_breakout")
        self.n = n
        self.closes: deque[D] = deque(maxlen=n)
        self.seen: list[Bar] = []

    def _on_closed_bar(self, bar: Bar) -> Signal | None:
        if bar.tf != "15s":
            return None
        self.seen.append(bar)
        sig = None
        if len(self.closes) == self.n:
            side = None
            if bar.c > max(self.closes):
                side, ref = Side.BUY, bar.c - D("0.20")
            elif bar.c < min(self.closes):
                side, ref = Side.SELL, bar.c + D("0.20")
            if side is not None:
                sig = build_signal(
                    strategy_id=self.strategy_id,
                    ts_ns=bar.open_ts_ns,
                    side=side,
                    order_type=OrderType.LIMIT,
                    reference_price=ref,
                    sl_distance=D(2),
                    tp_distance=D(3),
                    digits=2,
                    ttl_ms=30_000,
                    confidence=0.5,
                    reason="toy breakout",
                )
        self.closes.append(bar.c)
        return sig


def small_synth(seed: int = 3, hours: int = 6) -> TickArrays:
    """A few hours of SYNTHETIC 24/7 ticks at low rates (fast tests)."""
    regimes = tuple(
        Regime(r.name, r.drift_per_s * 3, r.vol_per_sqrt_s, r.tick_rate_hz / 4, r.spread_mult)
        for r in SYNTHETIC_REGIMES
    )
    cfg = SyntheticConfig(start_ns=T0, days=1, seed=seed, regimes=regimes)
    return generate_ticks(cfg).between(T0, T0 + hours * 3600 * S)
