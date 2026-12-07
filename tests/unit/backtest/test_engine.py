"""Engine + simulated broker scenarios with hand-calculated fills and P&L.

Synthetic spec: 100 oz/lot, commission 3.5 USD/lot/side (0.10 lot -> 0.35 per side),
leverage 500, slippage 0.05 USD/oz on market-type fills, latency 200 ms.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal as D

import pytest

from backtest.engine import run_backtest
from backtest.fills import ExitReason
from backtest.records import BacktestResult
from backtest.settings import MarketableLimitRule, MarketSlTpMode, TpFillRule
from engine.contracts import (
    AccountState,
    ClosedTrade,
    MarketState,
    OrderState,
    OrderType,
    Position,
    RiskAction,
    RiskActionKind,
    RiskEvent,
    Side,
    Tick,
    WorkingOrder,
)
from tests.unit.backtest.conftest import (
    FixedLotRisk,
    ScriptedStrategy,
    settings,
    signal,
    synth_spec,
    tick,
)


def run(
    ticks: list[Tick],
    strat: ScriptedStrategy,
    risk: object | None = None,
    **kw: object,
) -> BacktestResult:
    return run_backtest(ticks, strat, risk or FixedLotRisk(), synth_spec(), settings(**kw))  # type: ignore[arg-type]


def limit_buy_scenario() -> tuple[list[Tick], ScriptedStrategy]:
    ticks = [
        tick(0, "2000.00", "2000.20"),  # signal: BUY LIMIT 2000.00, SL 1998.00, TP 2004.00
        tick(100, "1999.70", "1999.90"),  # trades through, but the order has not arrived
        tick(300, "1999.90", "2000.10"),  # arrival: not marketable -> resting
        tick(400, "1999.80", "2000.00"),  # ask touches 2000.00 -> no fill
        tick(500, "1999.79", "1999.99"),  # ask trades through -> fill at 2000.00
        tick(600, "2004.00", "2004.20"),  # bid touches TP -> nothing
        tick(700, "2004.01", "2004.21"),  # bid trades through TP -> triggered
        tick(800, "2003.80", "2004.00"),  # next tick -> fill at worst = 2003.80
    ]
    strat = ScriptedStrategy(
        {
            0: lambda t: signal(
                t, Side.BUY, OrderType.LIMIT, limit="2000.00", sl="1998.00", tp="2004.00"
            )
        }
    )
    return ticks, strat


class TestLimitEntryAndTp:
    def test_fill_and_tp_worse_of_next_tick(self) -> None:
        ticks, strat = limit_buy_scenario()
        res = run(ticks, strat)
        (o,) = res.orders
        assert o.state is OrderState.FILLED
        assert o.fill_price == D("2000.00")
        assert o.fill_ts_ns == ticks[4].ts_ns
        (tr,) = res.trades
        assert tr.exit_reason is ExitReason.TP
        assert tr.trade.exit == D("2003.80")
        assert tr.trade.closed_ts_ns == ticks[7].ts_ns
        # gross 3.80 x 0.10 x 100 = 38.00; commission 2 x 0.35 = 0.70; net 37.30
        assert tr.trade.pnl_gross == D("38.00")
        assert tr.trade.costs == D("0.70")
        assert tr.trade.pnl_net == D("37.30")
        assert res.final_balance == D("1037.30")
        # spread (0.20 + 0.20)/2 x 10 oz = 2.00; no slippage on limit/TP fills
        assert tr.spread_cost == D("2.00")
        assert tr.slippage_cost == 0
        # PRE-COST mid-to-mid: (2003.90 - 1999.89) x 10 = 40.10
        assert tr.pnl_pre_cost == D("40.10")
        assert tr.equity_before == D(1000)
        assert tr.initial_risk == D("20.70")  # 2.00 x 10 oz + 0.70

    def test_tp_limit_price_rule(self) -> None:
        ticks, strat = limit_buy_scenario()
        res = run(ticks, strat, tp_fill=TpFillRule.LIMIT_PRICE)
        (tr,) = res.trades
        assert tr.trade.exit == D("2004.00")
        assert tr.trade.closed_ts_ns == ticks[6].ts_ns
        assert tr.trade.pnl_net == D("39.30")

    def test_no_fill_before_arrival_even_if_price_trades_through(self) -> None:
        ticks, strat = limit_buy_scenario()
        res = run(ticks[:2], strat)
        (o,) = res.orders
        assert o.state is OrderState.CANCELLED
        assert o.reason == "end_of_data"
        assert res.trades == []

    def test_latency_setting_moves_arrival(self) -> None:
        ticks, strat = limit_buy_scenario()
        # 50 ms latency: arrival before tick 1, which trades through -> but tick 1 is the
        # arrival tick and the limit is marketable there -> rejected by default.
        res = run(ticks, strat, latency_ms=50)
        (o,) = res.orders
        assert o.arrival_ns == ticks[0].ts_ns + 50_000_000
        assert o.state is OrderState.REJECTED
        assert o.reason == "price_on_wrong_side_at_arrival"


class TestMarketEntry:
    def ticks(self) -> list[Tick]:
        return [
            tick(0, "2000.00", "2000.20"),  # signal BUY MARKET, SL 1998.20, TP 2004.20
            tick(150, "2000.50", "2000.70"),  # before arrival
            tick(250, "2001.00", "2001.20"),  # arrival: fill 2001.20 + 0.05 = 2001.25
            tick(300, "1999.25", "1999.45"),  # relative SL 1999.25 touched -> triggered
            tick(400, "1999.00", "1999.20"),  # next tick: worst 1999.00 - 0.05 = 1998.95
        ]

    def strat(self) -> ScriptedStrategy:
        return ScriptedStrategy(
            {0: lambda t: signal(t, Side.BUY, OrderType.MARKET, sl="1998.20", tp="2004.20")}
        )

    def test_relative_sltp_reanchored_on_fill(self) -> None:
        res = run(self.ticks(), self.strat())
        (o,) = res.orders
        assert o.fill_price == D("2001.25")
        assert (o.sl, o.tp) == (D("1999.25"), D("2005.25"))
        (tr,) = res.trades
        assert tr.exit_reason is ExitReason.SL
        assert tr.trade.exit == D("1998.95")
        # (1998.95 - 2001.25) x 10 = -23.00; net -23.70; slippage (0.05 + 0.05) x 10 = 1.00
        assert tr.trade.pnl_gross == D("-23.00")
        assert tr.trade.pnl_net == D("-23.70")
        assert tr.slippage_cost == D("1.00")

    def test_absolute_sltp_mode(self) -> None:
        res = run(self.ticks(), self.strat(), market_sltp=MarketSlTpMode.ABSOLUTE)
        (o,) = res.orders
        assert (o.sl, o.tp) == (D("1998.20"), D("2004.20"))
        (tr,) = res.trades
        assert tr.exit_reason is ExitReason.END_OF_DATA  # SL 1998.20 never touched
        assert tr.trade.exit == D("1998.95")  # last bid 1999.00 - 0.05


def test_ttl_expiry() -> None:
    ticks = [
        tick(0, "2000.00", "2000.20"),
        tick(300, "2000.00", "2000.20"),
        tick(999, "2000.00", "2000.20"),
        tick(1000, "1989.00", "1989.20"),
    ]
    strat = ScriptedStrategy(
        {
            0: lambda t: signal(
                t,
                Side.BUY,
                OrderType.LIMIT,
                limit="1990.00",
                sl="1985.00",
                tp="1995.00",
                ttl_ms=1000,
            )
        }
    )
    res = run(ticks, strat)
    (o,) = res.orders
    assert o.state is OrderState.EXPIRED
    assert o.reason == "ttl"
    assert res.trades == []


class TestMarketableLimit:
    def ticks(self) -> list[Tick]:
        return [tick(0, "2000.00", "2000.20"), tick(300, "1999.00", "1999.20")]

    def strat(self) -> ScriptedStrategy:
        return ScriptedStrategy(
            {
                0: lambda t: signal(
                    t, Side.BUY, OrderType.LIMIT, limit="2000.00", sl="1995.00", tp="2010.00"
                )
            }
        )

    def test_rejected_by_default(self) -> None:
        (o,) = run(self.ticks(), self.strat()).orders
        assert o.state is OrderState.REJECTED

    def test_fill_at_market_option(self) -> None:
        res = run(self.ticks(), self.strat(), marketable_limit=MarketableLimitRule.FILL_AT_MARKET)
        (o,) = res.orders
        assert o.state is OrderState.FILLED
        assert o.fill_price == D("1999.25")  # ask 1999.20 + 0.05


def test_stop_entry_fills_worst_of_level_trigger_next() -> None:
    ticks = [
        tick(0, "2000.00", "2000.20"),  # BUY STOP 2002.00
        tick(300, "2000.30", "2000.50"),  # arrival, resting
        tick(400, "2001.80", "2002.00"),  # ask touches 2002.00 -> triggered
        tick(500, "2002.10", "2002.30"),  # next tick: max(2002.00, 2002.00, 2002.30) + 0.05
    ]
    strat = ScriptedStrategy(
        {
            0: lambda t: signal(
                t, Side.BUY, OrderType.STOP, limit="2002.00", sl="1999.00", tp="2010.00"
            )
        }
    )
    res = run(ticks, strat)
    (o,) = res.orders
    assert o.state is OrderState.FILLED
    assert o.fill_price == D("2002.35")
    assert o.fill_ts_ns == ticks[3].ts_ns


def test_insufficient_margin_rejected() -> None:
    # 1.00 lot x 100 oz x ~2000 / 500 = ~400 margin > 100 equity
    ticks = [tick(0, "2000.00", "2000.20"), tick(300, "2000.00", "2000.20")]
    strat = ScriptedStrategy(
        {0: lambda t: signal(t, Side.BUY, OrderType.MARKET, sl="1990.00", tp="2010.00")}
    )
    res = run(ticks, strat, FixedLotRisk("1.00"), initial_capital=D(100))
    (o,) = res.orders
    assert o.state is OrderState.REJECTED
    assert o.reason == "insufficient_margin"


def test_broker_stop_out() -> None:
    # 0.20 lot @ 2000.25 (ask 2000.20 + 0.05): margin 0.2 x 100 x 2000.25 / 500 = 80.01
    # equity at bid 1996.90: 100 - 0.70 + (1996.90 - 2000.25) x 20 = 32.30 -> 40.4% < 50%
    ticks = [
        tick(0, "2000.00", "2000.20"),
        tick(300, "2000.00", "2000.20"),
        tick(400, "1996.90", "1997.10"),
    ]
    strat = ScriptedStrategy(
        {0: lambda t: signal(t, Side.BUY, OrderType.MARKET, sl="1900.20", tp="2100.20")}
    )
    res = run(ticks, strat, FixedLotRisk("0.20"), initial_capital=D(100))
    (tr,) = res.trades
    assert tr.exit_reason is ExitReason.STOP_OUT
    assert tr.trade.exit == D("1996.85")
    assert tr.trade.closed_ts_ns == ticks[2].ts_ns


def test_sltp_not_checked_on_fill_tick() -> None:
    # The fill tick's bid (1999.90) is already below SL 1999.95; the SL may only trigger from
    # the next tick on.
    ticks = [
        tick(0, "2000.00", "2000.20"),
        tick(300, "2000.00", "2000.10"),
        tick(400, "1999.90", "1999.99"),  # fill at 2000.00
        tick(500, "1999.94", "2000.04"),  # SL triggered here
        tick(600, "1999.96", "2000.06"),  # fill = worst(1999.95, 1999.94, 1999.96) - 0.05
    ]
    strat = ScriptedStrategy(
        {
            0: lambda t: signal(
                t, Side.BUY, OrderType.LIMIT, limit="2000.00", sl="1999.95", tp="2010.00"
            )
        }
    )
    (tr,) = run(ticks, strat).trades
    assert tr.trade.opened_ts_ns == ticks[2].ts_ns
    assert tr.trade.closed_ts_ns == ticks[4].ts_ns
    assert tr.trade.exit == D("1999.89")


class KillOnPosition(FixedLotRisk):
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
        if positions:
            return [], [RiskAction(kind=RiskActionKind.KILL, position_id=None, reason="test")]
        return [], []


def test_kill_closes_at_market_after_latency_and_stops_trading() -> None:
    ticks = [
        tick(0, "2000.00", "2000.20"),  # BUY MARKET
        tick(300, "2000.00", "2000.20"),  # fill 2000.25; KILL decided at this tick
        tick(400, "2001.00", "2001.20"),  # close not yet arrived (300 + 200 = 500)
        tick(500, "2002.00", "2002.20"),  # close fills at 2002.00 - 0.05
        tick(600, "2003.00", "2003.20"),
    ]
    sigs = {
        0: lambda t: signal(t, Side.BUY, OrderType.MARKET, sl="1990.20", tp="2010.20"),
        2: lambda t: signal(t, Side.BUY, OrderType.MARKET, sl="1990.20", tp="2010.20"),
    }
    risk = KillOnPosition()
    res = run(ticks, ScriptedStrategy(sigs), risk)
    assert res.killed
    assert res.kill_reason == "test"
    assert res.kill_ts_ns == ticks[1].ts_ns
    (tr,) = res.trades
    assert tr.exit_reason is ExitReason.KILL
    assert tr.trade.exit == D("2001.95")
    assert tr.trade.closed_ts_ns == ticks[3].ts_ns
    assert len(risk.evaluated) == 1  # the post-kill signal was never evaluated
    assert res.decisions.shadow_signals == 1
    assert res.n_ticks == 4  # loop stops once flat after a kill


def test_risk_engine_gets_recv_time_and_live_account() -> None:
    ticks, strat = limit_buy_scenario()
    risk = FixedLotRisk()
    run(ticks, strat, risk)
    ((sig, account, now),) = risk.evaluated
    assert now == ticks[0].recv_ts_ns
    assert account.equity == D(1000)
    assert account.margin_level_pct is None
    assert sig.strategy_id == "scripted"


def test_rejects_wrong_strategy_id() -> None:
    ticks, _ = limit_buy_scenario()
    strat = ScriptedStrategy(
        {
            0: lambda t: signal(
                t, Side.BUY, OrderType.MARKET, sl="1990.20", tp="2010.20", sid="other"
            )
        }
    )
    with pytest.raises(ValueError, match="strategy_id"):
        run(ticks, strat)


def test_rejects_out_of_order_ticks() -> None:
    with pytest.raises(ValueError, match="order"):
        run([tick(10, "1", "1"), tick(5, "1", "1")], ScriptedStrategy({}))


def test_adr011_limits_every_tick_with_working_orders() -> None:
    ticks, strat = limit_buy_scenario()
    risk = FixedLotRisk()
    run(ticks, strat, risk)
    # one check_limits per tick, at the tick's receive time
    assert [now for now, _ in risk.limit_calls] == [t.recv_ts_ns for t in ticks]
    # the order is working from tick 0 (in flight) until it fills on tick 4
    assert [n for _, n in risk.limit_calls] == [0, 1, 1, 1, 0, 0, 0, 0]
    # evaluate on tick 0 ran after check_limits on tick 0, with no working orders yet
    assert risk.evaluated_working == [0]


def test_market_order_with_sltp_on_wrong_side_of_quote_is_refused_locally() -> None:
    # BUY MARKET with SL above the ask: the gateway refuses it before sending (FixedLotRisk
    # approves everything, so this exercises the gateway rule alone).
    ticks = [tick(0, "2000.00", "2000.20"), tick(300, "2000.00", "2000.20")]
    strat = ScriptedStrategy(
        {0: lambda t: signal(t, Side.BUY, OrderType.MARKET, sl="2000.30", tp="2010.00")}
    )
    res = run(ticks, strat)
    (o,) = res.orders
    assert o.state is OrderState.REJECTED
    assert o.reason == "refused_locally_sltp_wrong_side"
    assert res.trades == []


def test_minimum_commission_applied_to_trade() -> None:
    # Same TP scenario at 0.01 lot with a 0.50 USD minimum per side:
    # gross 3.80 x 0.01 x 100 = 3.80; commission 2 x max(0.035, 0.50) = 1.00; net 2.80
    ticks, strat = limit_buy_scenario()
    spec = synth_spec().model_copy(update={"min_commission_per_side": D("0.50")})
    res = run_backtest(ticks, strat, FixedLotRisk("0.01"), spec, settings())
    (tr,) = res.trades
    assert tr.trade.pnl_gross == D("3.80")
    assert tr.trade.costs == D("1.00")
    assert tr.trade.pnl_net == D("2.80")
