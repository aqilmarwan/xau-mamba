# Quant findings (owner: quant-research)

Status 2026-12-07: **no answer yet to "does it make money after costs".** No recorded XAUUSD
ticks exist (the Open API app is inactive), so every run so far is on SYNTHETIC data with a TOY
strategy and only shows that the pipeline works. Results with real data come in Wave 2
(momentum_v1, walk-forward).

## 1. Sharpe statistic (mirrors risk findings A17)

The gate statistic, and the PRIMARY Sharpe in every backtest report (`sharpe_per_trade_gate`):

- `r_i = pnl_net_i / (lots_i x entry_i)`: after-cost net P&L per unit of notional (the
  contract size cancels out).
- `Sharpe = mean(r) / stdev(r)` with the sample stdev (n - 1). It is **per trade and NOT
  annualised**, over the last `window_trades` (100) trades.
- The gate is open only if n >= `min_trades` (30) and Sharpe >= `sharpe_threshold`. An
  undefined Sharpe (n < 2 or zero dispersion) means the gate is closed.
- Backtest metrics compute it with `engine.gate.sharpe_gate.per_trade_return` and
  `rolling_sharpe`, so the numbers are identical to the live gate.

Other ratios in `metrics.json`, each labelled with its own definition:
- `sharpe_per_trade_equity`: `pnl_net / equity at entry`. This is the compounding unit the
  Monte Carlo replays.
- `sharpe_daily_annualised`: daily after-cost equity returns x sqrt(252), over trading days
  in the window, including days without trades.
- `gate`: the gate replayed over the backtest's trade sequence (the share of trades taken while
  it would have been open). It assumes every trade executed, so there is no shadow feedback.

## 2. `sharpe_threshold`: preliminary statistical basis (data-driven value pending)

`1.0` per trade is far stricter than any realistic edge: it means mean = stdev, i.e. winning
about 84% of the time on symmetric payoffs. In practice it keeps every strategy in shadow mode.

A first, data-free anchor is the gate's false-open rate for a strategy with **zero** edge after
costs. These are the null quantiles of the sample per-trade Sharpe (200k simulations each):

| n trades in window | normal returns p95 / p99 | TP = 2R, SL = 1R payoff p95 / p99 |
|---|---|---|
| 30 (`min_trades`) | 0.31 / 0.45 | 0.26 / 0.39 |
| 100 (`window_trades`) | 0.17 / 0.24 | 0.16 / 0.23 |

Reading:
- With `min_trades = 30`, a zero-edge strategy clears 0.30 about 5% of the time.
- With a full 100-trade window, the same 5% false-open rate needs only about 0.17.
- The gate is re-tested after every trade, so the chance that a zero-edge strategy is ever
  open over weeks is higher than these one-shot figures.
- **Preliminary range: 0.20 to 0.30 per trade.**

The final recommendation (threshold and `min_trades`) will come from:
- walk-forward out-of-sample results on recorded ticks
- a bootstrap of the rolling-100 Sharpe under the real cost model

It needs human approval, because the gate values are in `risk.yaml`.

## 3. Backtest model (what "after costs" means here)

Code: `backtest/` (T1.10-T1.14). Every choice is the conservative option, and each one is a
setting so its sensitivity can be measured.

- **Spread:** the recorded bid/ask. BUY at the ask, SELL at the bid; positions are marked at
  the closing side.
- **Commission:** `SymbolSpec.commission_per_lot_side` (broker-sourced live, an explicit
  fixture in research), charged per side as max(rate x lots, `min_commission_per_side`) and
  rounded UP to the cent.
- **Simulator settings:** every knob comes from `config/default.yaml` `backtest.*` (ADR-014);
  there are no code defaults.
- **Slippage:** `backtest.slippage_points` (0.05 USD/oz), charged against us on market-type
  fills (MARKET, STOP entries, SL, risk/kill closes, stop-out). It is not charged on limit or
  TP fills.
- **Latency:** an order reaches the broker `latency_ms` (200) after the server timestamp of the
  tick that triggered it. This covers one full round trip; measured p50/p99 is 189/198 ms. It
  can't fill on that tick. Optional seeded jitter.
- **Limits (entries and TP):** fill only when price trades THROUGH by at least one price step;
  touching never fills. Fills are all-or-nothing: ticks have no size, so partial fills and
  queue position are not modelled.
- **SL, STOP entries, TP:** fill at the WORST of the level, the triggering tick and the next
  tick. SL/TP are never checked on the position's fill tick.
- **MARKET SL/TP:** the gateway sends distances from its send-time quote (ask for BUY, bid for
  SELL), and the broker re-anchors them on the fill price (confirmed by broker-connectivity). An
  order with SL/TP on the wrong side of that quote is refused locally and never sent, and it
  doesn't count against the fill rate.
- **Marketable limit on arrival:** rejected (UNVERIFIED on cTrader).
- **Margin:** progressive dynamic-leverage tiers (a local estimate of `ExpectedMargin`), checked
  at fill.
- **Broker Smart Stop Out at 50%:** closes the worst position at market.
- **Risk engine:** the real `DefaultRiskEngine`, wired as live (ADR-011):
  - `check_limits` runs on every tick, so it also precedes every `evaluate`
  - `now_ns` = the tick's local receive time
  - `working_orders` are passed
  - level-triggered actions are executed idempotently with order latency
  - trading days come from `engine.risk.filters.trading_day_start_ns`
- **No look-ahead:** bars come from the live builder (`engine.market_data.bars`, shared with
  live). They are emitted on the first tick at or after the bucket end, from mid prices.
- **Research data:** historical Open API trendbars are bid-only with no spread, so research
  rebuilds bars from downloaded bid/ask ticks (`engine/market_data/backfill.py`, CONTRACTS §8
  layout), never from trendbars. Tests show that perturbing future data cannot change past decisions; they were
  mutation-checked against leaky bar builders.
- **Determinism:** same data + settings + seed give identical metrics and Parquet (tested).

## 4. Monte Carlo risk of ruin (`backtest/montecarlo.py`)

- Bootstraps whole trading days (or iid trades) of after-cost equity returns, so full-margin
  compounding is reproduced multiplicatively.
- Each trade's intratrade worst excursion (MAE) is checked against barriers. Whichever barrier
  the trough reaches first binds:
  - daily −25% (stops the day)
  - trailing −40% from peak (kill)
  - hard −50% from start (kill)
- Reports:
  - P(kill) with all rules on, and for each kill rule in isolation
  - median days and trades to ruin
  - terminal-equity percentiles
- Limitations (also written into the output): the trailing peak is closed-trade equity (the live
  MTM peak fires earlier), overlapping positions are treated as sequential, and the bootstrap
  cannot produce regimes absent from the sample.

## 5. Observations for the lead / human

1. **The −50% hard-loss kill can never fire first under the locked defaults.**
   - The trailing kill fires at `peak x 0.6`, and `peak >= start`, so it always triggers at or
     before −40% from the starting capital.
   - The −25% daily limit usually binds before either within a single day.
   - The hard-loss rule is therefore redundant as configured. It is a human decision whether
     that is intended.
2. **The trailing kill can fire while the account is still above starting capital** (seen on
   synthetic data: killed at equity 168 after a 281 peak, from 125). Under full-margin
   compounding, large equity swings make this likely.
