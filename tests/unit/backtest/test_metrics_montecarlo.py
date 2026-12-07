"""Metrics and Monte Carlo against hand-calculated values."""

from __future__ import annotations

import math
from decimal import Decimal as D
from uuid import UUID

import pytest

from backtest.fills import ExitReason
from backtest.metrics import compute_metrics, sharpe, sortino
from backtest.montecarlo import BootstrapMode, KillThresholds, day_blocks, run_monte_carlo
from backtest.records import (
    BacktestResult,
    DayRecord,
    DecisionStats,
    OrderRecord,
    TradeRecord,
)
from engine.config import GateConfig, RiskConfig
from engine.contracts import ClosedTrade, OrderState, OrderType, Side
from engine.gate.sharpe_gate import per_trade_return, rolling_sharpe
from tests.unit.backtest.conftest import T0, S

DAY = 86_400 * S


def trade(i: int, pnl_net: str, *, pre: str, day: int = 0, hold_s: int = 60) -> TradeRecord:
    net = D(pnl_net)
    commission = D("1.00")
    opened = T0 + day * DAY + i * 600 * S
    return TradeRecord(
        trade=ClosedTrade(
            position_id=i,
            strategy_id="s",
            side=Side.BUY,
            lots=D("0.10"),
            entry=D("2000"),
            exit=D("2000"),
            pnl_gross=net + commission,
            costs=commission,
            pnl_net=net,
            opened_ts_ns=opened,
            closed_ts_ns=opened + hold_s * S,
        ),
        exit_reason=ExitReason.TP if net > 0 else ExitReason.SL,
        order_type=OrderType.LIMIT,
        signal_ts_ns=opened,
        commission=commission,
        spread_cost=D("0.50"),
        slippage_cost=D("0.25"),
        pnl_pre_cost=D(pre),
        equity_before=D(100),
        initial_risk=D(10),
        mae=D(-2),
    )


def order(i: int, state: OrderState, reason: str, ot: OrderType = OrderType.LIMIT) -> OrderRecord:
    return OrderRecord(
        order_id=i,
        client_order_id=UUID(int=i),
        strategy_id="s",
        side=Side.BUY,
        order_type=ot,
        lots=D("0.10"),
        limit_price=D(1) if ot is not OrderType.MARKET else None,
        sl=D(1),
        tp=D(2),
        decision_ns=T0,
        arrival_ns=T0,
        expiry_ns=None,
        ref_price=D(1),
        state=state,
        reason=reason,
    )


def result(
    trades: list[TradeRecord], days: list[DayRecord], orders: list[OrderRecord]
) -> BacktestResult:
    return BacktestResult(
        strategy_id="s",
        initial_capital=D(100),
        final_balance=D(110),
        final_equity=D(110),
        first_ts_ns=T0,
        last_ts_ns=T0 + 4 * DAY,
        trade_start_ns=T0,
        n_ticks=1000,
        trades=trades,
        orders=orders,
        equity=[],
        days=days,
        risk_events=[],
        decisions=DecisionStats(signals=6, approved=5, rejected=1, reject_reasons={"spread": 1}),
        max_drawdown_pct=D("0.12"),
        max_drawdown_usd=D("13.2"),
        killed=False,
        kill_reason=None,
        kill_ts_ns=None,
        entries_blocked_actions=0,
    )


class TestMetrics:
    def test_ratio_helpers(self) -> None:
        r = [0.1, -0.05, 0.1, -0.05]
        # mean 0.025, sd(ddof=1) = sqrt(4 x 0.075^2 / 3) = 0.0866025
        assert sharpe(r) == pytest.approx(0.025 / math.sqrt(0.0075))
        # downside dev = sqrt((0.0025 + 0.0025) / 4) = 0.0353553
        assert sortino(r) == pytest.approx(0.025 / math.sqrt(0.00125))
        assert sharpe([0.1]) is None
        assert sharpe([0.1, 0.1]) is None  # zero variance
        assert sortino([0.1, 0.2]) is None  # no downside

    def test_compute_metrics(self) -> None:
        trades = [
            trade(0, "10", pre="12", hold_s=60),
            trade(1, "-5", pre="-3", hold_s=120),
            trade(2, "10", pre="12", day=1, hold_s=60),
            trade(3, "-5", pre="-3", day=1, hold_s=120),
        ]
        days = [
            DayRecord(T0, D(100), D(105), 2, True),
            DayRecord(T0 + DAY, D(105), D(110), 2, True),
            DayRecord(T0 + 2 * DAY, D(110), D(110), 0, True),
            DayRecord(T0 - DAY, D(100), D(100), 0, False),  # warmup: excluded
        ]
        orders = [
            order(1, OrderState.FILLED, "filled"),
            order(2, OrderState.FILLED, "filled"),
            order(3, OrderState.FILLED, "filled", OrderType.MARKET),
            order(4, OrderState.FILLED, "filled", OrderType.MARKET),
            order(5, OrderState.EXPIRED, "ttl"),
            order(6, OrderState.CANCELLED, "end_of_data"),  # excluded from fill rate
            order(7, OrderState.REJECTED, "refused_locally_sltp_wrong_side"),  # never sent
        ]
        m = compute_metrics(result(trades, days, orders))
        a = m["after_costs"]
        assert a["n_trades"] == 4
        assert a["win_rate"] == 0.5
        assert a["expectancy_usd"] == "2.50"
        assert a["expectancy_return_equity"] == pytest.approx(0.025)
        assert a["expectancy_r"] == pytest.approx(0.25)  # 2.5 / 10
        assert a["profit_factor"] == pytest.approx(2.0)
        assert a["sharpe_per_trade_equity"] == pytest.approx(0.025 / math.sqrt(0.0075))
        # gate basis: pnl_net / (0.10 lot x 2000) = 0.05, -0.025, ... -> same ratio here
        assert a["sharpe_per_trade_gate"] == pytest.approx(0.025 / math.sqrt(0.0075))
        assert a["avg_hold_s"] == pytest.approx(90.0)
        assert a["net_pnl_usd"] == "10.00"
        assert a["total_return_pct"] == pytest.approx(10.0)
        assert a["max_drawdown_pct"] == pytest.approx(12.0)
        assert a["n_trading_days"] == 3
        assert a["trades_per_day"] == pytest.approx(4 / 3)
        daily = [0.05, 110 / 105 - 1, 0.0]
        mean = sum(daily) / 3
        sd = math.sqrt(sum((x - mean) ** 2 for x in daily) / 2)
        assert a["sharpe_daily_annualised"] == pytest.approx(mean / sd * math.sqrt(252))
        c = m["costs"]
        # pre-cost 18, after-cost 10 -> costs 8 = 44.44% of pre-cost
        assert c["total_execution_and_commission_usd"] == "8.00"
        assert c["costs_pct_of_pre_cost_pnl"] == pytest.approx(800 / 18)
        assert c["commission_usd"] == "4.00"
        assert m["pre_cost"]["net_pnl_usd"] == "18.00"
        # pre-cost gate basis: 12/200, -3/200 alternating: mean 0.0225, sd sqrt(0.001875)
        assert m["pre_cost"]["sharpe_per_trade_gate"] == pytest.approx(0.0225 / math.sqrt(0.001875))
        assert "gate" not in m
        e = m["execution"]
        assert e["orders_sent"] == 5
        assert e["fill_rate"] == pytest.approx(0.8)
        assert e["by_type"]["LIMIT"]["fill_rate"] == pytest.approx(2 / 3)
        assert e["exit_reasons"] == {"SL": 2, "TP": 2}
        assert m["decisions"]["reject_reasons"] == {"spread": 1}
        assert "sharpe_daily_annualised" in m["definitions"]

    def test_gate_replay(self) -> None:
        # gate returns 0.05, -0.025, 0.05, -0.025; window 3, min 2, threshold 0.2
        trades = [
            trade(0, "10", pre="12"),
            trade(1, "-5", pre="-3"),
            trade(2, "10", pre="12"),
            trade(3, "-5", pre="-3"),
        ]
        cfg = GateConfig(
            sharpe_threshold=D("0.2"), min_trades=2, window_trades=3, shadow_when_disabled=True
        )
        g = compute_metrics(result(trades, [], []), cfg)["gate"]
        # before k=0: empty; k=1: n=1; k=2: [.05,-.025] Sharpe 0.236 -> open;
        # k=3: [.05,-.025,.05] Sharpe 0.577 -> open
        assert g["fraction_of_trades_gate_open"] == 0.5
        assert g["net_pnl_usd_of_gate_open_trades"] == "5.00"
        # final window [-.025, .05, -.025]: mean 0 -> Sharpe 0 < 0.2
        assert g["final_rolling_sharpe"] == 0.0
        assert g["open_at_end"] is False
        assert g["final_window_n"] == 3

    def test_gate_metric_uses_engine_gate_functions(self) -> None:
        trades = [trade(0, "10", pre="1"), trade(1, "-4", pre="1"), trade(2, "7", pre="1")]
        expected = rolling_sharpe([per_trade_return(t.trade) for t in trades])  # type: ignore[misc]
        got = compute_metrics(result(trades, [], []))["after_costs"]["sharpe_per_trade_gate"]
        assert expected is not None
        assert got == float(expected)

    def test_no_trades(self) -> None:
        m = compute_metrics(result([], [DayRecord(T0, D(100), D(100), 0, True)], []))
        assert m["after_costs"]["n_trades"] == 0
        assert m["execution"]["fill_rate"] is None
        assert m["costs"]["costs_pct_of_pre_cost_pnl"] is None


TH = KillThresholds(hard_loss_pct=0.5, trailing_dd_pct=0.4, daily_loss_pct=0.25)


class TestMonteCarlo:
    def test_thresholds_from_locked_risk_config(self, risk_cfg: RiskConfig) -> None:
        assert KillThresholds.from_risk(risk_cfg) == TH

    def test_steady_losses_hit_trailing_kill_on_day_5(self) -> None:
        # one -10% trade per day: 0.9^5 = 0.59049 <= 0.6 x peak(1.0) -> day 5, trade 5
        mc = run_monte_carlo([[(-0.1, -0.1)]], 1.0, TH, n_paths=50, horizon_days=20)
        c = mc["combined"]
        assert c["p_kill_any"] == 1.0
        assert c["p_trailing_dd_kill"] == 1.0
        assert c["p_hard_loss_kill"] == 0.0
        assert c["median_days_to_ruin"] == 5.0
        assert c["median_trades_to_ruin_given_ruin"] == 5.0
        assert c["terminal_equity_pct_of_start"]["p50"] == pytest.approx(60.0)
        # Hard -50% alone: 0.9^7 = 0.478 -> day 7
        assert mc["hard_loss_only"]["median_days_to_ruin"] == 7.0
        assert mc["hard_loss_only"]["p_hard_loss_kill"] == 1.0

    def test_daily_limit_stops_day_then_kill(self) -> None:
        # three -10% trades a day. Day 1: 0.9, 0.81, 0.729 <= 0.75 -> daily stop at 0.75.
        # Day 2: 0.675, 0.6075, 0.54675: crosses 0.6 (trailing) before 0.5625 (daily) -> kill
        mc = run_monte_carlo([[(-0.1, -0.1)] * 3], 1.0, TH, n_paths=10, horizon_days=5)
        c = mc["combined"]
        assert c["p_daily_limit_any"] == 1.0
        assert c["daily_limit_days_per_path_mean"] == 1.0
        assert c["median_days_to_ruin"] == 2.0
        assert c["median_trades_to_ruin_given_ruin"] == 6.0

    def test_intratrade_excursion_can_kill_a_winning_trade(self) -> None:
        # +5% trade whose trough is -45%: with no daily limit the trailing kill (0.6) binds
        no_daily = KillThresholds(0.5, 0.4, None)
        mc = run_monte_carlo([[(0.05, -0.45)]], 1.0, no_daily, n_paths=10, horizon_days=3)
        assert mc["combined"]["median_days_to_ruin"] == 1.0
        # with the -25% daily limit, it binds first (close at 0.75); the kill comes on day 2
        mc = run_monte_carlo([[(0.05, -0.45)]], 1.0, TH, n_paths=10, horizon_days=3)
        assert mc["combined"]["median_days_to_ruin"] == 2.0
        assert mc["combined"]["p_daily_limit_any"] == 1.0

    def test_steady_gains_compound(self) -> None:
        mc = run_monte_carlo([[(0.01, 0.0)]], 125.0, TH, n_paths=20, horizon_days=10)
        c = mc["combined"]
        assert c["p_kill_any"] == 0.0
        assert c["median_days_to_ruin"] is None
        assert c["terminal_equity_pct_of_start"]["p50"] == pytest.approx(101**10 / 100**9)

    def test_untradeable_floor(self) -> None:
        mc = run_monte_carlo(
            [[(-0.1, -0.1)]],
            1.0,
            KillThresholds(None, None, None),
            n_paths=5,
            horizon_days=10,
            min_equity=0.75,
        )
        # 0.9, 0.81, 0.729 < 0.75 -> the 4th trade cannot be sized (day 4)
        assert mc["combined"]["p_untradeable"] == 1.0
        assert mc["combined"]["median_days_to_ruin_given_ruin"] == 4.0

    @pytest.mark.parametrize("mode", list(BootstrapMode))
    def test_deterministic_and_seed_sensitive(self, mode: BootstrapMode) -> None:
        blocks = [[(0.03, -0.02), (-0.04, -0.05)], [], [(0.02, -0.01)], [(-0.06, -0.08)] * 2]
        a = run_monte_carlo(blocks, 125.0, TH, n_paths=500, horizon_days=60, seed=3, mode=mode)
        b = run_monte_carlo(blocks, 125.0, TH, n_paths=500, horizon_days=60, seed=3, mode=mode)
        c = run_monte_carlo(blocks, 125.0, TH, n_paths=500, horizon_days=60, seed=4, mode=mode)
        assert a == b
        assert a["combined"] != c["combined"]

    def test_day_blocks_from_result(self) -> None:
        trades = [trade(0, "10", pre="12"), trade(1, "-5", pre="-3", day=2)]
        days = [
            DayRecord(T0 - DAY, D(100), D(100), 0, False),
            DayRecord(T0, D(100), D(110), 1, True),
            DayRecord(T0 + DAY, D(110), D(110), 0, True),
            DayRecord(T0 + 2 * DAY, D(110), D(105), 1, True),
        ]
        blocks = day_blocks(result(trades, days, []))
        assert blocks == [[(0.1, -0.02)], [], [(-0.05, -0.02)]]  # mae -2 / equity 100

    def test_rejects_empty_input(self) -> None:
        with pytest.raises(ValueError, match="no trading days"):
            run_monte_carlo([], 1.0, TH)
