# Quant findings (owner: quant-research)

> **STATUS 2026-12-07: PARTIAL (T2.6). ALL EVIDENCE BELOW IS SYNTHETIC.**
> No recorded XAUUSD ticks exist (the Open API app is inactive). Every number is labelled with
> its data source:
> - **[S7]**: 7-day smoke study (6 trading days). Run
>   `research/runs/wf-momentum_v1-c0c3cf03cc/study.json`.
> - **[S14]**: 14-day exploratory runs.
> - **[NULL-MC]**: a data-free simulation.
>
> The full 56-day study (about 40 trading days, 6 folds) is running. Sections 2-5 will be
> replaced by its numbers. **The final values need recorded ticks**, and the gate values in
> `risk.yaml` are human-gated.

## 0. Bottom line (honest)

- **No evidence of an after-cost edge.** On synthetic data that has trend regimes built in (so
  momentum *should* work), momentum_v1 earns something before costs and roughly nothing after.
  The baseline gate-basis Sharpe is +0.15 frictionless and −0.02 after costs **[S7]**. In
  **[S14]** it was +0.23 to +0.27 before costs and +0.06 to +0.07 after, with costs taking
  80-88% of pre-cost P&L.
- **The edge only exists without costs.** No walk-forward fold was profitable out of sample
  after costs, except where a tight spread filter applied (§4).
- **Ruin at USD 125 with full-margin compounding is near-certain** in every simulation:
  - Monte Carlo P(kill) = 1.00, median 2-3 trading days **[S7]**.
  - Both as-live runs hit the −40% trailing kill within 1-2 days.
  - Even a slightly positive per-trade edge loses at the 100-270x notional-to-equity that this
    sizing implies (volatility drag).
  - This is a property of the sizing as much as of the strategy.
- **Recommendation:**
  - demo forward test only
  - keep the gate fail-closed (§2)
  - re-run this study on recorded ticks before any live decision
  - the human may want to review `margin_usage`/sizing for demo validation (a human gate; I am
    only flagging it)

## 1. Sharpe statistic (mirrors risk findings A17)

The gate statistic, and the PRIMARY Sharpe in every backtest report (`sharpe_per_trade_gate`):

- `r_i = pnl_net_i / (lots_i x entry_i)`: after-cost net P&L per unit of notional.
- `Sharpe = mean(r) / stdev(r)` with the sample stdev. It is **per trade and NOT annualised**,
  over the last `window_trades` (100).
- The gate is open only if n >= `min_trades` and Sharpe >= `sharpe_threshold`. An undefined
  Sharpe means closed.
- Computed with `engine.gate.sharpe_gate.per_trade_return` / `rolling_sharpe`, so the numbers
  are identical to the live gate.

Also reported, each with its own label:
- `sharpe_per_trade_equity`: `pnl_net / equity at entry`, the Monte Carlo unit.
- `sharpe_daily_annualised`: x sqrt(252).
- `gate`: the gate replayed over the trade sequence.

## 2. PROPOSALS (PARTIAL, SYNTHETIC: for the human; `risk.yaml` is human-gated)

| Key | Current | Proposal | Range | Confidence |
|---|---|---|---|---|
| `gate.sharpe_threshold` | 1.0 (placeholder) | **0.25** | 0.20-0.30 | Medium: the false-open statistics hold for any data; the edge side needs real ticks |
| `gate.min_trades` | 30 | **50** | 30-50 | Medium |
| `filters.max_spread` | 0.50 USD | **interim 0.30 USD; final = p50-p75 of RECORDED spreads** | 0.20-0.30 (synthetic) | Low: 6 synthetic days, and the synthetic spread level is made up |

### Evidence for `sharpe_threshold` and `min_trades`

1. **False-open rate with zero edge [NULL-MC]** (200k simulations per cell). These are the
   null quantiles of the per-trade Sharpe:

   | n trades | normal p90 / p95 / p99 | TP 1.5R, SL 1R, 40% wins p90 / p95 / p99 |
   |---|---|---|
   | 30 | 0.24 / 0.31 / 0.45 | 0.20 / 0.26 / 0.40 |
   | 50 | 0.19 / 0.24 / 0.34 | 0.16 / 0.24 / 0.32 |
   | 100 | 0.13 / 0.17 / 0.24 | 0.12 / 0.16 / 0.22 |

   - At 0.25, a zero-edge strategy opens the gate about 5% of the time once it has 50 trades,
     and about 1-2% at 100.
   - At `min_trades = 30` the same 5% needs 0.31.
   - Hence 0.25 together with `min_trades = 50`.
   - The gate is re-tested after every trade, so the chance a zero-edge strategy is EVER open is
     higher than these one-shot rates.
   - `1.0` (win about 85% of the time on symmetric payoffs) keeps everything in shadow forever.
2. **Synthetic null market (zero drift, so no edge by construction) [S7]:** after costs, the
   gate never opened at any threshold >= 0 (min_trades 30). Costs make a zero-edge strategy's
   Sharpe negative, which helps the gate.
3. **Synthetic regime market, stitched out-of-sample trades after costs [S7]** (151 trades,
   min_trades 30):

   | threshold | share of trades with the gate open | net P&L of those trades |
   |---|---|---|
   | 0.00 | 42% | −135.55 |
   | 0.10 | 15% | −71.71 |
   | 0.15 | 5% | −11.72 |
   | 0.20 | 1% | −42.27 |
   | >= 0.25 | 0% | 0 |

   No threshold made money on synthetic data. A high rolling Sharpe did not persist into the
   next trades. So on current evidence, the threshold's job is to keep false opens rare, which
   argues for the 0.25 / 50 pair, not lower.
4. **Cost of `min_trades = 50`:** the synthetic baseline trades 15-38 times a day, so 50 trades
   is about 2-4 demo days. The ADR-015 seed reaches it at startup when a qualifying recorded
   walk-forward run exists.

### Evidence for `max_spread` [S7]

- Synthetic spread percentiles (USD): p10 0.12, p50 0.19, p75 0.27, p90 0.34, p95 0.39,
  p99 0.89 (the widening at the daily break and on news).
- Sweep of the risk filter, baseline params, edge mode, after costs (gate-basis Sharpe):
  - 0.20: **+0.16** (136 trades)
  - 0.30: +0.02 (190)
  - 0.40: −0.01 (210)
  - 0.50: −0.02 (214)
  - 0.80: −0.03 (215)
  - 5.00: −0.03 (215)
- Above about 0.40 the strategy's own `max_spread_atr` filter binds first.
- Avoiding wide-spread periods is the single most effective cost control found. 0.20 (about the
  median) looked best, but on 6 days that is weak evidence.
- Proposal: an interim 0.30 (synthetic p75). The final value should be set from RECORDED spreads
  (p50-p75), confirmed by rerunning the sweep on real ticks.

## 3. Walk-forward (PARTIAL [S7]: folds of 2 train days / 1 test day; the full study uses 10 / 5)

- Grid: `mom_lookback` {4, 8} x `entry_z` {1.5, 2.0, 2.5} x `sl_atr` {1.5, 2.0, 3.0} x TP/SL
  {1.0, 1.5}, 36 sets.
- Selection: the best after-cost gate Sharpe on the train window only.
- Out-of-sample: one continuous stitched run, `backtest.walkforward.SwitchingStrategy`.

| fold | chosen params | in-sample Sharpe | out-of-sample Sharpe | baseline params OOS | best OOS in hindsight |
|---|---|---|---|---|---|
| 0 | mom 8, z 1.5, SL 1.5, TP 2.25 | +0.26 | +0.06 | +0.04 | +0.08 |
| 1 | same | +0.21 | −0.38 | −0.46 | −0.09 |
| 2 | mom 4, z 2.0, SL 3.0, TP 4.5 | −0.01 | −0.20 | −0.07 | −0.04 |
| 3 | mom 4, z 1.5, SL 1.5, TP 2.25 | −0.10 | n/a (< 2 trades) | +0.26 | +0.39 |

- In-sample Sharpe does not carry out of sample: decay of 0.2-0.6 per fold, the classic sign of
  selection noise.
- Stitched OOS:

  | run | gate Sharpe | net P&L | max DD | trades | outcome |
  |---|---|---|---|---|---|
  | edge mode, after costs | −0.12 | −117 USD | 99% | 151 | — |
  | frictionless | +0.05 | — | — | — | — |
  | as-live from 125 | — | −6.56 | — | 5 | **killed** by the trailing −40% |

## 4. Costs and sensitivity [S7]: baseline params, edge mode, gate-basis Sharpe after costs

| case | Sharpe | net P&L | note |
|---|---|---|---|
| baseline | −0.02 | −104 | costs 106% of pre-cost P&L; fill rate 49% |
| FRICTIONLESS (no spread, commission, slippage or latency) | **+0.15** | — | **the edge exists only here** |
| latency 0 / 200 / 400 ms | −0.01 / −0.02 / −0.02 | | latency barely matters at this holding time (mean hold about 6.5 min) |
| slippage 0 / 0.05 / 0.10 | −0.00 / −0.02 / −0.05 | | |
| commission 0 / 3.5 / 7 per lot per side | +0.03 / −0.02 / −0.06 | | commission alone moves it by 0.04 per 3.5 USD |
| TP at limit price (vs worst-of-next-tick) | −0.02 | | the fill rule is not what decides it |

- "Frictionless" removes spread, commission, slippage and latency, but keeps the conservative
  fill rules, so it is still slightly pessimistic.
- `pre_cost` mid-to-mid P&L at the fill ticks overstates the signal: it was +0.12 even on the
  null market. Use the frictionless run as the pre-cost comparator.

## 5. Risk of ruin at USD 125, full-margin compounding [S7]

Monte Carlo: 10k day-block bootstrap paths of the stitched-OOS edge-mode after-cost trades, the
locked kill thresholds, and a 7.4 USD untradeable floor (synthetic leverage 1:500).

| dataset | P(any kill) | P(trailing −40%) | P(hard −50% first) | median trading days to ruin | median trades | P(daily −25% hit at least once) | hard −50% alone: median days |
|---|---|---|---|---|---|---|---|
| regime OOS | **1.00** | 1.00 | 0.00 | **2** | 5 | 0.71 | 4 |
| null | **1.00** | 1.00 | 0.00 | **3** | 7 | 0.69 | 6 |

- Both as-live runs (full period, and stitched OOS) were killed by the trailing −40% within the
  first 1-2 trading days.
- Edge-mode runs (kills disabled) reached max drawdowns of 89-99%.
- With per-trade returns of this dispersion, a 40% trailing drawdown is reached within a handful
  of trades, whatever the sign of the small edge.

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
  tick, `now_ns` = receive time, working orders passed, idempotent executors, trading days
  from `engine.risk.filters`.
- **Bars:** the live builder (`engine.market_data.bars`). Research rebuilds bars from bid/ask
  ticks, never from bid-only trendbars.
- **No look-ahead and determinism:** tested; the look-ahead tests are mutation-checked against
  leaky bar builders.
- **Edge mode (measurement only):** the kill switches, daily limit and cooldown are disabled;
  every other check and the sizing are as `risk.yaml`. Ruin under the real limits comes from
  the Monte Carlo and the as-live runs.

## 7. Monte Carlo model (`backtest/montecarlo.py`)

- Day-block (or iid) bootstrap of after-cost equity returns, compounded multiplicatively.
- Each trade's MAE is checked against the daily −25% (stops the day), trailing −40% and hard
  −50% barriers; the highest barrier crossed binds.
- Limitations:
  - the closed-trade peak stands in for the MTM peak
  - overlapping positions are treated as sequential
  - the bootstrap cannot invent regimes absent from the sample

## 8. Gate seed source (ADR-015)

- `backtest.seed.load_gate_seed(runs_dir, strategy_id, *, allow_synthetic=False)` returns the
  newest run with `kind == "walkforward_oos"` (after-cost, edge-mode, stitched OOS; a
  frictionless run can't be written with this kind). Trades come oldest first, on the A17 basis.
- **Synthetic runs never qualify by default**, so today nothing is seeded and every signal is a
  shadow signal until real trades accumulate.

## 9. Observations for the lead / human

1. **The −50% hard-loss kill can never fire first under the locked defaults:** peak x 0.6 >=
   start x 0.6 > start x 0.5. The Monte Carlo confirms P(hard first) = 0.00. It is redundant as
   configured. Human decision.
2. **The trailing kill can fire while equity is still above starting capital** (seen on
   synthetic data: killed at 168 after a 281 peak, from 125).
3. **Full-margin compounding is the dominant risk** (§5). A strategy needs a large, stable
   after-cost edge to survive it, and nothing seen so far comes close.

## 10. Reproduce

    uv run python research/walkforward_study.py --days 56 --workers 14   # full study
    uv run python research/walkforward_study.py --days 7 --train-days 2 --test-days 1 \
        --min-select-trades 5 --mc-paths 300 --mc-days 50              # [S7] smoke

Outputs go to `research/runs/wf-momentum_v1-<data fingerprint>/study.json`, plus standard run
dirs `...-oos_edge` (the ADR-015 seed kind), `...-oos_frictionless` and `...-oos_as_live`.
`study.json` records the code state (git sha and a hash of uncommitted changes) at start and
end.
