# GO-LIVE CHECKLIST (BRIEF §10 Phase 7 → 8)

- **Owner:** qa-verifier.
- **Last filled in:** 2026-12-07, at `e95f72d` plus the Wave 3 docs.
- **Rule:** qa-verifier **reports**; it never approves going live. **The human decides** (BRIEF §10 Phase 8, CLAUDE.md human gate 1). Going live also needs the `--i-approve-live` flag, which is human only.

**Statuses:**
- **PASS:** verified, with the evidence linked. Test ids are pytest node ids; run `uv run pytest <id>`.
- **FAIL:** verified not met.
- **PENDING:** cannot be verified yet. The *Closes when* column says what evidence will close it.

"Offline" means proven against the in-process fake broker, or by unit, property or replay tests. "Demo" means it must also be shown on the real IC Markets demo account, which is impossible today because the Open API app is not yet activated.

## Summary

| Area | PASS | FAIL | PENDING |
|---|---|---|---|
| A. Hard rules (BRIEF §12) | 7 | 0 | 0 |
| B. Risk controls (BRIEF §5), offline | 21 | 0 | 0 |
| C. Testing and pre-flight (BRIEF §11) | 10 | 0 | 0 |
| D. Connectivity and execution (BRIEF §3, §6) | 9 (offline) | 0 | 5 (demo part) |
| E. Phase exit criteria (BRIEF §10) | 2 (E-5 on synthetic data only) | 0 | 6 |
| F. Demo forward-test evidence | 0 | 0 | 9 |
| G. Human decisions | 0 | 1 | 7 |

**Bottom line today: NOT READY FOR LIVE.** No demo evidence exists yet (section F). The only quantitative evidence is synthetic, and it shows no after-cost edge and near-certain ruin at USD 125 under the current sizing (G-4). Both are for the human to weigh; nothing here is a recommendation to go live.

---

## A. Hard rules (BRIEF §12)

| ID | Rule | Evidence | Status |
|---|---|---|---|
| A-1 | No hardcoded symbol spec, leverage or commission | Spec, tiers and commission come from the broker at runtime: `tests/unit/core/test_main_spec_archive.py::test_engine_archives_spec_at_startup_and_on_change`, `tests/unit/transport/test_convert_spec.py::test_commission_usd_per_lot`. The risk engine and fake broker take the spec as input (`tests/fakes/specs.py` is test-only) | PASS |
| A-2 | No entry without SL **and** TP attached | Risk: `tests/property/test_risk_invariants.py::test_approved_decisions_carry_the_signal_sl_and_tp`, `::test_sl_or_tp_on_the_wrong_side_is_never_approved`. Wire: MARKET orders carry relative SL/TP, LIMIT/STOP absolute (`engine/transport/gateway.py` `build_order`). Replay: `tests/replay/test_replay_determinism.py::test_every_order_is_protected_and_nothing_is_resent` | PASS |
| A-3 | No resend after a timeout without reconciling | `tests/fault/test_fault_injection.py::test_disconnect_mid_order_reconnects_reconciles_and_never_duplicates` (3 variants), `tests/unit/orders/test_manager.py::test_outcome_unknown_is_resolved_by_label_never_resent`; the fake broker's `violations` is empty in every fault test | PASS |
| A-4 | Secrets never committed or logged | `tests/unit/auth/test_session.py::test_secrets_never_logged`, `tests/unit/auth/test_credentials.py::test_fix_secret_never_in_repr`; `.env*` and `state/openapi_tokens.json` are git-ignored | PASS |
| A-5 | No risk-default change, and no demo → live, without the human | `config/risk.yaml` is locked (permission deny rule); `tests/unit/core/test_config.py::test_risk_values_are_exact_decimals_matching_brief_5`, `::test_live_requires_explicit_approval`, `tests/unit/auth/test_credentials.py::test_require_demo_env`, `::test_openapi_refuses_live` | PASS |
| A-6 | The broker's 50% stop-out is never the control relied on | 70% guard + SL kept inside the 70% level: `tests/property/test_risk_invariants.py::test_margin_guard_acts_before_the_broker_stop_out` (fake broker: 0 stop-outs on falling paths), `::test_margin_level_below_70_closes_the_worst_position`, `::test_sl_is_hit_before_the_broker_stop_out` | PASS |
| A-7 | No Sharpe or backtest metric without costs | `tests/unit/gate/test_sharpe_gate.py::test_sharpe_is_measured_after_costs`, `tests/property/test_sharpe_gate_invariants.py::test_losing_after_costs_is_never_enabled`, `tests/unit/backtest/test_cost_model.py::test_round_trip_cost_hurdle`; a frictionless run can't be used as a gate seed (`tests/unit/backtest/test_seed.py::test_frictionless_oos_cannot_be_written_as_seed`) | PASS |

## B. Risk controls (BRIEF §5), offline

Every item has independent property tests (written from the BRIEF, mutation-checked) in `tests/property/`. The line-by-line review is `docs/reviews/risk_review.md`: no CRITICAL or HIGH finding open; R-5 (LOW) is pending demo evidence (see F-5).

| ID | Requirement | Evidence (`tests/property/test_risk_invariants.py::` unless stated) | Status |
|---|---|---|---|
| B-1 | §5.1 budget = equity × 0.90, recomputed per entry | `test_total_margin_never_exceeds_the_budget` | PASS |
| B-2 | §5.1 tranches 0.6/0.25/0.15 | `test_entry_k_uses_at_most_tranche_k`, `test_brief_sizing_formula_at_125_usd` | PASS |
| B-3 | §5.1 add only if all in profit with SL ≥ breakeven | `test_add_requires_all_in_profit_with_sl_at_breakeven` | PASS |
| B-4 | §5.1 volume multiple of step, ≥ min, ≤ max, else skip and log | `test_volume_is_a_valid_step_multiple_or_the_trade_is_skipped`, `test_trade_is_skipped_when_even_the_minimum_lot_is_too_risky` | PASS |
| B-5 | §5.1 loss at SL (+ spread, round-trip commission incl. minimum, slippage buffer) ≤ 20% equity; resize | `test_loss_at_sl_is_within_the_per_trade_limit`, `test_brief_sizing_formula_at_125_usd` (5 worked cases) | PASS |
| B-6 | §5.1 SL inside the stop-out distance | `test_sl_is_hit_before_the_broker_stop_out` (engine is stricter: 70%) | PASS |
| B-7 | §5.2 daily −25% → close all, locked until the next trading day | `test_daily_limit_flattens_and_blocks`, `test_daily_lock_persists_after_equity_recovers`; E2E `tests/fault/test_fault_injection.py::test_daily_limit_flattens_and_blocks_until_next_day`; review R-2 test `tests/integration/test_risk_review.py::test_r2_daily_lock_is_not_relatched_by_a_pre_boundary_account` | PASS |
| B-8 | §5.2 3 consecutive losses → 30-min cooldown, across the daily break and across restarts | `test_consecutive_losses_start_a_cooldown`, `test_cooldown_ends_after_its_duration`, `test_loss_streak_spans_the_daily_break`; E2E `tests/fault/test_fault_injection.py::test_restart_mid_loss_streak_keeps_the_streak` | PASS |
| B-9 | §5.2 trailing −40% → kill | `test_trailing_drawdown_fires_the_kill_switch`, `test_kill_thresholds_are_inclusive` | PASS |
| B-10 | §5.2 hard −50% from start → kill | `test_hard_loss_from_start_fires_the_kill_switch`, `test_kill_thresholds_are_inclusive` | PASS |
| B-11 | §5.2 max 3 positions, same direction | `test_max_open_positions_blocks_new_entries`, `test_never_opposite_direction` | PASS |
| B-12 | §5.2 max 10 new orders/min | `tests/fault/test_fault_injection.py::test_signal_burst_respects_the_order_throttle` | PASS |
| B-13 | §5.2 kill switch: cancel, close, stop, persistent flag, manual (CLI) reset | `tests/fault/test_fault_injection.py::test_kill_switch_flattens_in_under_2s_and_survives_restart`, `::test_kill_flag_file_triggers_the_kill_switch`, `tests/unit/ops/test_kill_switch.py`; CLI refusals exercised for RUNBOOK §3 | PASS |
| B-14 | §5.3 margin level < 100% → no entries + alert | `test_margin_level_below_100_blocks_and_warns` | PASS |
| B-15 | §5.3 margin level < 70% → close the worst position | `test_margin_level_below_70_closes_the_worst_position`, `test_margin_guard_acts_before_the_broker_stop_out` | PASS |
| B-16 | §5.4 spread guard | `test_spread_above_max_blocks_entry` | PASS |
| B-17 | §5.4 daily break, weekend and holidays (ADR-016) | `tests/unit/risk/` (risk-engine), E2E `tests/fault/test_fault_injection.py::test_holiday_close_blocks_entries_and_flattens_before_it` | PASS |
| B-18 | §5.4 news blackout | `tests/unit/risk/` (risk-engine); `config/news_calendar.yaml` is human-maintained | PASS |
| B-19 | §5.4 stale data / disconnected → no new orders + alert | `test_stale_or_disconnected_blocks_entry`; E2E `tests/fault/test_fault_injection.py::test_stale_data_blocks_new_orders_and_alerts`, `::test_silent_feed_raises_a_critical_stale_alert_and_never_arms` | PASS |
| B-20 | §5.5 rolling Sharpe after costs, min trades, threshold; rank; shadow when disabled | `tests/property/test_sharpe_gate_invariants.py` (7), `tests/unit/gate/test_sharpe_gate.py` | PASS |
| B-21 | §5.5 gate seeded from backtest (ADR-015); no seed → shadow + alert | E2E `tests/fault/test_fault_injection.py::test_without_a_gate_seed_every_signal_is_shadow_and_an_alert_says_why`, `::test_with_a_gate_seed_the_strategy_executes` | PASS |

## C. Testing and pre-flight (BRIEF §11)

| ID | Requirement | Evidence | Status |
|---|---|---|---|
| C-1 | Unit tests for every sizing, risk and filter function | `tests/unit/risk/`, `tests/unit/gate/` (risk-engine) | PASS |
| C-2 | Property-based tests | `tests/property/` (46 tests; 14 + 3 mutants all caught; see `docs/reviews/risk_review.md` §Method) | PASS |
| C-3 | Replay determinism (same ticks → same decisions) | `tests/replay/test_replay_determinism.py`: across runs, across processes with different hash seeds, Parquet vs memory | PASS |
| C-4 | Fault injection: disconnect mid-order, duplicate events, rejected orders, partial fills, stale data, token expiry, clock skew | `tests/fault/test_fault_injection.py` (22 scenarios; 21 of them ran 5/5 green under CPU load), `tests/fakes/test_fake_broker.py` (rejections, partial fills), `tests/unit/auth/test_session.py::test_expired_token_refreshes_once_then_authorises` | PASS |
| C-5 | Pre-flight: environment shown loudly | Log line `xau-exec starting: ENV=DEMO …` (`engine/main.py`); `tests/unit/core/test_config.py::test_repo_config_loads_as_demo_with_openapi_route` | PASS |
| C-6 | Pre-flight: symbol spec loaded | `engine/main.py` `_check_static_preflight` (empty schedule → refuse); `tests/unit/core/test_main_spec_archive.py` | PASS |
| C-7 | Pre-flight: kill flag clear (or the engine starts killed) | E2E `test_kill_switch_flattens_in_under_2s_and_survives_restart`; RUNBOOK §2 drill | PASS |
| C-8 | Pre-flight: clock in sync | E2E `tests/fault/test_fault_injection.py::test_large_clock_skew_is_caught_by_preflight`, `::test_small_clock_skew_does_not_block_trading` | PASS |
| C-9 | The watchdog keeps the §5 controls from going silently offline | E2E `::test_m1_watchdog_kills_when_risk_checks_keep_failing`, `::test_m1_watchdog_kills_when_risk_checks_never_succeed` (both fail with the watchdog disabled) | PASS |
| C-10 | Pre-flight: reconciliation clean | After the startup reconcile, any position without one of our strategies' labels (ADR-014) or any working order without our client id is a pre-flight error plus one CRITICAL `RECONCILE_MISMATCH`, and the strategy loop does not arm (`engine/main.py`). The risk loop, protection and the kill switch keep running. E2E `tests/fault/test_fault_injection.py::test_c10_unattributed_position_at_startup_blocks_arming`; control: an own-labelled position arms (`::test_kill_switch_flattens_in_under_2s_and_survives_restart`); `tests/unit/core/test_main_preflight_reconcile.py` | PASS |

## D. Connectivity and execution (BRIEF §3, §6)

| ID | Requirement | Offline evidence | Offline | Demo: closes when |
|---|---|---|---|---|
| D-1 | Heartbeat every 10 s; dead-link detection | `tests/unit/transport/test_client.py::test_heartbeat_sent_when_idle`, `::test_dead_link_detected_by_liveness_probe` | PASS | - |
| D-2 | Client-side rate limits 50/s and 5/s (historical) | `tests/unit/transport/test_ratelimit_backoff.py`, `tests/unit/transport/test_client.py::test_historical_requests_are_rate_limited`; E2E `test_rate_limit_pressure_still_flattens_without_duplicates` | PASS | - |
| D-3 | Reconnect with backoff; reconcile after every reconnect | `tests/unit/transport/test_client.py::test_reconnect_when_server_unreachable_then_back`; E2E disconnect scenarios | PASS | **PENDING**: pull the Ethernet cable / turn Wi-Fi off on demo with a position and a pending order open → reconnects, state matches cTrader (BRIEF §10 Phase 1) |
| D-4 | Token expiry and refresh | `tests/unit/auth/test_session.py::test_expired_token_refreshes_once_then_authorises`, `::test_token_invalidated_event_reconnects_and_refreshes` | PASS | **PENDING**: one real refresh observed in a demo run's log |
| D-5 | Idempotent client id; duplicate and out-of-order events | `tests/unit/orders/test_manager.py::test_duplicate_client_id_and_identical_signal_are_never_resent`, E2E `test_duplicate_and_out_of_order_reports_do_not_double_count` | PASS | - |
| D-6 | Partial fills keep SL/TP on the filled volume; TTL | `tests/unit/orders/test_manager.py::test_limit_partial_fills_then_ttl_backstop`, `::test_unprotected_position_is_repaired_from_intent` | PASS | **PENDING**: a demo partial fill (if one occurs) shows SL/TP on the position in cTrader |
| D-7 | Trades during an outage are accounted for (ADR-017 deal history) | `tests/integration/test_execution_review.py::test_x1_trade_opened_and_closed_during_an_outage_is_not_declared_lost` | PASS | - |
| D-8 | Latency measured and logged (signal→send, send→ack, send→fill; p50/p95/p99 on the dashboard) | `engine/ops/latency.py`; `latency_samples` table; dashboard latency widget | PASS (mechanism) | **PENDING**: demo percentiles reported; RTT re-measured from this Mac (spike: 189/195/198 ms p50/p95/p99 on `ProtoOAVersionReq`, `docs/findings/connectivity.md` §3) |
| D-9 | Kill flat in < 2 s | Fake broker: ~2 ms (RUNBOOK drill), E2E asserts < 2 s | PASS | **PENDING**: see F-2 |

## E. Phase exit criteria (BRIEF §10)

| ID | Phase: done when | Evidence | Status |
|---|---|---|---|
| E-0 | P0: spike prints specs, RTT percentiles and the full order lifecycle | RTT measured on demo (findings §3). Specs, leverage and the order lifecycle are blocked on Open API app activation | **PENDING**: `scripts/spike_openapi.py info` output + one limit order with SL/TP placed and cancelled on demo |
| E-1 | P1: network loss → automatic reconnect, state matches the broker | Offline PASS (D-3) | **PENDING**: demo cable-pull drill (D-3) |
| E-2 | P2: hours of clean recorded ticks; gaps detected and logged | `tests/unit/market_data/test_recorder_backfill.py::test_gap_detected_only_while_market_open` | **PENDING**: ≥ 1 full trading day of Parquet ticks in `data/ticks/XAUUSD/` with the gap log reviewed |
| E-3 | P3: risk unit tests cover the edge cases | Section B, C-1, C-2 | PASS |
| E-4 | P4: 100+ demo orders, no orphaned orders or positions; kill < 2 s measured | Offline PASS (B-13, D-9, fault suite) | **PENDING**: see F-1, F-2 |
| E-5 | P5: walk-forward report incl. costs and risk of ruin | `docs/findings/quant.md` (T2.6 final): **synthetic data only** | PASS (report exists, synthetic) / **PENDING** on recorded ticks (F-6) |
| E-6 | P6: live metrics update in < 1 s; kill button works | `tests/unit/api/test_rest.py::test_kill_requires_exact_confirmation`, `tests/unit/api/test_ws.py`; mock API `/kill` 202/422 (RUNBOOK §3) | **PENDING**: on demo, the dashboard updates within 1 s and the kill button flattens the demo account (F-2) |
| E-7 | P7: ≥ 2-4 weeks demo; live-vs-backtest report; this checklist passes | - | **PENDING** (section F) |

## F. Demo forward-test evidence (all PENDING)

Prerequisites, all human: (1) Spotware activates the Open API app; (2) OAuth consent with the **trading** scope (ADR-009); (3) `.env.demo` has `CTRADER_ENV=demo` and a valid account id.

| ID | Evidence | Closes when | Status |
|---|---|---|---|
| F-1 | Demo run of ≥ 2-4 weeks with 100+ orders, **no orphaned orders or positions** | Run log + SQLite: every `orders` row terminal or matched to a cTrader order or position; a daily reconcile shows 0 `RECONCILE_MISMATCH` CRITICAL; qa-verifier writes the report | PENDING |
| F-2 | **Kill drill on demo**: dashboard button, CLI and flag file, each with ≥ 1 position + 1 pending order | `latency_samples` `kill_to_flat` < 2000 ms for each; cTrader shows flat; restart stays killed; CLI reset works (RUNBOOK §3) | PENDING |
| F-3 | Reconnect drill (cable pull / Wi-Fi off) during an open position and a pending order | Reconnect + reconcile in the log; positions/orders equal cTrader's; no duplicate order (`orders` table) | PENDING |
| F-4 | Rejection, partial-fill and stale-feed behaviour observed on demo where they occur naturally | Log + SQLite rows linked in the weekly report | PENDING |
| F-5 | **R-5: dynamic-leverage aggregation rule** (does crossing a tier re-price existing positions?) | `ProtoOAExpectedMarginReq` with positions on both sides of a tier, recorded in `docs/findings/connectivity.md` §5; risk-engine adjusts if needed (`docs/reviews/risk_review.md` R-5) | PENDING |
| F-6 | **Gate seed and walk-forward on recorded ticks**: no synthetic run qualifies as a seed, so a demo started now trades **nothing** (shadow only, `GATE_NOT_SEEDED`) until (a) ticks are recorded, (b) quant reruns the walk-forward on them, (c) a qualifying after-cost OOS run exists | `research/runs/<id>/meta.json` with `kind: walkforward_oos` on recorded data; startup log `gate momentum_v1 seeded with N backtest trades` | PENDING |
| F-7 | **Live-vs-backtest reports** (weekly): slippage, fill rate, after-cost Sharpe on the same basis (A17) | Dashboard backtest-vs-live comparison + quant's weekly report | PENDING |
| F-8 | Real costs: spread distribution and commission per round trip at 0.01 lot vs the strategy's typical target (BRIEF §13) | Recorded spreads (median, p95) + commission from the symbol and deals | PENDING |
| F-9 | Measured RTT and fill latency from this Mac vs the holding time (BRIEF §13) | Demo latency percentiles (D-8) | PENDING |

## G. Human decisions (CLAUDE.md human gates)

| ID | Decision | Current state / evidence | Status |
|---|---|---|---|
| G-1 | `gate.sharpe_threshold` | Placeholder 1.0 (per-trade, A17). Quant proposes 0.25 (range 0.20-0.30) **from synthetic data** (`docs/findings/quant.md` §2) | PENDING (human) |
| G-2 | `gate.min_trades` | 30 in `risk.yaml`; quant proposes 50 (synthetic) | PENDING (human) |
| G-3 | `filters.max_spread` | Placeholder 0.50 USD; quant's interim proposal is 0.20, the final value from recorded spreads (F-8) | PENDING (human) |
| G-4 | **Sizing at USD 125: risk of ruin** | Synthetic Monte Carlo: **P(kill) = 1.00, median 3-5 trading days**, in every full-margin variant; only fixed_fractional at 1% survived as-live, and it still dies on the no-edge control (`docs/findings/quant.md` §0, §5). At USD 125 the binding parameter is `max_loss_per_trade_pct` (20%) | **FAIL** on current evidence; human decision |
| G-5 | Kill-switch thresholds as configured | The −50% hard-loss kill can never fire before the −40% trailing kill (quant §9, risk findings §3). The human should confirm the effective worst case is −40% from peak | PENDING (human) |
| G-6 | Risk readings A1-A17 and ADR-013 | ADR-013 confirmed A3/A11; A1 (spread counted twice) and A2 (SL inside 70%) shrink size slightly; confirm or change | PENDING (human) |
| G-7 | Weekend/holiday flatten minutes (30) and news calendar upkeep | `config/risk.yaml` `friday_flatten_minutes_before_close: 30`; `config/news_calendar.yaml` maintained by the human | PENDING (human) |
| G-8 | **The switch to live** (`--i-approve-live`, live credentials, USD 125 funding) | Only after A-G are reviewed by the human. Agents never set it | PENDING (human) |

## How to re-run the offline evidence

```sh
make verify                                          # lint, mypy, every offline test, dashboard
uv run pytest tests/property tests/fault tests/replay tests/integration -q   # the QA suites
HYPOTHESIS_EXPLORE=1 uv run pytest tests/property -q # random exploration of the risk invariants
```
