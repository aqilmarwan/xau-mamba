# Risk review: `engine/risk/` and `engine/gate/` against BRIEF §5 (T2.10)

- **Reviewer:** qa-verifier (independent; tests were written from BRIEF §5 before reading the code).
- **Code reviewed:** commit `79d903e`, with no local changes in `engine/risk/` or `engine/gate/`:
  - `_common.py`, `sizing.py`, `checks.py`, `plan.py`, `limits.py`, `margin_guard.py`, `filters.py`, `engine.py`
  - `gate/sharpe_gate.py`
- **Measured against:**
  - BRIEF §5 (and §12)
  - ADR-011 (wiring), ADR-012 (`trade.closed`), ADR-013 (A3/A11 human rulings), ADR-014 (label, min commission)
  - the readings A1-A17 in `docs/findings/risk.md`
- **Owner of every fix:** risk-engine unless stated otherwise. Answer each finding in the **Response** column (fixed + test name, or disputed + reason).

## Verdict

The engine implements every BRIEF §5 rule. Where the BRIEF is ambiguous, the readings are conservative (A1-A17), and I agree with them.

- **Property suite:** the independent suite passes against it: 46 tests in `tests/property/`, covering every §5.1-§5.5 rule, with differential baselines.
- **Mutation check:** the suite caught 14 of 14 risk mutants and 3 of 3 gate mutants.
- **No CRITICAL finding.** No path was found that approves an entry without SL+TP, above the budget, above the per-trade loss limit, against the direction, during a kill/lock/cooldown, or that skips the margin guard.

Findings: 0 critical, 1 high, 3 medium, 2 low.

**Status after the responses (qa-verifier re-check):**
- **Fixed and verified:** R-1, R-2 and R-6. My failing tests now pass, so their xfail markers are removed and they guard against regressions.
- **Accepted and open, blocked:** R-3 (needs a contract field from the lead) and R-5 (needs demo evidence).
- **Open:** R-4, the lead's main.py wiring, which T2.9 covers end to end.
- **Property suite:** the full suite still passes against the fixed engine.
 R-1 and R-2 have failing tests: three in total, each `xfail(strict=True)`, in `tests/integration/test_risk_review.py`.

| ID | Sev | Finding | Where | BRIEF | Owner | Test | Response |
|---|---|---|---|---|---|---|---|
| R-1 | MEDIUM | A partially filled entry order is not treated as a working entry: adds are not blocked, and the margin of its unfilled remainder is not counted | `checks.py:260-266` (`working_entry_orders`) | §5.1 (total margin ≤ budget; add-on rule), ADR-011 | risk-engine | `test_r1_partially_filled_entry_order_blocks_adds`, `test_r1_daily_lock_cancels_a_partially_filled_entry` | **FIXED** (risk-engine). `working_entry_orders(orders, positions)` is now side-aware: an order linked to a same-side position (the partial-fill remainder) or to an unknown position is an entry; an **opposite-side** linked order is a close in flight and is excluded, so `CANCEL_ALL` never cancels a requested close (that's why the filter wasn't simply dropped). Used by `no_working_entry`, `same_direction` and `_flatten`. Tests: `test_position_linked_order_is_an_entry_unless_it_reduces_exposure`, `test_partially_filled_entry_blocks_add_in_engine`, `test_daily_lock_cancels_partially_filled_entry_but_not_a_close_in_flight`; your two R-1 tests pass. Remainder margin: adds are blocked while it works, so it can't push total margin over the budget. |
| R-2 | MEDIUM | A pre-boundary AccountState at the reopen re-latches the daily lock for the whole next trading day | `engine.py:307-317` | §5.2 daily limit "until the next trading day" | risk-engine | `test_r2_daily_lock_is_not_relatched_by_a_pre_boundary_account` | **FIXED** (risk-engine). `check_limits` doesn't latch a new lock from a snapshot with `account.ts_ns < trading_day_start_ns(now)`; it blocks entries instead (reason in BLOCK_ENTRIES). `evaluate`'s `account_fresh` also fails closed on such a snapshot ("account state predates the trading day that started …"). A real breach on day D+1 still locks. Tests: `test_pre_boundary_account_does_not_relatch_the_daily_lock`, `test_real_breach_on_the_new_trading_day_still_locks`; your R-2 test passes. |
| R-3 | MEDIUM | Holidays and early closes are not modelled, so no pre-close flatten or entry block happens on irregular closes (Christmas and New Year fall inside the demo) | `filters.py` (schedule model); `SymbolSpec` has no holidays | §5.4 rollover / weekend | lead (contract), broker-connectivity (spec), risk-engine (filters) | none (needs a contract field) | **ACCEPTED, blocked on a contract field** (lead). Once `SymbolSpec` carries absolute UTC closed periods, risk-engine will merge them with the weekly gaps in `closed_gaps`/`check_daily_break` (block entries ± buffer, optional flatten). A holiday closure longer than the longest daily break will be treated as a weekend for the pre-close flatten. Until then the risk engine can't see irregular closes. |
| R-4 | HIGH | Sharpe gate bootstrap: a fresh gate has 0 trades, so every signal is shadow-only forever unless the gate is seeded. Nothing seeds it, and shadow signals never become trades | `sharpe_gate.py:94-99`; no seeding in the wiring | §5.5, §10 Phase 7 | lead (main.py), quant-research (seed source) | to be E2E in T2.9 | Not risk-engine (lead and quant-research). Nothing to change in `SharpeGateImpl`: `seed()` already exists for the BRIEF's "recent backtest" option. |
| R-5 | LOW | The dynamic-leverage aggregation rule is unverified. If the broker re-prices *existing* positions at a lower tier, the margin estimate under-counts | `sizing.py:142-162` | §5.1 total margin ≤ budget, §3 ExpectedMargin | broker-connectivity (verify on demo), risk-engine | none (needs demo evidence) | **ACCEPTED, waiting on demo evidence** (broker-connectivity). If the broker re-prices existing positions when a tier is crossed, `estimate_margin` will charge the whole symbol notional at the new tier minus the margin already used, and a test will be added then. At USD 125 the exposure is far below any tier break. |
| R-6 | LOW | `merge_streak_history` is unbounded when there is no win. The docstring says "bounded" | `limits.py:95-111` | §5.2 (robustness) | risk-engine | none | **FIXED** (risk-engine). `merge_streak_history(..., max_len)` keeps the newest `max_len` trades; the engine passes `max(consecutive_losses, 100)`, so a capped run of losses still reaches the limit. Docstring corrected. Test: `test_streak_history_is_capped_when_there_is_no_win`. |

A QA-side issue was found and fixed during this review (not a risk-engine finding):
- **Q-1:** the fake broker recorded one `ClosedTrade` per closing deal. ADR-012 publishes one per fully closed position, so a partial close plus a full close counted as two trades, inflating loss streaks in replays.
- **Fixed in:** `tests/fakes/fake_broker.py`.
- **Test:** `tests/fakes/test_fake_broker.py::test_one_closed_trade_per_fully_closed_position`.

---

## Findings

### R-1 MEDIUM: a partially filled entry order does not block adds

**What.** `checks.working_entry_orders` keeps only orders with `position_id is None`. Under the Open API, a partially filled entry order is linked to the position it opened (`ProtoOAOrder.positionId`). Both the fake and the real gateway report it as `WorkingOrder(state=PARTIALLY_FILLED, position_id=<pid>)`, so it is filtered out. The `position_id is None` filter was written for FIX-era protective orders. ADR-009 removed those: SL/TP live on the position.

**Consequences.**
- `no_working_entry` passes, so an add can be approved while the first entry is still filling (ADR-011: "a working entry order blocks adds").
- The unfilled remainder's margin is not in `AccountState.margin_used`, and nothing else counts it. If the remainder fills after the add, total margin can exceed `margin_budget`, especially after equity has dropped since the first entry was sized (BRIEF §5.1: "Total margin used never exceeds margin_budget").
- `_flatten` (daily lock, weekend, news) emits `CANCEL_ALL` only if `working_entry_orders` is non-empty. So during a daily lock, the remainder of a partially filled entry is **not cancelled** and can still fill. That opens new exposure while BRIEF §5.2 requires "close everything". This is the most serious consequence.

**Where.** `engine/risk/checks.py:260-266`. It is used by `check_no_working_entries`, `check_same_direction` and `DefaultRiskEngine._flatten` (`engine.py:444`).

**Reproduce.** `tests/integration/test_risk_review.py::test_r1_partially_filled_entry_order_blocks_adds`.
- **Setup:** one BUY 0.02 position in profit with SL at breakeven, plus a `PARTIALLY_FILLED` BUY LIMIT with `position_id` set and 0.03 lots remaining.
- **Without the working order:** the add is approved (the baseline).
- **With it:** the add is still approved (actual result: `approved, tranche 2/3 -> 0.01 lots`). Expected: not approved.

`tests/integration/test_risk_review.py::test_r1_daily_lock_cancels_a_partially_filled_entry`:
- **Setup:** the same position and partial order, with the daily limit breached.
- **Actual actions:** `{CLOSE_ALL, BLOCK_ENTRIES}`, with no `CANCEL_ALL`, so the remainder stays live.
- **Why MEDIUM and not HIGH:** the remainder carries SL/TP, and if it fills, the next `check_limits` (level-triggered CLOSE_ALL while locked) closes it at market. The cost is one round trip of spread and commission per fill.

**Suggested fix.** Under ADR-009 every non-terminal working order is an entry order. Drop the `position_id is None` filter, or keep it only for orders that are explicitly protective (none exist under the Open API). Add a test that the daily lock emits `CANCEL_ALL` for a partially filled entry.

### R-2 MEDIUM: the daily lock can re-latch for a whole extra trading day

**What.** At the first `check_limits` call at or after `_day_lock_until_ns`, the lock is released and `daily_loss(account)` is re-evaluated at once. If that call still receives an `AccountState` from before the trading-day boundary, the engine sets a new lock until the trading day after next. The stale snapshot still carries the old `day_start_equity`.

**When it happens.**
- The market is closed 22:00-23:00, so the first tick at 23:00 can arrive with a snapshot taken at 22:59:58.
- That snapshot passes the engine's own 5 s freshness rule.
- `check_limits` doesn't check account freshness at all.
- `EquityBaseline` rolls `day_start_equity` only on the first observation inside the new trading day.

**Consequence.** BRIEF §5.2 says "no new entries until the next trading day". Instead, the system stays locked through the next trading day as well, and silently: no new `DAILY_LIMIT` event is emitted, because the lock key is unchanged. This loses availability, not capital, so the severity is MEDIUM.

**Where.** `engine/risk/engine.py:307-317`.

**Reproduce.** `tests/integration/test_risk_review.py::test_r2_daily_lock_is_not_relatched_by_a_pre_boundary_account`. The test spec has a 22:00-23:00 UTC break.

| Step | Time | Lock until |
|---|---|---|
| Breach (equity 90 vs day start 125) | Wed 14:00 | Wed 23:00 ✓ |
| `check_limits` with a 22:59:58 snapshot | Wed 23:00:01 | **Thu 23:00** ✗ |
| Fresh day-D+1 account, after the 10-minute buffer; `evaluate` | Wed 23:15 | still blocked: `"no entries until Thu 2026-12-10 23:00 UTC"` |

A fresh engine approves the same state at Wed 23:15.

**Suggested fix.** Do not latch a *new* lock from an account snapshot that predates the start of the current trading day: `account.ts_ns < filters.trading_day_start_ns(schedule, now_ns)`. Block entries until a fresh snapshot arrives; `account_fresh` already fails closed in `evaluate`. A test for the case where equity really breaches again on day D+1 should stay as it is.

### R-3 MEDIUM: holidays and early closes are not modelled

**What.** The filters derive breaks and the weekend only from the weekly `SymbolSpec.schedule`, so irregular closures are invisible:
- an early close on 24/31 Dec
- a full-day holiday (25 Dec, 1 Jan, Good Friday)

`engine/market_data/schedule.py` states this, and `SymbolSpec` has no holiday field. The Open API exposes them: `ProtoOASymbol.holiday` → `ProtoOAHoliday{holidayDate, isRecurring, startSecond, endSecond, scheduleTimeZone}` in the vendored protos (verify the semantics on demo).

**Consequence.** Before an irregular close:
- there is no pre-close entry block (`daily_break`), and `flatten_before_daily_break` doesn't fire
- the weekend-style flatten (BRIEF §5.4 "close all positions before the Friday close") doesn't fire either

Positions can be held through a multi-day holiday closure with gap risk. Entries can also be sent into a closed market; the broker rejects them, so that part is harmless. The demo forward test (Phase 7, starting now) spans Christmas and New Year.

**Owners.**
- lead: an additive contract field, e.g. `SymbolSpec.holidays: list[ClosedPeriod]` in absolute UTC
- broker-connectivity: map `ProtoOAHoliday` into it
- risk-engine: treat holidays as closed gaps in `closed_gaps`, and treat a holiday that closes the market for longer than a daily break as a "weekend"

There is no test until the field exists. T2.9 will add a fault case.

### R-4 HIGH: the Sharpe gate never opens without a seed

**What.** `is_enabled` requires `min_trades` (30) trades in the window. A disabled strategy's signals are shadow signals and are not executed (BRIEF §5.5). Nothing turns shadow signals into `ClosedTrade`s, and nothing calls `SharpeGateImpl.seed(...)`. So on a fresh demo account, no strategy can ever reach 30 trades: **the demo forward test (BRIEF §10 Phase 7) would place zero orders.** The gate itself does what it says. The gap is in how it is fed.

The BRIEF allows the fix: "from its live and demo trades **and optionally from its recent backtest**". Two ways:
1. Seed the gate at startup from quant-research's latest walk-forward trades for that strategy (`research/runs/<id>/trades.parquet`). The run must be after costs and on the same per-trade basis as A17.
2. Score shadow signals with a shadow-fill model and feed the results as separate shadow trades.

Option 1 is simpler and is the BRIEF's own suggestion. Either way, the human should know that the demo starts gated on a backtest.

**Severity.** HIGH: it blocks the go-live path, though it is not a capital risk.

**Owners.** lead (main.py wiring) and quant-research (seed source and format). risk-engine: nothing to change.

**Test.** A T2.9 end-to-end case: on a fresh start, the strategy executes only when a seed exists; without one, every signal is shadow and an alert says why. The related placeholder `sharpe_threshold: 1.0` (A17) is already with the human.

### R-5 LOW: dynamic-leverage aggregation is unverified

`estimate_margin` charges only the **new** order's notional at the lowest leverage among the tiers up to the total notional. That is conservative if the broker's tiers are progressive (marginal). It under-counts if crossing a tier re-prices the margin of the **existing** positions too. The findings (connectivity §4) define the tiers but not the aggregation rule.

At USD 125 the notional (~USD 5-25k) is far below any gold tier break seen so far, so the risk is small today. It grows with compounding.

**Action.** On demo, broker-connectivity should compare `ProtoOAExpectedMarginReq` with open positions on both sides of a tier and record the rule in findings §5. If the rule is re-pricing, risk-engine adds the existing positions' increase to the estimate. There is no test until the rule is known.

### R-6 LOW: the streak history is unbounded while there is no win

`merge_streak_history` keeps the latest win and everything after it. With no win, it keeps every trade forever. In practice the cooldown and kill rules bound the number of consecutive losses, but the docstring ("bounded history") overstates this. Suggestion: cap the history at `max(consecutive_losses, …)` trades. Only the trailing streak length and the latest loss time matter.

---

## BRIEF §5 conformance, line by line

Evidence names are tests in `tests/property/test_risk_invariants.py` (P), `tests/property/test_sharpe_gate_invariants.py` (G) or `tests/integration/test_risk_review.py` (R).

| BRIEF | Requirement | Implementation | Verdict | Evidence |
|---|---|---|---|---|
| §5.1 A | Budget from current equity × 0.90, before every entry | `sizing.margin_budget`, `size_full_margin` | OK | P `test_total_margin_never_exceeds_the_budget`, `test_brief_sizing_formula_at_125_usd` |
| §5.1 A | Tranches 0.6 / 0.25 / 0.15; first entry uses tranche 1 | `size_full_margin` (index = open positions) | OK | P `test_entry_k_uses_at_most_tranche_k` |
| §5.1 A | Add only if every position is in profit with SL ≥ BE | `add_on_allowed` (strict > 0, SL ≥ entry) | OK | P `test_add_requires_all_in_profit_with_sl_at_breakeven` |
| §5.1 A | Total margin ≤ budget | `cap = min(tranche, budget − used)`; conservative estimate | OK, except for R-1 (partial-fill remainder) and R-5 | P budget test; R-1 |
| §5.1 A | `volume = floor_to_step(…)` | Largest multiple of step with estimated margin ≤ cap | OK (finer than the literal formula when min ≠ step; never larger) | P worked example (0.03) |
| §5.1 B | Fixed fractional, capped by effective leverage | `size_fixed_fractional` (+ budget cap, A8) | OK, stricter | (off by default; unit tests by risk-engine) |
| §5.1 | SL and TP on every entry | `check_sl_tp` (strict sides, positive) | OK | P `test_sl_or_tp_on_the_wrong_side_is_never_approved`, `test_approved_decisions_carry_the_signal_sl_and_tp` |
| §5.1 | Loss at SL incl. spread, commission, slippage ≤ 20% equity | `checks.loss_at_sl` (A1: spread double-counted, round-trip commission, ADR-014 minimum) | OK, stricter | P `test_loss_at_sl_is_within_the_per_trade_limit`, worked examples incl. minimum commission |
| §5.1 | SL clearly inside the stop-out distance | `max_steps_for_stop_out`: margin level at SL ≥ 70% (A2) | OK, stricter than 50% | P `test_sl_is_hit_before_the_broker_stop_out` |
| §5.1 | Resize, then skip and log why | `plan_entry` (min of stages; `skip:` reasons) | OK | P worked examples (resize to 0.02), `test_trade_is_skipped_when_even_the_minimum_lot_is_too_risky` |
| §5.1 | Round down to step; min/max | `steps_floor`, `check_volume` | OK | P `test_volume_is_a_valid_step_multiple_or_the_trade_is_skipped` |
| §5.2 | Daily −25% → close all, no entries until next trading day | Day lock + `_flatten` + `check_daily_loss` | OK, except R-1 (remainder not cancelled) and R-2 | P `test_daily_limit_flattens_and_blocks`, `test_daily_lock_persists_after_equity_recovers`; R-2 |
| §5.2 | 3 consecutive losses → 30-minute cooldown | `cooldown_until_ns`, streak carried across days | OK | P `test_consecutive_losses_start_a_cooldown`, `test_cooldown_ends_after_its_duration`, `test_loss_streak_spans_the_daily_break` |
| §5.2 | Trailing −40% → kill; hard −50% → kill (inclusive) | `limits.trailing_drawdown`/`hard_loss`; latch | OK | P kill tests incl. `test_kill_thresholds_are_inclusive` |
| §5.2 | Max 3 positions, same direction | `check_max_positions`, `check_same_direction` | OK | P `test_max_open_positions_blocks_new_entries`, `test_never_opposite_direction` |
| §5.2 | Max 10 new orders per minute | `check_throttle` (approvals counted) | OK | unit tests by risk-engine |
| §5.2 | Kill switch: cancel, close, stop, persistent flag, manual reset | KILL action (level-triggered); latch; `killed=` at construction | OK for risk's part. The flag file and the executor are ops/orders (T2.3), reviewed in T2.11 | T2.9 fault case (flat < 2 s, flag survives restart) |
| §5.3 | < 100% → no entries + alert | `check_margin_level`, `MARGIN_WARN` | OK | P `test_margin_level_below_100_blocks_and_warns` |
| §5.3 | < 70% → close the worst position | `margin_guard` (one per call, level-triggered) | OK | P `test_margin_level_below_70_closes_the_worst_position`, `test_margin_guard_acts_before_the_broker_stop_out` (fake broker: no stop-out) |
| §5.4 | Spread guard | `check_spread` (max of reported and tick spread) | OK | P `test_spread_above_max_blocks_entry` |
| §5.4 | Daily break ± N min from the schedule; optional flatten | `check_daily_break`, `in_break_flatten_window` | OK, except R-3 (holidays) | unit tests by risk-engine |
| §5.4 | News blackout ± N min; optional flatten | `check_news`, `in_news_window` (inclusive, all impacts) | OK | unit tests by risk-engine |
| §5.4 | Weekend flatten before the Friday close | `in_weekend_flatten_window` (longest gap; ADR-013) | OK, except R-3 | unit tests by risk-engine |
| §5.4 | Stale data → no orders + alert | `check_stale` (+ `STALE_DATA` event) | OK | P `test_stale_or_disconnected_blocks_entry` |
| §5.4 | Disconnected → no orders until reconciled | `check_connected` (connected = connected AND reconciled, ADR-011) | OK | P same test |
| §5.5 | Rolling Sharpe after costs; gate on threshold and min trades | `SharpeGateImpl` (per-trade, net; A17) | OK; R-4 (bootstrap) | G all 7 |
| §5.5 | Rank by gated Sharpe; top owns the budget | `ranking`, `may_execute` | OK | G `test_ranking_orders_by_sharpe` |
| §12 | Broker's 50% stop-out never the relied-on control | 70% guard + SL-inside-70% sizing | OK | P stop-out walk (0 stop-outs on falling paths) |
| ADR-014 | Minimum commission per side | `commission_per_side` | OK | P worked example (min 0.30 → 0.02) |

### Readings A1-A17 (docs/findings/risk.md §2)

I agree with all of them as conservative readings. Two notes:
- **A1:** the spread is counted on top of an ask-based distance. This double-counts and shrinks size slightly at USD 125. It is the literal BRIEF; keep it unless the human says otherwise.
- **A17:** the per-trade threshold of 1.0 keeps strategies in shadow mode (already with the human). Together with R-4, the demo cannot trade until both the seed and the threshold are settled.

## Method

1. Wrote 46 property tests from BRIEF §5 before reading the code. Negative tests are differential: the same case without the fault must be approved, so a fail-closed engine cannot pass them vacuously.
2. Validated the tests against a scratch reference implementation and 17 mutants (all caught).
3. Read every line of the files listed at the top. For each, I checked the BRIEF rule, the ADR-011 wiring (freshness, edge/level semantics) and the Open API facts in `docs/findings/connectivity.md`.
4. Reproduced each finding with a failing test where the contract allows one.
