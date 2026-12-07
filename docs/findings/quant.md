# Quant findings (owner: quant-research)

> **STATUS 2026-12-07: T2.6 FINAL ON SYNTHETIC DATA. EVERY NUMBER BELOW IS SYNTHETIC.**
> No recorded XAUUSD ticks exist (the Open API app is inactive). The synthetic generator's
> trend regimes are MY assumption, not a property of gold, so these results describe the
> pipeline, the cost drag and the sizing risk. They do not show that anything makes money on
> real XAUUSD. **Final values need recorded ticks**, and the gate/filter values in `risk.yaml`
> are human-gated: everything in §2 is a PROPOSAL.
>
> Data-source tags (all under `research/runs/wf-momentum_v1-9f7aeed75c/`):
>
> | Tag | Source | What it is |
> |---|---|---|
> | **[WF]** | `study.json` | Walk-forward study: 56 calendar days = 41 trading days; 6 folds of 10 train / 5 test days; 36-set grid; edge mode from USD 125 |
> | **[EC]** | `edge_check.json` | CONSTANT-SIZE edge measurement: USD 1M start, so every trade is `max_lots` = 50 and the full period is traded. Free of the survival bias described in §4 |
> | **[SZ]** | `sizing_study.json` | Sizing sensitivity (§5) |
> | **[NULL]** | `study.json` / `edge_check.json` | Zero-drift synthetic market (no edge by construction); the control |
> | **[NULL-MC]** | — | Data-free simulation of the per-trade Sharpe under zero edge |
>
> Code: git c99ea27 for every module the backtest imports. The study's `code_changed_during_run`
> flag is explained in §10.

## 0. Bottom line

1. **No after-cost edge that the gate would accept.**
   - Constant size **[EC]**: baseline params +0.016 per trade after costs (n = 1,693), against
     +0.241 frictionless.
   - Stitched out-of-sample: +0.039 after costs (n = 1,013) against +0.247 frictionless.
   - Both after-cost values are within about 1.3 standard errors of zero (SE about 1/sqrt(n)).
   - **The edge exists only without costs**, which eat 87-94% of pre-cost P&L.
2. **On synthetic data the Sharpe gate would stay shut.**
   - The out-of-sample +0.039 is far below the proposed 0.25 threshold.
   - Replayed over the out-of-sample trades, the gate is open for only 2% of trades at 0.25 / 50
     **[EC]**.
3. **The control behaves:** the null market is negative both ways **[EC][NULL]** (−0.222 after
   costs, −0.056 frictionless), and the gate never opened on it at any threshold.
4. **Ruin at USD 125 is near-certain with full-margin sizing, in every variant tested [SZ]:**
   - Monte Carlo P(kill) = 1.00, median 3-5 trading days.
   - The as-live runs were killed on trading day 3-6, sometimes while UP (e.g. equity 214 after
     a 357 peak).
   - Lowering `margin_usage` barely helps: at USD 125 the 20% max-loss-per-trade cap sets the
     size, not the margin budget.
   - Only **fixed_fractional at 1%** survived as-live. On the null market even that dies
     (median 75 days): sizing slows ruin but cannot create an edge.
5. **Recommendation:**
   - demo forward test only, gate fail-closed
   - rerun the whole study on recorded ticks before any live decision
   - the sizing evidence (§5) is for a human risk decision; `risk.yaml` is untouched

## 1. Sharpe statistic (mirrors risk findings A17)

The gate statistic, and the PRIMARY Sharpe in every report (`sharpe_per_trade_gate`):

- `r_i = pnl_net_i / (lots_i x entry_i)`: after-cost net P&L per unit of notional.
- `Sharpe = mean(r) / stdev(r)` with the sample stdev. It is **per trade and NOT annualised**,
  over the last `window_trades` (100).
- The gate is open only if n >= `min_trades` and Sharpe >= `sharpe_threshold`. An undefined
  Sharpe means closed.
- Computed with `engine.gate.sharpe_gate.per_trade_return` / `rolling_sharpe`, so the numbers
  are identical to the live gate.

Also reported, each labelled:
- `sharpe_per_trade_equity`: `pnl_net / equity at entry`, the Monte Carlo unit.
- `sharpe_daily_annualised`: x sqrt(252).
- `gate`: the gate replayed over the trade sequence.

## 2. PROPOSALS for the human (SYNTHETIC evidence; `risk.yaml` is human-gated)

| Key | Current | Proposal | Range | Confidence |
|---|---|---|---|---|
| `gate.sharpe_threshold` | 1.0 (placeholder) | **0.25** | 0.20-0.30 | Medium. The false-open side holds for any data; the edge side needs real ticks |
| `gate.min_trades` | 30 | **50** | 30-50 | Medium |
| `filters.max_spread` | 0.50 USD | **interim 0.20 USD**; the final rule is about the MEDIAN of RECORDED spreads | 0.20-0.30 | Low. The synthetic spread level is made up; only the relative rule transfers |

### `sharpe_threshold` 0.25 and `min_trades` 50

1. **False-open rate with zero edge [NULL-MC]** (200k simulations per cell). Null quantiles of
   the per-trade Sharpe:

   | n trades | normal p90 / p95 / p99 | TP 1.5R, SL 1R, 40% wins p90 / p95 / p99 |
   |---|---|---|
   | 30 | 0.24 / 0.31 / 0.45 | 0.20 / 0.26 / 0.40 |
   | 50 | 0.19 / 0.24 / 0.34 | 0.16 / 0.24 / 0.32 |
   | 100 | 0.13 / 0.17 / 0.24 | 0.12 / 0.16 / 0.22 |

   - At 0.25, a zero-edge strategy opens the gate about 5% of the time at 50 trades, and about
     1-2% at 100.
   - At `min_trades = 30` the same 5% needs 0.31.
   - The gate re-tests after every trade, so the chance of EVER opening is higher than these
     one-shot rates.
   - `1.0` means winning about 85% of the time on symmetric payoffs; it keeps everything in
     shadow forever.
2. **Control [EC][NULL]:** on the zero-drift market the gate never opened at any threshold >= 0
   (min_trades 30 or 50).
3. **Gate replayed over the stitched out-of-sample trades, constant size, after costs [EC]**
   (n = 1,013, overall +0.039). P&L is in USD at 50 lots and is only comparable within this
   table:

   | threshold | share of trades open (min 30 / min 50) | P&L of the open trades (min 50) |
   |---|---|---|
   | 0.00 | 70% / 68% | +222,850 |
   | 0.10 | 37% / 35% | +110,450 |
   | 0.15 | 21% / 19% | −11,800 |
   | 0.20 | 8.5% / 6.9% | +53,200 |
   | **0.25** | **3.5% / 2.0%** | **−18,250** |
   | 0.30 | 1.7% / 0.5% | −35,700 |

   - A high rolling Sharpe did not predict the next trades (the P&L is not monotone in the
     threshold). On this evidence the gate is a fail-safe, not an alpha filter.
   - A marginal edge (+0.04) is ruinous under the current sizing anyway (§5), so keeping the
     gate shut below about 0.2-0.25 is the right trade-off. **On synthetic data the gate stays
     shut (2% open).**
4. **Cost of `min_trades = 50`:** at 26-41 trades a day **[EC]**, 50 trades is 1-2 demo days. The
   ADR-015 seed fills it at startup once a qualifying RECORDED walk-forward run exists.

### `max_spread`: interim 0.20 USD (changed from 0.30 in the partial report)

- Synthetic spread percentiles (USD) **[WF]**: p10 0.12, p50 0.18, p75 0.26, p90 0.33, p95 0.38,
  p99 0.73.
- Constant-size sweep of the risk filter, baseline params, after costs **[EC]**:

  | max_spread | gate Sharpe | trades | trades / day | costs as % of pre-cost P&L |
  |---|---|---|---|---|
  | **0.20** | **+0.193** | **1,077** | 26.3 | 58% |
  | 0.30 | +0.055 | 1,503 | 36.7 | 82% |
  | 0.40 | +0.025 | 1,664 | 40.6 | 91% |
  | 0.50 (current) | +0.016 | 1,693 | 41.3 | 94% |

- Of everything tried, avoiding wide-spread periods is the biggest after-cost lever. It costs
  36% of trades at 0.20 vs 0.50. Even so, +0.193 per trade is still below the proposed 0.25
  gate threshold.
- **Why 0.20 only as an interim:**
  - My synthetic base spread (0.15) is an assumption.
  - What transfers is the rule "allow entries only at or below about the median recorded
    spread". 0.20 is the synthetic p55.
  - If real spreads are wider, a fixed 0.20 would block most entries. That fails SAFE (fewer
    trades), but it should be reset from recorded data.
  - In the synthetic data, the filter mostly removes the volatile regime and the
    break/news windows.

## 3. Walk-forward [WF]

- Grid: `mom_lookback` {4, 8} x `entry_z` {1.5, 2.0, 2.5} x `sl_atr` {1.5, 2.0, 3.0} x TP/SL
  {1.0, 1.5}, 36 sets.
- Selection: the best after-cost gate Sharpe on the train window only (it needs >= 30 trades).
- Out-of-sample: one continuous stitched run (`backtest.walkforward.SwitchingStrategy`).

| fold | chosen params (mom, z, SL, TP in ATR) | in-sample | out-of-sample | best OOS in hindsight |
|---|---|---|---|---|
| 0 | 8, 2.5, 3.0, 4.5 | +0.094 | −0.019 | +0.078 |
| 1 | 4, 2.5, 3.0, 4.5 | +0.110 | +0.023 | +0.327 |
| 2 | 4, 2.0, 1.5, 1.5 | +0.327 | −0.029 | +0.026 |
| 3 | 4, 2.0, 1.5, 1.5 | +0.039 | n/a (< 2 trades) | +0.283 |
| 4 | 4, 2.0, 3.0, 4.5 | +0.283 | +0.193 | +0.315 |
| 5 | 4, 2.0, 3.0, 4.5 | +0.226 | +0.009 | +0.154 |

(Per-fold values come from the edge-mode runs at USD 125, which are survival-biased (§4); treat
them as indicative.)

- In-sample to out-of-sample decay is 0.1-0.35 per fold.
- The whole-period grid: 13 of 36 sets have a positive after-cost Sharpe; the best is +0.087.
- The selection is stable in one respect: wider SL/TP (3.0 / 4.5 ATR) was chosen in 4 of 6
  folds.
- **Stitched OOS, constant size [EC]:** +0.039 after costs (n = 1,013, 33 a day, win rate 55%,
  expectancy +0.12R, fill rate 44%, mean hold 5.9 min). Frictionless: +0.247.

## 4. Costs and sensitivity

**Survival bias (found in this study and fixed).** In edge mode from USD 125, full-margin sizing
lets after-cost equity collapse (drawdown −99.6%). The strategy then stops trading, so samples
are truncated: **[WF]** baseline has 255 trades after costs against 1,879 frictionless. Any
variant that survives longer trades more. The **[WF]** one-at-a-time and cost tables are
therefore confounded. Use the **[EC]** constant-size numbers below; the **[WF]** tables stay in
`study.json` for reference only.

Constant size **[EC]**, baseline params, after costs unless stated:

| case | gate Sharpe | n | costs as % of pre-cost P&L | note |
|---|---|---|---|---|
| after costs (spread + 3.5/lot/side + 0.05 slippage + 200 ms) | +0.016 | 1,693 | 94% | about zero |
| **FRICTIONLESS** (no spread, commission, slippage or latency) | **+0.241** | 1,879 | 20% | **the edge exists only here** |
| stitched OOS after costs | +0.039 | 1,013 | 87% | |
| stitched OOS frictionless | +0.247 | 1,148 | 19% | |
| **NULL control, after costs** | **−0.222** | 624* | — | negative, as it should be |
| **NULL control, frictionless** | **−0.056** | 1,464 | — | negative |

\* The null after-cost run lost the whole USD 1M stake at 50 lots and stopped early. It is
clearly negative regardless.

- "Frictionless" keeps the conservative fill rules (trade-through limits, worst-of-next-tick
  stops), so it is slightly pessimistic.
- The `pre_cost` mid-to-mid P&L is NOT a clean pre-cost measure: it was positive even on the null
  market. Use frictionless runs instead.
- Direction of the individual cost items **[WF]** (survival-biased, so direction only):
  - commission (0 → 7/lot/side) and slippage (0 → 0.10) both push the Sharpe down
  - latency 0-400 ms matters little at this holding time (mean about 6 min)
  - the TP fill rule matters little

## 5. Sizing sensitivity: P(kill) and time to kill at USD 125 [SZ]

**Evidence for a human risk decision, not a change: `risk.yaml` is untouched** (in-memory copies
with only `sizing` replaced). The stitched out-of-sample strategy, after costs, on synthetic
data.

| sizing | Monte Carlo P(kill) | median days to kill | null P(kill) | null median days | as-live from 125 | untradeable floor |
|---|---|---|---|---|---|---|
| **full margin 0.90, tranches 0.6/0.25/0.15 (CURRENT)** | **1.00** | **3** | 1.00 | 18 | **killed day 3** (20 trades) | 7 USD |
| full margin 0.90, [1.0] | 1.00 | 3 | 1.00 | 18 | killed day 3 (20) | 5 |
| full margin 0.50, 0.6/0.25/0.15 | 1.00 | 4 | 1.00 | 16 | killed day 3 (23) | 13 |
| full margin 0.50, [1.0] | 1.00 | 4 | 1.00 | 18 | killed day 3 (22) | 8 |
| full margin 0.25, 0.6/0.25/0.15 | 1.00 | 5 | 1.00 | 14 | killed day 5 (81) | 27 |
| full margin 0.25, [1.0] | 1.00 | 5 | 1.00 | 17 | killed day 3 (26) | 16 |
| fixed_fractional 0.5% | — | — | — | — | **0 trades**: a 0.01 lot already risks more than 0.5% of 125 | — |
| **fixed_fractional 1%** | **0.00** | — | **1.00** | **75** | **not killed**: 671 trades, 125 → 246 | 92 |
| fixed_fractional 2% | 0.49 | (109 given a kill) | 1.00 | 21 | not killed: 920 trades, 125 → 356 | 52 |
| EXTRA: full margin 0.90, max loss per trade 10% | 1.00 | 3 | 1.00 | 14 | killed day 3 (47) | 10 |
| EXTRA: full margin 0.90, max loss per trade 5% | 1.00 | 11 | 1.00 | 13 | killed day 6 (100) | 21 |

Notes on the table:
- Monte Carlo: 10k day-block bootstrap paths over 250 trading days, locked kill thresholds.
- "Null" columns: the same sizing on the zero-drift market.
- Untradeable floor: the equity below which 0.01 lot can't be sized.

Reading:
- **Every full-margin variant dies within days.** At USD 125 the 20% max-loss-per-trade cap sets
  the size, not `margin_usage` or the tranches (see also risk findings §3.1). A few losers in a
  row reach the −40% trailing kill. Only cutting the per-trade loss cap moves the median (to 11
  days at 5%).
- **fixed_fractional 1% is the only configuration that survived as-live.** It did so only
  because the synthetic market has an edge. On the null market it still dies (median 75 trading
  days), which is the honest ceiling: sizing buys time, the edge has to come from the strategy.
- **Floors matter at USD 125.** At 1% risk the untradeable floor is 92 USD, so a 26% drawdown
  makes 0.01 lot unsizeable. At 0.5% no trade is possible at all.
- The as-live trailing kill fires on equity swings even while the account is above starting
  capital. In the current-config run it was killed at 214 after a 357 peak, from 125.
- Survival bias also affects the full-margin rows' edge-mode trade samples (§4), so their
  Monte Carlo day counts are approximate. P(kill) = 1.00 and the as-live kills are robust.

## 6. Backtest model (what "after costs" means here)

Code: `backtest/` (T1.10-T1.14, T2.6). Every choice is the conservative option and a
`config/default.yaml` `backtest.*` setting (ADR-014).

- **Spread:** the recorded bid/ask. BUY at the ask, SELL at the bid; positions are marked at the
  closing side.
- **Commission:** `SymbolSpec` max(rate x lots, minimum) per side, rounded UP to the cent.
- **Slippage:** 0.05 USD/oz on market-type fills (MARKET, STOP, SL, risk/kill closes,
  stop-out). None on limits or TP.
- **Latency:** 200 ms from the triggering tick's server time to order arrival (measured RTT
  p50/p99 189/198 ms). An order can't fill on the triggering tick.
- **Limits (entry, TP):** fill only when price trades THROUGH by at least one price step.
  All-or-nothing; no queue model.
- **SL, STOP, TP:** fill at the worst of the level, the triggering tick and the next tick, never
  on the fill tick.
- **MARKET SL/TP:** distances from the send-time quote, re-anchored on the fill (as the gateway
  does). Wrong-side SL/TP is refused locally.
- **Marketable limit on arrival:** rejected (UNVERIFIED on cTrader).
- **Margin and stop-out:** progressive leverage tiers; Smart Stop Out at 50%.
- **Risk engine:** the real `DefaultRiskEngine`, wired as live (ADR-011): `check_limits` every
  tick, `now_ns` = receive time, working orders passed, idempotent executors, trading days from
  `engine.risk.filters`.
- **Bars:** the live builder (`engine.market_data.bars`). Research rebuilds bars from bid/ask
  ticks, never from bid-only trendbars.
- **No look-ahead and determinism:** tested; the look-ahead tests are mutation-checked against
  leaky bar builders.
- **Measurement modes (research only):**
  - **edge mode:** kills, daily limit and cooldown off; every other check and sizing as
    `risk.yaml`
  - **constant size [EC]:** edge mode from USD 1M, so every trade is `max_lots` and there is no
    survival bias
  - ruin under the real limits comes from the Monte Carlo and the as-live runs

## 7. Monte Carlo model (`backtest/montecarlo.py`)

- Day-block (or iid) bootstrap of after-cost equity returns, compounded multiplicatively.
- Each trade's MAE is checked against the daily −25% (stops the day), trailing −40% and hard
  −50% barriers; the highest barrier crossed binds.
- Optional untradeable floor.
- Limitations:
  - the closed-trade peak stands in for the MTM peak (live fires earlier)
  - overlapping positions are treated as sequential
  - the bootstrap cannot invent regimes absent from the sample
  - with sizing-collapsed samples, the day counts are approximate (§5)

## 8. Gate seed source (ADR-015)

- `backtest.seed.load_gate_seed(runs_dir, strategy_id, *, allow_synthetic=False)` returns the
  newest run with `kind == "walkforward_oos"` (after-cost stitched OOS; a frictionless run
  can't be written with that kind). Trades come oldest first, on the A17 basis.
- **Synthetic runs never qualify by default.** Today nothing is seeded (this study is
  synthetic), so every signal is a shadow signal until real trades accumulate.

## 9. Observations for the lead / human

1. **The −50% hard-loss kill can never fire first** under the locked defaults: peak x 0.6 >=
   start x 0.6 > start x 0.5. Confirmed by the Monte Carlo: P(hard first) = 0.00 in every
   configuration. It is redundant as configured.
2. **The trailing kill fires on swings while the account is in profit** (§5): killed at 214
   after a 357 peak, from 125.
3. **At USD 125 the binding risk parameter is `max_loss_per_trade_pct` (20%), not
   `margin_usage`.** Any review of sizing should start there (§5).
4. **Recorded ticks are the blocker** for every final number here: spreads, the edge, the gate
   threshold and the seed.

## 10. Reproduce and provenance

    uv run python research/walkforward_study.py --days 56 --workers 14        # [WF] about 35 min
    uv run python research/sizing_study.py --study-dir research/runs/wf-momentum_v1-9f7aeed75c   # [SZ] about 12 min
    uv run python research/edge_check.py   --study-dir research/runs/wf-momentum_v1-9f7aeed75c   # [EC] about 4 min

- Outputs: `study.json`, `sizing_study.json`, `edge_check.json`, plus the standard run dirs
  `-oos_edge` (ADR-015 seed kind, synthetic, so it does not qualify), `-oos_frictionless` and
  `-oos_as_live`.
- `code_changed_during_run = true` in `study.json` is benign:
  - One process pool imported the code once at launch.
  - The only commit to `engine/` or `backtest/` during the run (c99ea27) has the same content
    as the launch-time working tree.
  - The other edits (`engine/market_data/service.py`, `engine/portfolio/session.py`) are not
    imported by the backtest (checked via `sys.modules`).
  - Its end-state `git_sha` was stale because of a per-process cache; `code_state` now queries
    git directly.
- Earlier partial evidence ([S7] 7-day smoke `wf-momentum_v1-c0c3cf03cc`) is superseded by
  this report.

### 10.1 Procedure: rerun T2.6 on RECORDED ticks (when T3.2 delivers data)

The final values in §2 come from this procedure, not from the synthetic study.

1. **Prerequisites:**
   - At least 4 weeks (about 20 trading days) of recorded ticks under `data/ticks/XAUUSD/`
     (CONTRACTS §8; the recorder's decimal128 Parquet is read directly). More is better: 6
     folds of 10 + 5 days need about 40 trading days.
   - The broker `SymbolSpec` valid for that period. The recorder archives it automatically
     (`engine/market_data/spec_archive.py`:
     `<ticks_dir>/<SYMBOL>/spec/spec-<ts_ns>.json`, written on every change). The scripts pick
     the snapshot in force at `--date-from` when `--spec` is omitted. It carries the REAL
     commission, minimum commission, leverage tiers, schedule and holidays. If the spec
     changed inside the range, the study prints a WARNING and records it in the dataset label
     in `study.json` (the same rule as the weekly report, `backtest.live_report.resolve_spec`).
     `--spec <json>` overrides the archive.
   - Spot-check the data first: no multi-hour gaps inside sessions (the recorder's
     `gaps.jsonl`), and spreads that look plausible (the `report.md` spread line from §11).
2. **Walk-forward study** (writes the `-oos_edge` run with `data_source_kind=recorded`, which
   becomes the ADR-015 gate seed):

       uv run python research/walkforward_study.py --recorded-ticks data/ticks --symbol XAUUSD \
           --date-from <first day> --date-to <last day> --workers 14   # spec from the archive

   Use `--train-days` / `--test-days` so that there are at least 4 folds. Add `--resume` after
   an interruption (the checkpoint is only reused if the code is unchanged).
3. **Sizing and constant-size edge** (same data flags, so the fingerprint check passes):

       uv run python research/sizing_study.py --study-dir research/runs/wf-momentum_v1-<fp> \
           --recorded-ticks data/ticks --date-from <..> --date-to <..>
       uv run python research/edge_check.py   --study-dir research/runs/wf-momentum_v1-<fp> \
           --recorded-ticks data/ticks --date-from <..> --date-to <..>

4. **Read and decide:**
   - `edge_check.json`: the after-cost constant-size gate Sharpe (stitched OOS) is the edge.
     Compare it with the frictionless run; is the edge cost-only?
   - The gate table: the share of trades open at 0.25 / 50.
   - `sizing_study.json`: P(kill) at USD 125 for each sizing.
   - Set `max_spread` from the recorded spread median and p75 (`study.json`
     `spread_usd_percentiles`), confirmed by the max_spread sweep in `edge_check.json`.
5. **Write up:** replace §0-§5 here with the recorded numbers, tagged [REC]. Send the
   `sharpe_threshold` / `min_trades` / `max_spread` proposal to the lead for the human gate.
   Never edit `risk.yaml`.

The synthetic null market is kept as a pipeline control in recorded mode (it uses the spec's
digits and schedule). A recorded run must still show it negative after costs.

## 11. Weekly live (demo) vs backtest report (T3.3)

    uv run python research/live_vs_backtest.py --from <Mon> --to <Fri>    # [--spec <json>]

- Reads the engine's SQLite store READ-ONLY and the recorded ticks for those UTC dates.
- Re-runs momentum_v1 (config params, real risk engine, the same costs and fill model) on the
  same ticks, starting from the live equity at the start of the week. The SymbolSpec is the
  archived snapshot in force at the start of the week; the report warns if the spec changed
  during the week.
- Writes `research/runs/live-vs-bt-momentum_v1-<from>_<to>/report.{json,md}`.
- Runs cleanly with no database, no ticks or no spec; the missing parts are reported with the
  reason.

The report covers:

| Item | What is compared |
|---|---|
| Trades | count, per-trade gate Sharpe (A17, after costs), win rate and net P&L, live vs backtest |
| Slippage | MARKET-type fills against the quote at the fill time (vs `slippage_points` 0.05), and against the decision quote (includes the latency drift); LIMIT fills against the limit price (the model assumes exactly the limit) |
| Latency | per-stage p50/p95/p99 (`signal_to_send`, `send_to_ack`, `send_to_fill`), the tick data lag, and a model-comparable estimate (p50 lag + p50 signal_to_send + p50 send_to_ack / 2) vs `latency_ms` 200 |
| Fill rate | LIMIT orders, live vs backtest |
| Spread | the recorded spread distribution. **Its median feeds the final `max_spread` proposal** |
| Divergences | live and backtest trades matched on side and open time (±5 s); each match explained (entry or exit worse or better than the model, a different exit, a size difference); unmatched trades explained from context (model order expired or rejected, live order unfilled, risk events, or a gate closed / engine down) |

Known limits:
- The backtest does not simulate the Sharpe gate, so backtest-only trades during a closed gate
  are expected.
- Positions open live at the start of the week are not reproduced.
- The live exit reason is inferred from the order's SL/TP.

Each week's summary is appended below as `### Week of <date>`. There are none yet, because
there are no recorded ticks or demo trades.
