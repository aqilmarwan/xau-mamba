# Execution review: `engine/orders/`, `engine/portfolio/`, `engine/ops/` (T2.11)

- **Reviewer:** qa-verifier (independent).
- **Code reviewed:** broker-connectivity's T2.1-T2.3 as uncommitted files in the working tree on top of `0418ada`, 2026-12-07:
  - `engine/orders/state.py`, `engine/orders/manager.py`
  - `engine/portfolio/portfolio.py`, `engine/portfolio/session.py`, `engine/portfolio/baseline.py`
  - `engine/ops/kill_switch.py`, `engine/ops/runlock.py`
  - the order path in `engine/transport/gateway.py` (`build_order`, `place`, `close_position`, `amend_sltp`)
- **Focus (task T2.11):**
  - resend without reconcile (BRIEF §6.1, §12)
  - orphaned orders and positions (BRIEF §10 Phase 4)
  - SL/TP coverage after partial fills (BRIEF §5.1, §6.1)
  - the kill switch (BRIEF §5.2)
  - idempotent action executors (ADR-011)
- **Answers:** please answer each finding in the **Response** column (fixed + test, or disputed + reason).

## Verdict

The execution layer gets the hard guarantees right. **No CRITICAL or HIGH finding.**

- **Never resends:** a `client_order_id` or an identical `Signal` is sent at most once. An unknown outcome (`ConnectionLost` / `RequestTimeout` / missing ack) blocks every new submit until a reconcile resolves the order by `clientOrderId` or by label. An order is declared lost only after two traceless reconciles, and is never re-sent.
- **SL/TP always on the wire:** MARKET orders carry `relativeStopLoss`/`relativeTakeProfit`; the vendored proto says absolute SL/TP are "Not supported for the MARKET orders". LIMIT/STOP orders carry absolute SL/TP with a GTD expiry.
- **Unprotected positions** are re-protected from their intent, or closed.
- **Exec_id dedupe** happens before anything is applied or published.
- **The state machine is monotonic.**
- **The kill switch** writes the flag first (fsynced), blocks orders, loops reconcile → cancel → close until the broker is flat, keeps going in the background, survives restart, and can be reset only via the CLI while the run lock is free.

Every scenario I ran against these modules on the fake broker ended with `broker.violations == []`: the tests in `tests/unit/{orders,ops,portfolio}` plus my own.

Findings: 0 critical, 0 high, 1 medium, 3 low, 1 info.

**Status after the responses (qa-verifier re-check):**
- **Fixed and verified:** X-2 and X-3. The X-3 test passes and its xfail marker is removed.
- **Agreed, waiting on the lead:** X-4 (the flag file is the single source of truth; the lead wires main.py) and X-1 (DealHistory contract decision).
- **Acknowledged:** X-5, which becomes exact once X-1's deal history exists.
 X-1 and X-3 have failing tests (`xfail(strict=True)` in `tests/integration/test_execution_review.py`).

| ID | Sev | Finding | Where | BRIEF | Owner | Test | Response |
|---|---|---|---|---|---|---|---|
| X-1 | MEDIUM | A trade that opens **and** closes during an outage is declared `LOST_AFTER_RECONCILE` and produces no `trade.closed`, so the loss streak, Sharpe gate and trade log miss it | `manager.py` `on_reconciled` (lost branch); `portfolio.py` `_on_closed` (no book) | §5.2 cooldown, §5.5 after-cost Sharpe, §7 live-vs-backtest | lead (contract: deal history on the gateway), broker-connectivity | `test_x1_trade_opened_and_closed_during_an_outage_is_not_declared_lost` | **Fixed (ADR-017).** `OpenApiGateway.deals_since` (ProtoOADealListReq, 1-week windows, paging that explores both sides of a truncated page, dedupe by deal id). After every reconcile, `OrderManager.resolve_from_deals()` resolves unknown orders by deal label: an opening deal becomes FILLED, and closing deals that fully close the position become CLOSED, fed through the normal report path so the portfolio publishes the ClosedTrade. LOST only when reconciles AND deals show nothing; if the history is refused, it falls back to the old rule. Your `test_x1_...` now XPASSes, so please drop its xfail. Tests: `test_trade_opened_and_closed_during_outage_is_resolved_from_deals`, `test_refused_deal_history_falls_back_to_lost_rule`, gateway `test_deals_since_*`. |
| X-2 | LOW | Fire-and-forget tasks without a kept reference (`create_task` result dropped): cancel-on-ack and position re-protection can be garbage-collected mid-run, and their exceptions go unobserved | `manager.py` `on_report` (cancel on ack); `session.py` `_schedule_protect` | §5.1 (protection), §5.2 (kill) | broker-connectivity | none (GC timing is not deterministic) | | **Fixed.** New `engine/ops/tasks.py` `TaskSet` keeps a strong reference until done and logs exceptions. It is used for cancel-on-ack (`manager.py`), re-protection (`session.py`) and kill re-flattening. `BrokerSession.stop()` cancels it. Tests: `tests/unit/ops/test_tasks.py`. |
| X-3 | LOW | After a completed kill, later `KILL` actions return the cached result and never flatten again, so exposure appearing after the kill stays open | `kill_switch.py` `trigger` | §5.2 kill switch, ADR-011 level-triggered actions | broker-connectivity | `test_x3_later_kill_actions_flatten_exposure_that_appears_after_the_kill` | | **Fixed.** The latch is kept (one flag, notification and KillResult), but while killed every later trigger plus `watch()` runs a single-flight re-check, throttled to 1 per `recheck_s` (1 s): a fresh reconcile, and if anything is open a CRITICAL event and the flatten again. Your `test_x3_...` now XPASSes, so please drop its xfail. Tests: `test_later_kill_flattens_exposure_that_appears_after_the_kill`, `test_watch_keeps_the_account_flat_while_killed`, `test_rechecks_are_throttled`. |
| X-4 | LOW | Two sources of truth for "killed": the CLI reset removes only the flag file, while the T2.4 wiring proposal reads `killed = flag OR db.kill_state` | `kill_switch.py` `main` (reset); findings/risk.md §5.1 | §5.2 manual reset | lead (main.py), broker-connectivity | T2.9 restart case (once main.py exists) | | **Agreed: the flag file is the single source of truth.** `KillSwitch` reads only the flag, and the CLI reset is the only way to clear it (refused while the run lock is held). Recommendation to the lead for main.py: decide killed from the flag file alone, and write `db.kill_state` on transitions as a history/mirror only, never read back to decide. |
| X-5 | INFO | `ClosedTrade.costs` is estimated: round-trip commission on the aggregated lots, swap = 0. With a minimum commission, a position filled in several deals under-counts the costs | `portfolio.py` `_on_closed` / `_commission` | §5.5 / §12 after costs | broker-connectivity | none | **Fixed.** The ClosedTrade now comes from the position's deals (`trade_from_deals`): broker gross P&L, every deal's commission and swap. If the history is unavailable, the fallback estimate charges `max(rate x lots, minimum)` per DEAL. Still exactly one publication. Tests: `test_split_fills_pay_the_minimum_per_deal` (3 deals x minimum), `test_trade_from_deals_signs_and_fallbacks`, plus `test_sl_hit_publishes_closed_trade_with_costs` (now equal to the charged commission). |

QA-side fix made during this review (not a finding against these modules):
- **Q-2:** the fake broker attached the intent's *absolute* SL/TP to MARKET fills. The real broker anchors the gateway's *relative* SL/TP to the actual fill, so slippage moves the levels.
- **Fixed in:** `tests/fakes/fake_broker.py`.
- **Test:** `tests/fakes/test_fake_broker.py::test_market_sltp_are_relative_to_the_actual_fill`.
- **Check:** all broker-connectivity tests still pass with the fix.

---

## Findings

### X-1 MEDIUM: a trade that opens and closes during an outage disappears

**What.** The sequence:
1. `place()` reaches the broker, then the link drops (`DisconnectAt.AFTER_BROKER_SILENT` / `_RAISE`).
2. The MARKET order fills, and the price then hits its SL before we reconnect.
3. After reconnecting, `ProtoOAReconcileReq` shows neither a working order with our `clientOrderId` nor a position with our label.
4. After two reconciles, `on_reconciled` declares the order `REJECTED / LOST_AFTER_RECONCILE`.
5. Because no opening fill or CLOSED report ever reached the portfolio, `_on_closed` has no book and publishes no `ClosedTrade`.

**Consequence.**
- The account's **equity** is still the broker's figure, so the daily-loss and kill limits stay correct.
- But the trade is missing from `trade.closed`. So:
  - the consecutive-loss cooldown can miss a loss (BRIEF §5.2)
  - the Sharpe gate's after-cost statistics skip it (§5.5)
  - the live-vs-backtest comparison under-counts trades (§7)
- The order is labelled "lost", which is false: it traded and lost money. A human reading the log could be misled into re-trading.

On home internet in Malaysia, outages of seconds to minutes are expected. The strategy holds positions for seconds to minutes, so this is plausible, not theoretical.

**Reproduce.** `tests/integration/test_execution_review.py::test_x1_trade_opened_and_closed_during_an_outage_is_not_declared_lost`, using broker-connectivity's harness with the real OrderManager, Portfolio and BrokerSession:
- BUY MARKET, then the link drops after it reaches the broker.
- The SL fills at the broker; `broker.closed_trades` has the losing trade.
- Actual result: `order.error == "LOST_AFTER_RECONCILE"`, and no `trade.closed`.

**Suggested fix (additive contract).** Add a gateway method for deal history, e.g. `BrokerGateway.deals_since(ts_ns) -> list[Deal]` backed by `ProtoOADealListReq`. On every reconcile that has unresolved unknown orders:
- resolve each order by its deals: the opening deal carries our `clientOrderId`/label; a closing deal for the same position means CLOSED
- synthesize the `ClosedTrade` from those deals

"Lost" then means "no deal and no order", which is what the name promises.

The fake broker already records `deals`. I'll expose them through the new method once the contract exists.

### X-2 LOW: fire-and-forget tasks without a reference

`asyncio.get_running_loop().create_task(...)` is called and the task is dropped in two places:
- **`manager.py` `on_report`:** cancel-on-ack during a kill or CANCEL_ALL
- **`session.py` `_schedule_protect`:** re-protecting a position without SL/TP

The asyncio documentation warns that the event loop keeps only weak references, so such a task "may get garbage collected at any time, even before it's done". Any exception the task raises is also never observed.

Both paths are retried (the kill loop, and the next snapshot's `_check_protection`), so the impact is a delay, not a permanent miss. That keeps it LOW, but the protection path is exactly where a delay matters.

**Fix:** keep the tasks in a `set` with `add_done_callback(set.discard)`, and log exceptions in the callback. Ruff's `RUF006` catches the `asyncio.create_task` form, but not `loop.create_task`, which is why lint passes today.

### X-3 LOW: a completed kill never flattens again

`KillSwitch.trigger` caches the first `_inflight` task, so every later call returns the same result. While the switch is killed, the risk engine emits `KILL` on every `check_limits` call (level-triggered, ADR-011), precisely "so a half-finished kill is retried". After the first kill reports *flat*, those repeats do nothing. Exposure that appears afterwards stays open while the engine reports itself killed, for example:
- a fill the kill couldn't see
- a position opened outside the engine
- a position restored by a broker-side correction

**Reproduce.** `test_x3_later_kill_actions_flatten_exposure_that_appears_after_the_kill`:
- kill → flat
- then a new position appears at the broker
- `om.execute(KILL)` → the position is still open 1 s later (the first kill took ~11 ms on the fake)

**Fix.** Keep the latch for the flag, the notification and `KillResult`. When a later trigger, or a periodic check while killed, sees positions or working orders in a fresh reconcile, run `_flatten` again. Whether a human may trade manually while the engine is killed is a human decision; the default should be "keep flat".

### X-4 LOW: two sources of truth for the kill state

The CLI `reset --i-confirm-reset` deletes `state/KILLED` and nothing else. The accepted T2.4 wiring proposal starts killed when **either** the flag file **or** the DB `kill_state` row says so. That gives two possible bugs:
- After a correct CLI reset, the engine would still start killed because of the DB row. This fails closed, but the reset doesn't work.
- If someone "fixes" that by preferring the DB, a later code path could clear the DB row without the flag, and the engine would trade while the flag says killed.

**Fix (lead, T2.4).** Make the flag file the single source of truth, which `KillSwitch` already treats it as. The DB `kill_state` table should be a history/log only. Alternatively, the CLI reset must clear both, atomically, and only while the run lock is free.

T2.9 will add a restart-after-reset case once `main.py` exists.

### X-5 INFO: ClosedTrade costs are estimates

`_on_closed` charges `2 × max(rate × total_lots, min_commission)` and no swap. The execution events carry no commission/swap, and this is documented. Two notes:
- When a position opened or closed in several deals and the per-side minimum applies, the true commission is higher. This gives an optimistic bias in the after-cost Sharpe (§5.5, §12).
- `ProtoOADeal` carries `commission` (and swap via the closing detail). If X-1's deal-history call is added, use the real figures.

---

## Requirement checklist (focus of T2.11)

| Requirement | Implementation | Verdict | Evidence |
|---|---|---|---|
| Unique client id; never send twice (§6.1) | `submit` dedupes by `client_order_id` and by identical `Signal`; labels must be unique | OK | `tests/unit/orders/test_manager.py::test_duplicate_client_id_and_identical_signal_are_never_resent`; fake `violations` empty |
| Never resend after a timeout without reconciling (§12) | `ConnectionLost`/`RequestTimeout`/missing ack → `outcome_unknown`, all submits blocked, reconcile requested; resolved by `clientOrderId` or label; LOST only after 2 reconciles ≥ `lost_grace_s`; never re-sent | OK (X-1: LOST is mislabelled when the trade already closed) | `test_outcome_unknown_is_resolved_by_label_never_resent` (both disconnect modes), `test_uncorrelated_rejection_is_declared_lost_after_two_reconciles`; X-1 |
| `NotConnected` = nothing sent | REJECTED locally, reconnect requested; no outcome-unknown block | OK | `test_disconnect_before_broker_nothing_sent_then_recovers` |
| Orders only after connect + reconcile (ADR-011) | `om.ready` set only by a successful reconcile after every (re)connect | OK | session tests; fake flags "place before reconcile" (never raised) |
| SL+TP attached at placement (§5.1, §12) | `build_order`: relative for MARKET, absolute for LIMIT/STOP; gateway refuses wrong-side / off-step / over-precise prices locally | OK | gateway unit tests; fake refusal tests |
| SL/TP cover the filled volume after partial fills (§6.1) | SL/TP sit on the order and so on the position at the broker; a position reported without them is repaired by `amend_sltp` from the intent, or closed | OK (broker behaviour on a partial fill still to be confirmed on demo) | `test_limit_partial_fills_then_ttl_backstop`, `test_unprotected_position_is_repaired_from_intent`, `test_unknown_unprotected_position_is_closed` |
| TTL (§6.1) | Broker GTD (`expirationTimestamp`) plus a local backstop cancel at ttl + grace | OK | `test_limit_partial_fills_then_ttl_backstop` |
| No orphaned orders (Phase 4) | Reconcile resolves every non-terminal order (GONE, CLOSED, LOST); kill and CANCEL_ALL cover broker-reported working orders incl. foreign ones; cancel-on-ack for in-flight entries | OK (X-2) | `test_cancel_all`, `test_cancel_in_flight_entry_on_acknowledgement` |
| No orphaned positions (Phase 4) | Unknown positions → `RECONCILE_MISMATCH` CRITICAL; vanished ones → WARN after grace | OK | `tests/unit/portfolio/test_portfolio.py` |
| Duplicate / out-of-order events (§11) | `exec_id` dedupe before apply/publish; monotonic state machine; cumulative `filled_lots` | OK | `test_duplicated_and_reordered_events`, `tests/unit/orders/test_state.py` |
| Idempotent action executors (ADR-011) | Close/cancel in-flight windows (`close_retry_s`, `cancel_retry_s`); repeated CLOSE_ALL sends one close per position | OK | `test_close_all_is_idempotent` |
| Kill switch: cancel, close at market, stop strategy, persistent flag, alert (§5.2) | Flag first (fsync), block, stop strategy, flatten loop, background retry, `KILL_SWITCH` event + notification | OK (X-3) | `tests/unit/ops/test_kill_switch.py` (flat in ~11.5 ms on the fake with 3 positions + 2 orders) |
| Kill survives restart; manual reset only (§5.2) | `enforce_on_startup`; reset is CLI-only and refused while the run lock is held | OK (X-4 for main.py) | kill-switch tests; T2.9 restart case |
| Kill < 2 s (Phase 4) | Concurrent cancel/close per 50 ms reconcile loop | OK on the fake; **must be measured on demo** | T2.9 `test_kill_switch_flattens_in_under_2s_and_survives_restart` |

## Method

1. Read every line of the files listed at the top against BRIEF §5.1, §5.2, §6.1, §11 and §12, ADR-009/011/012/014, and the Open API facts in `docs/findings/connectivity.md` plus the vendored `.proto` files.
2. Attacked the guarantees broker-connectivity stated, using their component harness (`tests/unit/orders/harness.py`) and the fake broker's own breach detection (`violations`, `stop_outs`).
3. Reproduced each finding with a failing test where the behaviour is deterministic.
