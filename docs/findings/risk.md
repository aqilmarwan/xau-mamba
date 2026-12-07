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
| A11 | "Weekend: close all positions before the Friday close" | The weekend is the **longest** closed period of the weekly schedule. From `friday_flatten_minutes_before_close` before it, positions are closed (CLOSE_ALL, CANCEL_ALL) and entries are blocked. `0` disables the flatten. **DECIDED: 0 = off, confirmed by the human (ADR-013).** Holiday and early-close windows (`SymbolSpec.holidays`, ADR-016) are handled the same way: the market is closed during the window, entries are blocked within the daily-break buffer before and after it, and positions are flattened from `friday_flatten_minutes_before_close` before it (0 = off). | The rule follows the schedule, so it's DST-safe and needs no hard-coded weekday or time. |
| A12 | "Option to close positions first" (break, news) | Break: CLOSE_ALL from N min before the break starts. News: CLOSE_ALL for the whole ±N window. Both are off by default (`flatten_before_*: false`), as in risk.yaml. | Being flat for the whole news window is stricter than "just before the event". |
| A13 | News `impact` | Events of **every** impact (high and medium) cause a blackout. Windows are inclusive `[t−N, t+N]`. Overlapping windows merge naturally. | Stricter. |
| A14 | Stale data | Blocked if `market.stale`, if there's no tick yet, or if the last tick's `recv_ts_ns` is older than `stale_after_seconds`. **Added:** the account state must also be no older than `stale_after_seconds` (check `account_fresh`). | Sizing from an old equity figure could oversize right after a loss. **[lead]:** the portfolio must refresh `AccountState.ts_ns` at least this often while the engine is running. Since review R-2, a snapshot taken before the current trading-day start also fails `account_fresh`, and it never latches a new daily lock: it still carries the previous day's `day_start_equity`. |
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

## 5. main.py wiring (T2.4 proposal for the lead)

This is a sketch, not drop-in code. Names marked *(T2.x)* are interfaces the Wave 2 owners are still building, so adjust them to the real ones. Everything from `engine.risk`, `engine.gate`, `engine.storage`, `engine.transport` and `engine.portfolio.baseline` exists today.

### 5.0 Principles

1. **One task owns the risk engine.** `DefaultRiskEngine` is stateful and not re-entrant, so ticks, account updates, position snapshots, closed trades, signals and a 1 s timer all go through one `RiskLoop` task that processes them in order. This makes "check_limits immediately before evaluate" (ADR-011) a plain sequential call, and keeps decisions replayable.
2. **The clock is read in main only:** `now_ns = clock_ns()`, injectable for replay. The engine never reads it.
3. **A 1 s timer drives `check_limits` even with no ticks.** Without it, stale data, disconnect alerts and the pre-weekend flatten would never fire while the market is quiet or the link is down.
4. **Fail closed when an input is unknown.** No tick means a stale market. No margin quote means `expected_margin_per_min_lot = 0`, which the engine skips with a reason. Not reconciled means `connected = False`.

### 5.1 (a) Startup sequence

```python
risk_cfg = app.risk                                   # load_config(): risk.yaml, frozen
news = app.news

db = await Database.open(app.engine.storage.sqlite_path)
gateway = OpenApiGateway(..., account_refresh_s=1.0)  # see 5.6 item 1
await gateway.connect()
spec = await gateway.symbol_spec(app.engine.symbol)

# Kill flag: either source wins (BRIEF §5.2: restart needs a manual reset).
flag = risk_cfg.kill_switch.flag_file                 # state/KILLED
ks = await db.get_kill_state()
killed = flag.exists() or (ks is not None and ks.killed)
kill_reason = (ks.reason if ks and ks.killed else None) or ("flag file present" if flag.exists() else None)

# Loss streak across restarts (findings A6): the trades since the latest win.
recent = await db.closed_trades_since_last_win(limit=1000)   # NEW storage query, 5.6 item 2

risk = DefaultRiskEngine(risk_cfg, news, spec, killed=killed, kill_reason=kill_reason,
                         recent_closed_trades=recent)

gate = SharpeGateImpl(risk_cfg.gate, strategy_ids=enabled_strategy_ids)
gate.seed(await db.closed_trades(from_ts_ns=now - 30 * DAY_NS))  # oldest first; window keeps the last 100

# Today's trades for check_limits: the same boundary as day_start_equity and the daily lock.
day0 = trading_day_start_ns(spec.schedule, now)
trades_today = await db.closed_trades(from_ts_ns=day0)

positions, working = await gateway.reconcile()        # broker is the truth
reconciled = True                                      # only now; see 5.5

# Pre-flight (BRIEF §11), risk part: refuse to START THE STRATEGY LOOP (risk loop still runs) if
#   killed; spec.schedule empty; unprotected positions after reconcile; no ExpectedMargin;
#   account state older than stale_after_seconds. Print risk.yaml values and the env loudly.
```

`closed_trades_since_last_win` needs a new storage method (dashboard-owned). Proposed SQL, which uses the existing `closed_ts_ns` index and only reads `pnl_net` for its sign:

```sql
SELECT payload FROM (
  SELECT closed_ts_ns, payload FROM closed_trades
  WHERE closed_ts_ns >= COALESCE(
      (SELECT MAX(closed_ts_ns) FROM closed_trades WHERE CAST(pnl_net AS REAL) > 0), 0)
  ORDER BY closed_ts_ns DESC LIMIT :limit)
ORDER BY closed_ts_ns;
```

- It is bounded by the current losing streak, and a long streak hits the cooldown and kill limits anyway. No "days back" setting is needed.
- **Don't use `closed_trades(from, to, limit)` for this.** It returns the *oldest* `limit` rows, so the newest trades would be cut first.
- Storage caveat: `closed_trades.position_id` is the PRIMARY KEY, so two partial closes of one position would overwrite each other. The risk engine de-duplicates by `(position_id, closed_ts_ns)`, so it isn't affected, but the dashboard owner should know.

### 5.2 (b) The risk loop

```python
class RiskLoop:                     # the ONLY caller of risk.evaluate / risk.check_limits
    async def run(self) -> None:
        with bus.subscribe(Topic.TICK, Topic.ACCOUNT, Topic.POSITIONS, Topic.TRADE_CLOSED,
                           Topic.SIGNAL, Topic.CONNECTION) as sub:   # lossless (mixed topics)
            timer = periodic(1.0)                                    # merged into the same queue
            async for topic, payload in merge(sub, timer):
                now = clock_ns()
                match topic:
                    case Topic.TICK:         self.last_tick = payload
                    case Topic.ACCOUNT:      self.account = payload
                    case Topic.POSITIONS:    self.positions = payload.positions
                                             self.working = payload.working_orders
                    case Topic.TRADE_CLOSED: self.on_trade_closed(payload)
                    case Topic.CONNECTION:   self.on_connection(payload)       # 5.5
                    case Topic.SIGNAL:       await self.on_signal(payload, now); continue
                    case "timer":            pass
                self.run_limits(now)

    def market(self, now: int) -> MarketState:
        t = self.last_tick
        stale = t is None or now - t.recv_ts_ns > self.stale_after_ns
        return MarketState(last_tick=t, spread=t.spread if t else Decimal(0),
                           stale=stale, connected=self.connected_and_reconciled)

    def run_limits(self, now: int) -> None:
        day0 = trading_day_start_ns(self.spec.schedule, now)
        self.trades_today = [t for t in self.trades_today if t.closed_ts_ns >= day0]
        events, actions = risk.check_limits(
            self.account, self.trades_today, self.positions, self.market(now), now,
            working_orders=self.working_with_in_flight())
        for e in events:  bus.publish(Topic.RISK_EVENT, e)   # recorder -> db.add_risk_event
        for a in actions: bus.publish(Topic.RISK_ACTION, a)
        self.executor.apply(actions, self.positions, self.working)          # 5.3

    def on_trade_closed(self, t: ClosedTrade) -> None:
        self.trades_today.append(t)        # check_limits merges it into the streak memory
        gate.update(t)
        for sid in gate_ids: bus.publish(Topic.GATE, gate.status(sid, clock_ns()))

    async def on_signal(self, sig: Signal, now: int) -> None:
        if gate.route(sig.strategy_id) is not SignalRoute.EXECUTE:
            log.info("shadow signal %s", sig)     # SHADOW/DROP: never call risk.evaluate here,
            return                                # every approval counts toward the throttle
        self.run_limits(now)                      # ADR-011: immediately before evaluate
        d = risk.evaluate(sig, self.account, self.positions, self.spec, self.market(now),
                          self.em_per_min_lot(sig), now,
                          working_orders=self.working_with_in_flight())
        bus.publish(Topic.RISK_DECISION, d)
        if not d.approved:
            return
        intent = OrderIntent(client_order_id=uuid4(), signal=sig, side=sig.side,
                             order_type=sig.order_type, lots=d.lots, limit_price=sig.limit_price,
                             sl=d.sl, tp=d.tp, ttl_ms=sig.ttl_ms, label=make_label(sig))
        bus.publish(Topic.ORDER_INTENT, intent)
        order_manager.submit(intent)              # (T2.1) enqueue only, no await on the broker here
```

**In-flight entries.** Between approval and the broker's working order showing up in a `positions` snapshot, the engine can't see the new order. A second signal in that window would size tranche 1 again. `working_with_in_flight()` closes that gap by adding a placeholder for every intent the order manager has sent but the broker hasn't yet reported:

```python
def working_with_in_flight(self) -> list[WorkingOrder]:
    out = list(self.working)
    seen_ids = {w.client_order_id for w in out}                    # broker already reports it
    seen_labels = {p.label for p in self.positions}                # filled (ADR-014 label)
    for i in order_manager.in_flight_entries():          # (T2.1) SENT, not yet ACCEPTED/FILLED
        if i.client_order_id not in seen_ids and i.label not in seen_labels:
            out.append(WorkingOrder(broker_order_id=0, client_order_id=i.client_order_id,
                                    position_id=None, side=i.side, order_type=i.order_type,
                                    lots=i.lots, price=i.limit_price, sl=i.sl, tp=i.tp,
                                    state=OrderState.SENT, ts_ns=now))
    return out
```

The engine's existing `no_working_entry` and `same_direction` checks then block correctly, and the block is recorded in `RiskDecision.checks`. `broker_order_id=0` marks it as a placeholder; the risk engine never uses that id. (The two `seen` tests must match however T2.1 maps an intent to its broker order and position.)

**`expected_margin_per_min_lot`** (BRIEF §6.2, precomputed off the hot path):
- A background task calls `gateway.expected_margin(spec.symbol_id, spec.min_lots)` every 5 s, on spec reload, and on every reconnect. It stores `(em, price_at_fetch, ts)`.
- At evaluate time, use `em × max(1, entry / price_at_fetch)`. Margin grows linearly with price, so this never under-estimates after a rally.
- If nothing has been fetched yet, or the value is older than 60 s, pass `Decimal(0)`. The engine then skips with "invalid expected margin" (fail closed).

### 5.3 (c) Action executor (level-triggered → idempotent)

The same action can arrive every second. The executor turns each one into **at most one outstanding broker request per target**. It only issues the request again once the broker's truth (a fresh, reconciled snapshot) shows the target still exists **and** the previous request has resolved. This follows BRIEF §6.1: never resend after a timeout without reconciling.

```python
class ActionExecutor:
    pending_close: dict[int, Pending]     # position_id -> request in flight
    pending_cancel: dict[int, Pending]    # broker_order_id -> request in flight

    def apply(self, actions, positions, working) -> None:
        open_ids = {p.position_id for p in positions}
        live_orders = {w.broker_order_id for w in working_entry_orders(working, positions)}  # R-1
        self.pending_close = {k: v for k, v in self.pending_close.items() if k in open_ids}  # done
        self.pending_cancel = {k: v for k, v in self.pending_cancel.items() if k in live_orders}
        for a in actions:
            match a.kind:
                case RiskActionKind.KILL:
                    kill_switch.trigger(a.reason)             # (T2.3) latched: no-op if already running/killed
                case RiskActionKind.CANCEL_ALL:
                    for oid in live_orders:  self.cancel_once(oid)
                    order_manager.cancel_in_flight_entries()  # (T2.1) not yet at the broker: drop/cancel on ack
                case RiskActionKind.CLOSE_ALL:
                    for pid in open_ids:     self.close_once(pid)
                case RiskActionKind.CLOSE_POSITION:
                    if a.position_id in open_ids: self.close_once(a.position_id)
                case RiskActionKind.BLOCK_ENTRIES:
                    pass   # advisory: evaluate already refuses; dashboard reads risk.action

    def close_once(self, pid: int) -> None:
        p = self.pending_close.get(pid)
        if p is None or p.resolved_and_reconciled_since():   # ack lost / rejected AND a newer
            self.pending_close[pid] = spawn(gateway.close_position(pid))   # reconcile still shows it
```

| Action | Executor | Idempotency key | Done when |
|---|---|---|---|
| `KILL` | `kill_switch.trigger(reason)` *(T2.3)*: persist flag + `db.set_kill_state`, cancel all, close all at market, stop the strategy loop, alert | the kill latch (switch already active) | flag persisted; positions and orders gone after reconcile |
| `CANCEL_ALL` | `gateway.cancel(oid)` for each working entry order, and cancel in-flight intents | `broker_order_id` (plus the in-flight `client_order_id`) | the order is absent from the reconciled snapshot |
| `CLOSE_ALL` | `gateway.close_position(pid)` for each open position (market) | `position_id` | the position is absent from the snapshot |
| `CLOSE_POSITION` | `gateway.close_position(pid)` | `position_id` (shared with CLOSE_ALL) | the position is absent |
| `BLOCK_ENTRIES` | nothing (advisory). Log only when the reason text changes | - | - |

- **External kill triggers** (dashboard `POST /kill`, CLI, a flag file appearing) call `risk.kill(reason)` first and then `kill_switch.trigger(reason)`. The engine then returns `KILL` on every later `check_limits` call, so a half-finished kill is retried by the same executor.
- The flag file is watched by the 1 s timer.
- No reset endpoint (CONTRACTS §7).

### 5.4 (d) Spec reload and DST

```python
async def on_reconnected_and_reconciled():           # also once per trading day at day start
    spec = await gateway.symbol_spec(symbol)         # transport re-derives the UTC schedule (DST)
    if spec != risk.spec:
        risk.update_spec(spec)                       # check_limits uses it from the next call
        loop.spec = spec                             # the same object goes to evaluate(spec=...)
        margin_cache.invalidate()                    # leverage tiers / min lot may have changed
```

- The risk engine is correct for **any** schedule it is given, so DST safety depends only on the transport re-deriving it.
- Broker DST switches happen over a weekend, so a refresh at the Sunday reopen (and on every reconnect) is enough. Refreshing at every trading-day start is a cheap extra safety net.
- `evaluate` also stores the spec it receives, but `check_limits` (weekend flatten, daily lock) needs `update_spec` while no signals arrive.

### 5.5 (e) `MarketState.connected`

`connected` must be **True only when both hold**: the Open API link is `CONNECTED` **and** reconciliation has completed since that connection, with its result applied to `positions`/`working`.

```python
def on_connection(self, cs: ConnectionStatus) -> None:     # Topic.CONNECTION (link=openapi)
    if cs.state is not ConnectionState.CONNECTED:
        self.reconciled = False                            # any drop invalidates it
    self.link_up = cs.state is ConnectionState.CONNECTED

# portfolio (T2.2), after every (re)connect:
positions, working = await gateway.reconcile(); apply(...); publish POSITIONS
loop.reconciled = True                                     # set via an event, inside the loop task
connected_and_reconciled = loop.link_up and loop.reconciled and not portfolio.mismatch_open
```

- Keep it False while a `RECONCILE_MISMATCH` is unresolved (conservative).
- A FIX QUOTE link, if adopted, feeds prices only. It must **not** set `connected`, because orders and reconciliation go over the Open API.
- Stale prices are tracked separately, through `MarketState.stale` and the tick age.

### 5.6 Requests to other owners that this wiring depends on

1. **broker-connectivity (gateway / T2.2): refresh `AccountState` every ≤ 1 s even when flat.**
   - Today `_periodic_account` skips the refresh with no open positions.
   - While flat, `AccountState.ts_ns` would then age past 5 s, and `evaluate` would refuse every first entry on `account_fresh`.
   - Cost: about 3 requests/s, well under the 50/s limit.
   - Do **not** re-stamp `ts_ns` without a broker read: that would defeat the check.
2. **dashboard (storage):** add `closed_trades_since_last_win(limit)` with the SQL in 5.1.
3. **broker-connectivity (T2.1):** the order manager must expose `in_flight_entries()` and `cancel_in_flight_entries()` for 5.2 and 5.3. It also needs a mapping from an intent to its broker order/position, by `client_order_id` and by `label`.
4. **broker-connectivity (T2.3):** `kill_switch.trigger()` must be idempotent and latched, persist both `state/KILLED` and `kill_state`, and be callable from the risk loop without blocking it (spawn a task).
5. **lead:** every engine call runs inside the single risk-loop task. The API server's kill endpoint should send a message to that task, not call `risk.kill` from another task.

## 6. T2.10 risk review (qa-verifier): responses

The full table is in `docs/reviews/risk_review.md` (Response column).

- **R-1, fixed:** working entry orders are now side-aware (see `checks.working_entry_orders`).
  - The unfilled remainder of a partially filled entry, which the Open API links to its position, blocks adds, and `CANCEL_ALL` cancels it.
  - An opposite-side linked order is a close in flight and is never cancelled.
- **R-2, fixed:** an account snapshot taken before the current trading-day start can't latch a new daily lock, and it fails `account_fresh`.
- **R-6, fixed:** the streak history is capped at `max(consecutive_losses, 100)` trades.
- **R-3, fixed (ADR-016):** holiday windows are closed periods (see A11). Trading-day boundaries for the daily lock still come from the weekly schedule. During a holiday no trading happens, so a lock that releases inside the closure is equivalent to one released at the reopen.
- **R-5, accepted:** the dynamic-leverage aggregation rule waits on demo evidence (broker-connectivity).
- **R-4:** belongs to the lead and quant-research. The gate already provides `seed()`.

## 7. Gate seeding (ADR-015)

- **Seeds vs real trades:**
  - `SharpeGateImpl.seed(trades)` adds backtest out-of-sample trades, flagged as seeds.
  - `update(trade)` adds real demo/live trades.
  - `seeded_trades(sid)` and `real_trades(sid)` give the split, and `GateStatus.seeded_trades` is filled by `status()`.
- **Call order:** seeds must be added before any real trade of the same strategy, and `seed()` raises otherwise. At startup, main seeds from the latest qualifying run, then replays the stored real trades through `update()`, oldest first. Real trades then push the seeds out of the `window_trades` window, oldest first.

## 8. Review of the lead's `engine/main.py` risk wiring (T2.4), 2026-12-07

Reviewed read-only against §5. The findings went to the lead; main.py is the lead's file.

- **H-1, HIGH: an acknowledged entry order is invisible to risk.**
  - `OrderManager.in_flight_entries()` drops an order once the broker acknowledges it.
  - `Portfolio.working_orders` is only replaced by reconcile snapshots, which happen on reconnect or on request.
  - So an accepted but unfilled limit entry is passed to neither `evaluate` nor `check_limits`.
  - A second signal then sizes tranche 1 again (BRIEF §5.1: the add-on rule, and total margin ≤ budget), and a daily lock or flatten doesn't cancel it.
  - **Fix:** pass every non-terminal own entry order (SENT, ACCEPTED, PARTIALLY_FILLED) as a `WorkingOrder` with its real `broker_order_id` and `position_id`, de-duplicated by `client_order_id`.
- **M-1, MEDIUM: repeated `check_limits` failures silently turn monitoring off.** The risk loop logs and continues.
  - **Risk side, fixed here:** freshness is now recorded only when a `check_limits` call completes, so `evaluate` fails closed after a failed call. Test: `test_failed_check_limits_does_not_count_as_fresh`.
  - **main side:** escalate when there has been no successful `check_limits` for a few timer periods: a critical alert, and the kill switch, since the §5 controls are offline.
- **L-1, LOW:** `_run_limits` skips `check_limits` until the first `AccountState` arrives, so stale-data and disconnect alerts can't fire before that. Alert if no account has arrived some seconds after the session is ready.
- **L-2, LOW:** the gate replays the DB query inside the per-strategy loop (hoist it). `SharpeGateImpl.update` doesn't de-duplicate, so it relies on ADR-012's one `trade.closed` per position.
- **Accepted deviations from §5:**
  - (a) BLOCK_ENTRIES is not forwarded.
  - (b) Actions are published only when the set changes. A margin-close reason contains the P&L, so it is re-published every call while active; that's harmless.
  - (c) `connected = session.ready`. `Portfolio.apply_snapshot` adopts the broker's truth, so §5.5's "no open RECONCILE_MISMATCH" clause isn't needed.

**Re-review after 4c40962 (fixes by the lead).** I verified end to end against the fake broker with scratch scripts (not committed):

- **H-1 closed.**
  - With an acknowledged, resting BUY LIMIT (the portfolio snapshot still showed 0 working orders), the second signal is refused on `no_working_entry`, and the broker holds 1 order.
  - With the daily limit hit, `check_limits` emits `CANCEL_ALL` for it.
- **M-1 closed** when `check_limits` breaks after a success: the watchdog kills after 3.5 s with a 1 s period.
- **M-1 residual (MEDIUM): if `check_limits` never succeeds, the watchdog stays silent.**
  - `_last_limits_ok` stays `None` and the watchdog only fires `if last is not None`.
  - Reproduced: account present, session ready, `check_limits` raising from the first call. After 8 periods: not killed, and no critical alert.
  - Entries still fail closed (`limits_fresh`), but startup positions get no kill, closes or margin guard.
  - **Fix:** start the watchdog clock when the session is ready and an account exists (`last = _last_limits_ok or <ready-with-account since>`).

- **Residual fixed in 930b789, re-verified by risk-engine:** the same scenario now kills the engine with a critical "kill switch (watchdog)" alert. H-1 and M-1 are both closed.
