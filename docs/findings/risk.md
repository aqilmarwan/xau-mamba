# Risk engine findings (owner: risk-engine)

Scope: BRIEF §5 as implemented in `engine/risk/` and `engine/gate/` (Wave 1, T1.4-T1.9).
Each ambiguity was resolved with the **more conservative** reading. Nothing was loosened, and `config/risk.yaml` was not touched.
Items marked **[lead]** need a decision or wiring by the lead. Items marked **[human]** affect BRIEF §5 behaviour and belong to the human gate.

## 1. Entry point and wiring

```python
from engine.risk import DefaultRiskEngine, CHECK_NAMES
# DefaultRiskEngine(config, news, spec=None, *, killed=False, kill_reason=None,
#                   recent_closed_trades=())
eng = DefaultRiskEngine(load_risk(), news_calendar, spec, killed=<persistent flag set?>)
events, actions = eng.check_limits(account, closed_trades_today, positions, market, now_ns,
                                   working_orders=orders)        # every update
decision = eng.evaluate(signal, account, positions, spec, market, em_per_min_lot, now_ns,
                        working_orders=orders)                   # per signal
```

- It satisfies `engine.contracts.RiskEngine` (`isinstance` check tested).
- **The order of calls matters [lead].** Call `check_limits` on every account, positions or tick update, and always before `evaluate`. `evaluate` fails closed with the check `limits_fresh` if `check_limits` hasn't run within `filters.stale_after_seconds`. Without this rule, the cooldown, kill latch and day lock could be skipped by a wiring mistake.
- **`check_limits` output semantics:**
  - Events are **edge-triggered**: emitted once per transition into a condition.
  - Actions are **level-triggered**: repeated on every call while the condition holds, so a failed close is retried. Executors must be idempotent (a close already in flight is a no-op).
  - Actions are de-duplicated per call and ordered `KILL, CANCEL_ALL, CLOSE_ALL, CLOSE_POSITION…, BLOCK_ENTRIES`.
  - Once killed, `KILL` is the only action.
- **`working_orders` (accepted as ADR-011):** an optional keyword `working_orders: Sequence[WorkingOrder] = ()` on `evaluate` and `check_limits`.
  - Without it, an unfilled tranche-1 limit order is invisible, so a second signal would size tranche 1 again and could exceed the budget.
  - With it, any working entry order blocks a new entry (`no_working_entry`). An unfilled order isn't "in profit with SL at breakeven", so this is just the add-on rule applied to it.
- **Extra methods (not in the protocol):**
  - `kill(reason)`: dashboard, CLI or flag-file trigger
  - `update_spec(spec)`: call it after the transport re-derives the schedule, e.g. after a DST change. `evaluate` also stores the spec it receives.
  - properties `killed`, `kill_reason`, `day_lock_until_ns`, `cooldown_until_ns`, which persistence and the dashboard can use.
- **`spec` is optional** in the constructor: until one is known (constructor, `update_spec` or the first `evaluate`), `check_limits` treats the schedule as empty, so it blocks entries ("symbol spec not known yet") and the day lock falls back to 00:00 UTC. Live wiring should pass the spec loaded at startup, so the weekend and break flatten work from the first call.
- **Manual reset:** the engine has no reset method. After a human clears the flag, a restart builds a new engine with `killed=False`. Restoring with `killed=True` gives the reason "restored from the persistent kill flag".
- **`MarketState.connected` [lead / broker-connectivity]** must mean "connected **and** reconciliation complete" (BRIEF §5.4: no new orders until reconciliation has completed).
- **Throttle:** every approved decision counts as one new order (it is recorded inside `evaluate`). Counting approvals rather than sends over-counts slightly, which is the safe direction, and it can't be forgotten in wiring.
- `RiskDecision.tranche_index` is **0-based** (0 = first entry). It is `None` in Mode B. The reasons say "tranche 1/3".
- A rejected decision always has `lots = 0`. The would-be size appears only in the reasons.
- `RiskDecision.checks` always holds all 25 keys of `CHECK_NAMES`, in a fixed order. A check that couldn't be evaluated (e.g. sizing after an invalid SL) is recorded as `False` with reason "not evaluated".

## 2. Ambiguities in BRIEF §5 and the readings chosen

| # | Brief text | Reading implemented | Why it is the conservative one |
|---|---|---|---|
| A1 | "loss_at_SL = SL distance × contract size × volume, plus spread, commission and a slippage buffer" | `(abs(entry-SL) + spread + slippage_buffer) × contract_size × lots + 2 × commission_per_side(lots)`, where `commission_per_side(lots) = max(commission_per_lot_side × lots, min_commission_per_side)` (ADR-014; at 0.01 lot the minimum usually dominates). Because this is not linear in lots, every volume search (max loss, stop-out, Mode B risk) evaluates the loss at the candidate volume. Open positions' closing cost uses the same rule. The spread used is the larger of `MarketState.spread` and the last tick's spread. | A fill at the ask already pays the spread, so adding it again double-counts. The brief lists it explicitly, so it stays. The commission is round trip. Negative commission or spread is clamped to 0. |
| A2 | SL "clearly inside the stop-out distance" | Assume the new order fills and price moves to its SL. The margin level, counting the new margin, must then stay **≥ `close_worst_below_pct` (70%)**. Open positions are marked at bid/ask and lose the further move to the new SL, capped at their own SL, plus slippage and closing commission. Their gains are ignored. If the check fails, size is reduced; if even the min lot fails, the trade is skipped. | "Clearly inside" is given a number: our own close threshold, not the broker's 50%. Requiring ≥ 100% instead would make `tranches: [1.0]` (90% margin) unusable for any SL loss above ~10%, which contradicts the human's chosen mode. Margin re-pricing at the SL price is ignored (it is small). |
| A3 | Kill switch "Triggers: any rule above" | Only the rules whose action is "Kill switch" trigger it (trailing DD 40%, hard loss 50%), plus the manual triggers. Daily loss → close all and lock for the day. Consecutive losses → cooldown. **DECIDED: confirmed by the human (ADR-013).** | Read literally, "any rule above" would make the cooldown and daily-lock rules meaningless. Their own explicit actions win. |
| A4 | Daily loss "no new entries until the next trading day" | The lock ends at the next market reopen after a closed period of ≥ 15 min (`MIN_DAY_BREAK_S`) in the symbol schedule, i.e. the end of the daily break. With no such gap (24/7), it ends at 00:00 UTC. The lock persists even if equity recovers. | It ties "trading day" to the broker's rollover. Short technical gaps don't release the lock. **[lead / broker-connectivity]:** `AccountState.day_start_equity` must reset on the **same** boundary. Exported for the portfolio and the backtester: `filters.trading_day_start_ns(schedule, t)` (start of the current trading day, for `day_start_equity` and `closed_trades_today`) and `filters.next_trading_day_start_ns(schedule, t)` (when the lock releases). |
| A5 | Daily, trailing and hard loss thresholds | Measured on **equity** (so they fire mid-trade) and **inclusive** (exactly 25%, 40% or 50% triggers). A reference ≤ 0 (day start, peak, start capital) counts as breached. A peak below equity is replaced by equity. | Fails closed. |
| A6 | "Consecutive losses: 3" | A trade with `pnl_net ≤ 0` counts as a loss (a scratch trade isn't a win). The streak is counted in close order and **carries over the trading-day boundary**: the engine remembers the trades since the latest win across `check_limits` calls (`limits.merge_streak_history`, bounded, de-duplicated by `(position_id, closed_ts_ns)`), even though the protocol passes only `closed_trades_today`. The cooldown runs from the close of the trade that completes the streak, and **every further loss while the streak is ≥ 3 restarts it.** | BRIEF §5.2 has no daily reset (qa-verifier T1.19 note), and restarting on every further loss is the stricter choice. Limit: the memory lives in the engine object, so a process restart forgets a streak from before the current day. **[lead]:** to survive restarts, load the closed trades since the latest win from storage (the `closed_trades` table) and pass them as `DefaultRiskEngine(..., recent_closed_trades=...)`. |
| A7 | Add-on rule "every open position is in profit" | `unrealized_pnl > 0` strictly. SL at breakeven means `sl ≥ entry` (BUY) or `sl ≤ entry` (SELL). A missing SL fails. | Strict. |
| A8 | Mode B (fixed fractional) | Besides risk % and the max effective leverage, Mode B also applies the **margin budget** cap, the add-on rule, max positions and same direction. `tranche_index = None`. If even the min lot exceeds the risk %, the trade is skipped. | The brief lists the cap under Mode A only. Applying it to both modes is stricter. |
| A9 | `volume = floor_to_step(tranche_margin / expected_margin_per_min_lot) × min_lot` | Implemented as the largest multiple of `step_lots` whose **estimated** margin is ≤ the allocation (allocation = `min(tranche margin, budget − margin_used)`). The estimate is the max of the linear broker formula and a dynamic-leverage estimate from `spec.leverage_tiers`. That tier estimate applies the lowest leverage of every tier up to the total symbol notional to the whole notional, and is scaled up to match the broker's figure at the min lot. | The linear formula under-estimates margin once a bigger notional crosses into a lower-leverage tier, which would break "total margin never exceeds the budget". **[lead]:** for exactness, the caller may also re-check `ProtoOAExpectedMarginReq` for the final `lots` before sending (BRIEF §3). |
| A10 | Daily-break buffer | Entries are blocked from N min before **every** closed period (the weekend included) until N min after it, and whenever the market is closed. An empty schedule means "never open": always blocked. | Fails closed. |
| A11 | "Weekend: close all positions before the Friday close" | The weekend is the **longest** closed period of the weekly schedule. From `friday_flatten_minutes_before_close` before it, positions are closed (CLOSE_ALL, CANCEL_ALL) and entries are blocked. `0` disables the flatten. **DECIDED: 0 = off, confirmed by the human (ADR-013).** | The rule follows the schedule, so it's DST-safe and needs no hard-coded weekday or time. |
| A12 | "Option to close positions first" (break, news) | Break: CLOSE_ALL from N min before the break starts. News: CLOSE_ALL for the whole ±N window. Both are off by default (`flatten_before_*: false`), as in risk.yaml. | Being flat for the whole news window is stricter than "just before the event". |
| A13 | News `impact` | Events of **every** impact (high and medium) cause a blackout. Windows are inclusive `[t−N, t+N]`. Overlapping windows merge naturally. | Stricter. |
| A14 | Stale data | Blocked if `market.stale`, if there's no tick yet, or if the last tick's `recv_ts_ns` is older than `stale_after_seconds`. **Added:** the account state must also be no older than `stale_after_seconds` (check `account_fresh`). | Sizing from an old equity figure could oversize right after a loss. **[lead]:** the portfolio must refresh `AccountState.ts_ns` at least this often while the engine is running. |
| A15 | Unprotected positions (`Position.sl` or `tp` is None) | Treated as critical. An `UNPROTECTED_POSITION` event, a `CLOSE_POSITION` action for that position (repeated until it is gone) and a block on all entries. | As directed by the lead (ADR-009 context). |
| A16 | Margin guard | `< 100%` (strict): block and `MARGIN_WARN`. `< 70%` (strict): `MARGIN_CLOSE` plus `CLOSE_POSITION` for the worst position (lowest unrealised P&L; ties go to the larger volume, then the lower id). One position per evaluation, and the next worst follows on the next call if the level is still low. If the level is < 70% but no positions are reported, CLOSE_ALL. `margin_level_pct = None` means no margin in use, so the guard is OK. | As specified, plus a safe fallback. |
| A17 | Sharpe statistic (§5.5) | Per trade and **non-annualised**: `mean(r)/stdev(r)` (sample sd) over the last `window_trades` trades, with `r = pnl_net / (lots × entry)` (net P&L per notional; the contract size cancels out). Undefined Sharpe (n < 2 or zero dispersion) means disabled. Trades with no `strategy_id` are ignored. Only the top-ranked enabled strategy may execute (`may_execute`, `route`). | **[lead / quant-research]:** `sharpe_threshold: 1.0` is a placeholder. On a per-trade basis 1.0 is extremely strict (mean = sd), so it effectively keeps everything in shadow mode, which is fail-closed. Quant must report Sharpe on the **same** basis (T1.13), or we agree on an annualisation, before the human sets the threshold. Sent to quant-research on 2026-12-07: import `per_trade_return` and `rolling_sharpe` so the numbers are identical. Per-notional (not per-equity) was chosen because `ClosedTrade` has no equity-before field, and because when the 20% max-loss rule binds, size scales with equity divided by SL distance, so pnl/equity would partly measure the SL choice rather than the strategy. |

## 3. Observations for the lead / human (no action taken)

1. **At USD 125, the per-trade max loss caps size, not the margin budget.**
   - Assume 1:500, which gives 0.01 lot at 2650 = 5.30 margin (to be confirmed by the T0 `info` spike).
   - Tranche 1 then sizes 67.50 / 5.30 → 0.12 lots.
   - With a $2 SL (plus 0.20 spread, 0.20 slippage and $7/lot round-trip commission), the 20% max loss allows only 0.10 lots.
   - Full-margin sizing is the binding limit only for SLs under about $1.60.
   - Equity below about 9.82 can't fund even the min lot from tranche 1 (margin 0.54 × equity < 5.30).
2. A min-lot trade with a $40 SL loses 32.4% of 125, so it is skipped: `"skip: min lot loss 32.4% > max 20%"`.
3. **`max_spread: 0.50`** and **`sharpe_threshold: 1.0`** are still placeholders in risk.yaml (human-owned). quant-research's evidence (findings/quant.md §2): the zero-edge null p95 of the per-trade Sharpe is 0.31 at n=30 and 0.17 at n=100, and their preliminary range is 0.20-0.30, pending walk-forward on real ticks.
4. **With the locked defaults, the hard-loss kill is a backstop that never fires first** (observed by quant-research, confirmed here).
   - The trailing kill fires at equity ≤ 0.6 × peak.
   - The peak is at least the start capital, so that is ≥ 0.6 × start, which comes before the hard-loss level of 0.5 × start.
   - Hard loss can trigger first only if `peak_equity` < `start_capital` (withdrawals, or a peak reset by the portfolio).
   - Both stay implemented; nothing is changed. **[human]:** be aware that the effective worst case is −40% from the peak, which is also −40% from start while the account has never been above its starting capital.

## 4. Test map

Every BRIEF §5 rule is mapped to named tests in `tests/unit/risk/test_brief_coverage.py`. The test fails if a referenced test disappears.

- Edge cases required by the task:
  - equity below the min-lot margin: `test_equity_below_min_lot_margin_skips`
  - min lot breaching max loss: `test_min_lot_breaching_max_loss_skips_with_reason`
  - expected margin above the budget: `test_expected_margin_above_budget_skips`
  - tranche 3 when positions 1-2 are not at breakeven: `test_tranche_3_blocked_when_positions_1_and_2_not_at_breakeven`
  - daily limit crossed mid-trade: `test_daily_limit_crossing_mid_trade_closes_everything_and_locks`
  - DST: `test_daily_break_follows_dst_shifted_schedule`, `test_weekend_flatten_follows_dst_schedule`, `test_weekend_flatten_uses_spec_updated_after_dst_change`
  - sessions crossing midnight and the week boundary: `test_session_crossing_midnight_utc_is_open_across_midnight`, `test_session_crossing_the_week_boundary`
  - empty and overlapping news windows: `test_empty_news_calendar_never_blocks`, `test_overlapping_news_windows_merge`
- Hypothesis properties (`tests/unit/risk/test_properties.py`, `tests/unit/gate/test_sharpe_gate.py`):
  - sizing never exceeds the margin budget
  - volume is always a multiple of the step and ≥ the minimum, or the trade is skipped with lots = 0
  - no decision approves without a valid SL and TP
  - an approved loss at SL is ≤ max loss
  - an enabled gate implies ≥ min_trades and Sharpe ≥ threshold
  - The realistic generator gets ~40% approvals, so the invariants are exercised and not vacuous.
- Purity: `test_no_clock_reads_and_no_io` replaces `time.*` and `open` with functions that raise. `test_same_inputs_same_decisions` replays a 30-step script on two engines and gets identical output.
