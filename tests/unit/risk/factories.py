"""Builders for risk-engine tests. Realistic XAUUSD-like values; nothing here is a real
broker spec (those are read at runtime)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

from engine.config import NewsCalendar, NewsEvent, RiskConfig, SizingMode, load_risk
from engine.contracts import (
    AccountState,
    ClosedTrade,
    LeverageTier,
    MarketState,
    OrderState,
    OrderType,
    Position,
    SessionInterval,
    Side,
    Signal,
    SymbolSpec,
    Tick,
    WorkingOrder,
)
from engine.risk import DefaultRiskEngine

S = 1_000_000_000
MIN = 60 * S
H = 60 * MIN
DAY = 24 * H


def ts(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, s, tzinfo=UTC).timestamp()) * S


# Wednesday 2026-12-09 12:00 UTC: mid-session, far from any break.
NOW = ts(2026, 12, 9, 12)
EM_MIN = D("5.30")  # margin for 0.01 lot (1 oz x 2650) at 1:500


def week_s(day: int, hour: int, minute: int = 0) -> int:
    """day: 0=Sun .. 6=Sat."""
    return day * 86_400 + hour * 3_600 + minute * 60


def xau_schedule(break_hour: int = 22, break_minutes: int = 60) -> list[SessionInterval]:
    """Sun open .. Fri close with a daily break starting at ``break_hour`` UTC.
    Default (winter): break 22:00-23:00, weekend Fri 22:00 - Sun 23:00."""
    out = []
    open_s = week_s(0, break_hour) + break_minutes * 60  # Sun reopen
    for day in range(1, 6):  # Mon..Fri closes
        close_s = week_s(day, break_hour)
        out.append(SessionInterval(start_s=open_s, end_s=close_s))
        open_s = close_s + break_minutes * 60
    return out


def spec(**kw: Any) -> SymbolSpec:
    base: dict[str, Any] = dict(
        symbol_id=41,
        name="XAUUSD",
        digits=2,
        pip_position=1,
        contract_size=D("100"),
        min_lots=D("0.01"),
        step_lots=D("0.01"),
        max_lots=D("50"),
        commission_per_lot_side=D("3.50"),
        leverage_tiers=[],
        schedule=xau_schedule(),
    )
    base.update(kw)
    return SymbolSpec(**base)


TIERS = [
    LeverageTier(notional_upto=D("200000"), leverage=500),
    LeverageTier(notional_upto=D("1000000"), leverage=200),
    LeverageTier(notional_upto=D("5000000"), leverage=100),
]


def account(equity: str | D = "125", **kw: Any) -> AccountState:
    eq = D(equity)
    base: dict[str, Any] = dict(
        ts_ns=NOW,
        balance=eq,
        equity=eq,
        margin_used=D(0),
        free_margin=eq,
        margin_level_pct=None,
        start_capital=D("125"),
        day_start_equity=max(eq, D("125")),
        peak_equity=max(eq, D("125")),
    )
    base.update(kw)
    return AccountState(**base)


def tick(bid: str = "2650.00", ask: str = "2650.20", at: int = NOW) -> Tick:
    return Tick(ts_ns=at - 100_000_000, recv_ts_ns=at - 50_000_000, bid=D(bid), ask=D(ask))


def market(**kw: Any) -> MarketState:
    t = kw.pop("last_tick", tick())
    base: dict[str, Any] = dict(
        last_tick=t,
        spread=t.spread if t is not None else D("0.20"),
        stale=False,
        connected=True,
    )
    base.update(kw)
    return MarketState(**base)


def signal(side: Side = Side.BUY, **kw: Any) -> Signal:
    if side is Side.BUY:
        base: dict[str, Any] = dict(limit_price=D("2650.00"), sl=D("2648.00"), tp=D("2654.00"))
    else:
        base = dict(limit_price=D("2650.00"), sl=D("2652.00"), tp=D("2646.00"))
    base.update(
        strategy_id="momentum_v1",
        ts_ns=NOW,
        side=side,
        order_type=OrderType.LIMIT,
        ttl_ms=5000,
        confidence=0.5,
        reason="test",
    )
    base.update(kw)
    return Signal(**base)


def position(pid: int = 1, side: Side = Side.BUY, **kw: Any) -> Position:
    base: dict[str, Any] = dict(
        position_id=pid,
        side=side,
        lots=D("0.05"),
        entry_price=D("2648.00"),
        sl=D("2648.00") if side is Side.BUY else D("2652.00"),
        tp=D("2660.00") if side is Side.BUY else D("2640.00"),
        unrealized_pnl=D("10.00"),
        opened_ts_ns=NOW - 10 * MIN,
        strategy_id="momentum_v1",
    )
    if side is Side.SELL:
        base["entry_price"] = D("2652.00")
    base.update(kw)
    return Position(**base)


def working(oid: int = 900, side: Side = Side.BUY, **kw: Any) -> WorkingOrder:
    base: dict[str, Any] = dict(
        broker_order_id=oid,
        client_order_id=None,
        position_id=None,
        side=side,
        order_type=OrderType.LIMIT,
        lots=D("0.05"),
        price=D("2649.00"),
        sl=D("2647.00"),
        tp=D("2655.00"),
        state=OrderState.ACCEPTED,
        ts_ns=NOW - MIN,
    )
    base.update(kw)
    return WorkingOrder(**base)


def trade(
    pnl: str,
    closed: int,
    pid: int = 1,
    strategy_id: str | None = "momentum_v1",
    lots: str = "0.10",
    entry: str = "2650",
) -> ClosedTrade:
    p = D(pnl)
    return ClosedTrade(
        position_id=pid,
        strategy_id=strategy_id,
        side=Side.BUY,
        lots=D(lots),
        entry=D(entry),
        exit=D(entry),
        pnl_gross=p,
        costs=D(0),
        pnl_net=p,
        opened_ts_ns=max(0, closed - MIN),
        closed_ts_ns=closed,
    )


def cfg(**sections: dict[str, Any]) -> RiskConfig:
    """The locked risk.yaml, with optional per-section overrides for a test."""
    base = load_risk()
    upd: dict[str, Any] = {}
    for name, fields in sections.items():
        upd[name] = getattr(base, name).model_copy(update=fields)
    return base.model_copy(update=upd)


def mode_b() -> RiskConfig:
    return cfg(sizing={"mode": SizingMode.FIXED_FRACTIONAL})


def news(*events: tuple[str, int]) -> NewsCalendar:
    return NewsCalendar(
        events=[
            NewsEvent(name=n, time_utc=datetime.fromtimestamp(t // S, tz=UTC), impact="high")
            for n, t in events
        ]
    )


def engine(
    config: RiskConfig | None = None,
    calendar: NewsCalendar | None = None,
    symbol: SymbolSpec | None = None,
    **kw: Any,
) -> DefaultRiskEngine:
    return DefaultRiskEngine(config or cfg(), calendar or NewsCalendar(), symbol or spec(), **kw)


def fresh(
    eng: DefaultRiskEngine,
    acct: AccountState | None = None,
    now: int = NOW,
    positions: list[Position] | None = None,
    mkt: MarketState | None = None,
) -> None:
    """Run check_limits once so evaluate's limits_fresh check passes."""
    eng.check_limits(acct or account(), [], positions or [], mkt or market(), now)
