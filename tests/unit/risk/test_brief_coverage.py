"""Traceability: every BRIEF §5 rule maps to at least one named test that exists.

If a test is renamed or removed, this fails, so the rule-to-test map can't silently rot.
"""

from __future__ import annotations

import importlib

import pytest

SIZING = "tests.unit.risk.test_sizing"
CHECKS = "tests.unit.risk.test_checks"
LIMITS = "tests.unit.risk.test_limits"
MARGIN = "tests.unit.risk.test_margin_guard"
FILTERS = "tests.unit.risk.test_filters"
ENGINE = "tests.unit.risk.test_engine"
PROPS = "tests.unit.risk.test_properties"
GATE = "tests.unit.gate.test_sharpe_gate"

BRIEF_5_RULES: dict[str, list[tuple[str, str]]] = {
    "5 pure, deterministic functions": [
        (ENGINE, "test_no_clock_reads_and_no_io"),
        (ENGINE, "test_same_inputs_same_decisions"),
    ],
    "5.1A margin_budget = equity x margin_usage": [
        (SIZING, "test_margin_budget_is_equity_times_margin_usage"),
    ],
    "5.1A budget recomputed from current equity (compounding)": [
        (SIZING, "test_mode_a_budget_recomputed_from_current_equity_compounds"),
    ],
    "5.1A tranches, first entry uses tranche 1": [
        (SIZING, "test_mode_a_first_entry_uses_tranche_1"),
        (SIZING, "test_mode_a_second_and_third_entries_use_tranches_2_and_3"),
        (SIZING, "test_mode_a_all_tranches_used_skips"),
    ],
    "5.1A tranches=[1.0] is all margin on one order": [
        (SIZING, "test_mode_a_single_tranche_is_all_margin_on_one_order"),
    ],
    "5.1A add only if every position in profit and SL at breakeven or better": [
        (SIZING, "test_add_on_allowed_only_when_all_in_profit_and_sl_at_breakeven"),
        (CHECKS, "test_tranche_3_blocked_when_positions_1_and_2_not_at_breakeven"),
        (CHECKS, "test_add_on_blocked_when_a_position_is_losing"),
    ],
    "5.1A total margin never exceeds margin_budget": [
        (SIZING, "test_mode_a_total_margin_never_exceeds_budget"),
        (PROPS, "test_sizing_never_exceeds_the_margin_budget"),
    ],
    "5.1A volume = floor_to_step(tranche_margin / em_per_min_lot) x min_lot": [
        (SIZING, "test_mode_a_volume_formula_matches_brief"),
        (SIZING, "test_equity_below_min_lot_margin_skips"),
        (SIZING, "test_expected_margin_above_budget_skips"),
    ],
    "5.1B fixed fractional with max effective leverage": [
        (SIZING, "test_mode_b_risks_fraction_of_equity_at_sl"),
        (SIZING, "test_mode_b_capped_by_max_effective_leverage"),
        (SIZING, "test_mode_b_min_lot_exceeds_risk_skips"),
    ],
    "5.1 every entry carries SL and TP": [
        (CHECKS, "test_every_entry_requires_sl_and_tp_on_correct_sides"),
        (CHECKS, "test_engine_never_approves_signal_with_invalid_sl"),
        (PROPS, "test_engine_decisions_respect_volume_sl_tp_and_loss_invariants"),
    ],
    "5.1 loss at SL incl. spread, commission, slippage <= max_loss x equity": [
        (CHECKS, "test_loss_at_sl_includes_spread_commission_and_slippage"),
        (CHECKS, "test_max_loss_per_trade_resizes_volume"),
        (CHECKS, "test_min_lot_breaching_max_loss_skips_with_reason"),
    ],
    "5.1 SL clearly inside the stop-out distance": [
        (CHECKS, "test_stop_out_distance_resizes_volume"),
        (CHECKS, "test_stop_out_distance_skips_when_even_min_lot_fails"),
    ],
    "5.1 round down to step, respect min and max volume": [
        (SIZING, "test_floor_to_step_rounds_down"),
        (CHECKS, "test_volume_rules_min_max_step"),
        (CHECKS, "test_volume_rounded_down_to_step_and_capped_at_max"),
        (PROPS, "test_realistic_signals_mostly_approved_and_always_within_limits"),
    ],
    "5.2 daily loss limit: close everything, no entries until next trading day": [
        (LIMITS, "test_daily_limit_crossing_mid_trade_closes_everything_and_locks"),
        (LIMITS, "test_daily_lock_persists_after_equity_recovers_and_releases_next_trading_day"),
    ],
    "5.2 consecutive losses: cooldown": [
        (LIMITS, "test_three_consecutive_losses_start_30_minute_cooldown"),
    ],
    "5.2 trailing drawdown from peak: kill switch": [
        (LIMITS, "test_trailing_drawdown_40pct_from_peak_triggers_kill"),
    ],
    "5.2 hard loss from starting capital: kill switch": [
        (LIMITS, "test_hard_loss_50pct_from_start_capital_triggers_kill"),
    ],
    "5.2 max open positions, same direction": [
        (CHECKS, "test_max_positions_blocks_new_entries"),
        (CHECKS, "test_same_direction_only_no_hedging"),
        (CHECKS, "test_same_direction_enforced_by_engine"),
    ],
    "5.2 max new orders per minute: throttle": [
        (CHECKS, "test_engine_throttles_the_eleventh_approval_within_a_minute"),
    ],
    "5.2 kill switch latched, manual reset only": [
        (LIMITS, "test_kill_latch_survives_recovery_and_blocks_every_entry"),
        (LIMITS, "test_external_kill_and_restore_from_persistent_flag"),
    ],
    "5.3 margin level < 100%: no entries, alert": [
        (MARGIN, "test_margin_level_below_100_blocks_entries_and_warns"),
    ],
    "5.3 margin level < 70%: close worst position, never wait for 50%": [
        (MARGIN, "test_margin_level_below_70_closes_worst_position"),
        (MARGIN, "test_margin_guard_never_waits_for_broker_stop_out"),
    ],
    "5.4 spread guard": [
        (FILTERS, "test_spread_above_max_blocks_entry"),
    ],
    "5.4 daily break from schedule, +/- N minutes, DST": [
        (FILTERS, "test_daily_break_blocks_from_buffer_before_until_buffer_after"),
        (FILTERS, "test_daily_break_follows_dst_shifted_schedule"),
        (FILTERS, "test_session_crossing_midnight_utc_is_open_across_midnight"),
        (FILTERS, "test_session_crossing_the_week_boundary"),
    ],
    "5.4 option to close positions before the daily break": [
        (FILTERS, "test_optional_flatten_before_daily_break"),
    ],
    "5.4 news blackout +/- buffer, option to close first": [
        (FILTERS, "test_empty_news_calendar_never_blocks"),
        (FILTERS, "test_news_blackout_window_is_inclusive_plus_minus_buffer"),
        (FILTERS, "test_overlapping_news_windows_merge"),
        (FILTERS, "test_news_blackout_in_engine_and_optional_flatten"),
    ],
    "5.4 weekend: close all before the Friday close": [
        (FILTERS, "test_entries_blocked_and_positions_flattened_before_friday_close"),
        (FILTERS, "test_holiday_close_flattens_like_the_weekly_close"),  # ADR-016
    ],
    "5.4 holidays / early closes treated as closed (ADR-016)": [
        (FILTERS, "test_holiday_window_is_market_closed_with_buffers"),
        (FILTERS, "test_overlapping_holiday_windows_block_continuously"),
        (FILTERS, "test_evaluate_blocks_entries_on_a_holiday_from_the_spec"),
    ],
    "5.4 stale data: no new orders, alert": [
        (FILTERS, "test_stale_data_blocks_new_orders"),
        (FILTERS, "test_stale_data_alerts_once"),
    ],
    "5.4 disconnected: no new orders until reconciled": [
        (FILTERS, "test_disconnected_blocks_until_reconciled"),
    ],
    "5.5 rolling Sharpe after costs per strategy": [
        (GATE, "test_sharpe_is_measured_after_costs"),
        (GATE, "test_window_rolls_old_trades_out"),
    ],
    "5.5 trade only if Sharpe >= threshold and >= min_trades": [
        (GATE, "test_disabled_until_min_trades"),
        (GATE, "test_threshold_is_inclusive"),
        (GATE, "test_enabled_implies_min_trades_and_threshold"),
    ],
    "5.5 optionally seeded from recent backtest (ADR-015)": [
        (GATE, "test_seed_from_backtest_enables_the_gate"),
        (GATE, "test_seeded_trades_counted_and_pushed_out_by_real_trades"),
        (GATE, "test_seed_after_real_trades_is_refused"),
    ],
    "5.5 otherwise shadow signals": [
        (GATE, "test_disabled_below_threshold_and_shadow_signals"),
    ],
    "5.5 rank by gated Sharpe, top-ranked owns the margin budget": [
        (GATE, "test_ranking_orders_enabled_strategies_and_top_owns_the_budget"),
    ],
}


@pytest.mark.parametrize("rule", sorted(BRIEF_5_RULES))
def test_every_brief_5_rule_has_a_named_test(rule: str) -> None:
    refs = BRIEF_5_RULES[rule]
    assert refs, rule
    for module, name in refs:
        mod = importlib.import_module(module)
        assert callable(getattr(mod, name, None)), f"{rule}: missing {module}::{name}"
