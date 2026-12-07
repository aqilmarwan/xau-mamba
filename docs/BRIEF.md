# Build Brief: Automated XAUUSD Execution System on cTrader (IC Markets)

> **For the agent:** This is the full brief. Read it all before writing code.
> Your **first deliverable is a written architecture/design document and phased plan for my review**, not code.
> After I approve it, build **one phase at a time** and stop at the end of each phase so I can review.
> Anything marked **(verify)** is my best understanding: check it against the official cTrader Open API docs (help.ctrader.com/open-api) before relying on it.

---

## 1. The request

Design and then build a Python system that trades **XAUUSD only** on my **IC Markets cTrader** account through the **cTrader Open API**. It should place orders automatically from my strategy's signals. It must have strict, configurable position sizing, leverage and drawdown controls, an emergency kill switch, a backtester that uses the same strategy and risk code as live trading, and a small TypeScript dashboard I can open on localhost.

Execution should be as fast as possible **without a VPS** (runs on my Mac in Malaysia). Correctness and capital protection come first, then reliability, then latency, then features.

---

## 2. My context

| Item | Value |
|---|---|
| Broker / platform | IC Markets, cTrader, starting on **demo**, then live |
| Starting capital (live) | **USD 125** |
| Instrument | XAUUSD only |
| Style | Scalping, holding seconds to minutes, several orders per session |
| Strategy | Momentum (not final yet), so strategies must be plug-ins |
| Role of Sharpe ratio | **Gate and ranking, not the signal.** A strategy only trades while its rolling Sharpe ratio, measured **after costs**, is above a threshold |
| Order style | Mostly **limit orders with SL and TP attached**; the strategy decides each time |
| Sizing philosophy | **Full margin and compounding**: size each entry from current equity (see §5) |
| Concentration | Several positions allowed, all in **one direction** (concentrated bet, no hedging) |
| Runtime | Local **Mac**, no VPS, home internet in Malaysia |
| Language | Python for the engine; **TypeScript** for the dashboard |
| Alerts | Dashboard plus macOS notifications only |

---

## 3. Known facts and constraints (verify each)

- **Open API transport:** Protobuf over TLS on port 5035. Endpoints `demo.ctraderapi.com:5035` and `live.ctraderapi.com:5035`. Port 5036 is the JSON variant. Auth uses OAuth2 (application auth, then account auth). An Open API application must be registered with Spotware.
- **Rate limits:** about 50 requests/second for non-historical requests and 5 requests/second for historical-data requests, **per connection**. Build a client-side rate limiter.
- **Heartbeat:** send `ProtoHeartbeatEvent` if the connection would otherwise be silent for about 30 s. Send one every ~10 s.
- **Broker server location:** IC Markets' cTrader server is in **Equinix LD5, London**. Expect roughly 150–250 ms round trip from Malaysia. **Measure it; don't assume.**
- **XAUUSD contract:** on IC Markets 1 lot = 100 oz, minimum 0.01 lot, step 0.01 lot. **Read contract size, min volume, step, digits, pip position and trading schedule from the symbol details at runtime. Never hardcode them.**
- **Volume and price encoding:** Open API volumes and relative SL/TP distances are scaled integers (for example, relative SL/TP is in units of 0.00001 of price; volume is in hundredths of a unit) **(verify)**.
- **Leverage and margin:** symbol leverage is **dynamic**: the symbol has a `leverageId` resolved via `ProtoOAGetDynamicLeverageByIDReq`. Use `ProtoOAExpectedMarginReq` to get the exact margin for a proposed order before sending it.
- **Stop-out:** IC Markets cTrader uses a **50% margin level** stop-out with *Smart Stop Out*, which closes positions partially. The system must act **before** the broker does (see §5.3).
- **Reconciliation:** `ProtoOAReconcileReq` returns open positions and pending orders. **The broker's records are the source of truth**, so run it on startup and after every reconnect.
- **Order lifecycle events:** `ProtoOAExecutionEvent` covers accepted, filled, partially filled, cancelled, rejected and expired orders. `ProtoOAOrderErrorEvent` reports errors.

---

## 4. Technical decisions (already made, push back if you disagree)

1. **Python 3.12+, one asyncio event loop** (with `uvloop`) for the engine and API server.
2. **Open API client:** write a **thin asyncio-native client** over TLS: length-prefixed `ProtoMessage` frames, request/response matching by `clientMsgId`, heartbeat, reconnect, rate limiter. **Reuse the compiled protobuf message classes from Spotware's official `ctrader-open-api` package**, but **not** its Twisted networking layer.
   - *Why:* one event loop shared with FastAPI, fewer layers, full control of timing.
   - *Fallback:* if the Phase 0 spike shows this is too risky, use the official OpenApiPy client with Twisted's asyncio reactor, wrapped behind the same interface.
3. **Heavy model computation** runs outside the event loop (process pool) so it never blocks order handling.
4. **Persistence:** SQLite in WAL mode for orders, fills, positions, equity snapshots and risk events. Parquet files for recorded ticks and bars.
5. **API server:** FastAPI, with REST for state and controls and WebSocket for live pushes to the dashboard.
6. **Dashboard:** TypeScript, React + Vite, TradingView **lightweight-charts** for price and equity. Responsive so it works on my phone over the LAN. Served at `localhost`.
7. **Config:** YAML plus `pydantic-settings`. **Secrets** (client id/secret, tokens) go in `.env` or the macOS Keychain, are git-ignored, and are never logged.
8. **Time:** UTC everywhere internally. Convert only for display (Asia/Kuala_Lumpur).
9. **Mac reliability:** run under `caffeinate` so the Mac doesn't sleep. Optionally use a `launchd` agent for auto-restart. Prefer wired Ethernet. Keep NTP time sync on.

---

## 5. Risk and position sizing (most important section)

Implement everything here as **pure, fully unit-tested functions** with all limits in config. **Do not change any default without asking me.**

### 5.1 Sizing modes

**Mode A: `full_margin_compound` (my default).**
- The margin budget is recalculated from **current equity** before every entry, so position size compounds.
- `margin_budget = equity × margin_usage`, with `margin_usage` default **0.90**. Using exactly 100% tends to get rejected once commission and spread are counted, and it starts the account in margin-call territory.
- **Concentration through tranches:** the budget is split across up to `max_positions` entries in the **same direction** (default `max_positions = 3`, `tranches = [0.6, 0.25, 0.15]`). Setting `tranches = [1.0]` gives pure "all margin on one order".
  - The first entry uses tranche 1.
  - An add is allowed only if **every open position is in profit and its SL is at breakeven or better**.
  - Total margin used never exceeds `margin_budget`.
- `volume = floor_to_step(tranche_margin / expected_margin_per_min_lot) × min_lot`, using `ProtoOAExpectedMarginReq`.

**Mode B: `fixed_fractional` (available, off by default).**
- Risk `risk_per_trade_pct` of equity at the SL distance. Volume is capped by a maximum effective leverage.

**Rules for both modes:**
- **Every entry must carry an SL and a TP attached at placement**, so they sit on the broker's server. **No naked orders, ever.**
- **SL feasibility check:**
  - `loss_at_SL = SL distance × contract size × volume`, plus spread, commission and a slippage buffer. It must be ≤ `max_loss_per_trade_pct × equity`.
  - It must also be clearly inside the stop-out distance.
  - If the check fails, reduce volume. If even the minimum lot fails, **skip the trade and log why**.
- Round volume **down** to the step, and respect the minimum and maximum volume.

### 5.2 Loss limits (proposed defaults, all configurable)

| Control | Default | Action |
|---|---|---|
| Max loss per trade at SL | 20% of equity | Resize or skip the trade |
| Daily loss limit | −25% of start-of-day equity | Close everything, no new entries until the next trading day |
| Consecutive losses | 3 | 30-minute cooldown |
| Trailing drawdown from peak equity | −40% | **Kill switch** |
| Hard loss from starting capital | **−50%** (my number) | **Kill switch** |
| Max open positions | 3, same direction | Block new entries |
| Max new orders per minute | 10 | Throttle |

**Kill switch:** cancel all pending orders, close all positions at market, stop the strategy loop, write a persistent "killed" flag, send an alert. **Restarting requires a manual reset.** Triggers: any rule above, a dashboard button, a CLI command, or a flag file.

### 5.3 Margin-level guard (act before the broker's 50% stop-out)

- Margin level below 100%: no new entries, and alert me.
- Margin level below 70%: the system closes the worst position itself.
- The system must never sit and wait for the broker's 50% Smart Stop Out.

### 5.4 Market-condition filters

- **Spread guard:** no entry if the current spread is above `max_spread`.
- **Rollover / daily break:** take session times from the symbol's trading **schedule**. Block new entries from N minutes before the daily break until N minutes after, with an option to close positions first.
- **News blackout:** `news_calendar.yaml`, which I maintain (NFP, CPI, FOMC and so on). No entries within ± `news_buffer_min`, with an option to close positions first.
- **Weekend:** close all positions before the Friday close (configurable).
- **Stale data:** if no tick arrives for `stale_after_s`, place no new orders and alert me.
- **Disconnected:** place no new orders until reconciliation has completed.

### 5.5 Sharpe gate and allocator

- Track a **rolling Sharpe ratio after costs** for each strategy, from its live and demo trades and optionally from its recent backtest.
- A strategy trades only while `rolling_sharpe ≥ sharpe_threshold` **and** it has at least `min_trades` in the window. Otherwise it keeps logging signals as **shadow signals** that are not executed.
- If there are several strategies, rank them by gated Sharpe. With one direction and concentration, the top-ranked strategy owns the margin budget.

---

## 6. Architecture

```
            ┌──────────────── cTrader Open API (TLS :5035, London LD5) ───────────────┐
                    ▲ orders / cancels / reconcile          │ spots / execution events
                    │                                       ▼
┌──────────── Python engine (single asyncio loop) ────────────────────────────────────┐
│  transport: framing · clientMsgId correlation · heartbeat · reconnect · rate limit  │
│  auth: OAuth2 tokens + refresh                                                      │
│  market_data: spot stream → tick store → bar builder (e.g. 5s/15s/1m)               │
│  strategies/*: plug-ins → Signal(dir, type, limit_px, sl, tp, ttl, conf, id)        │
│  sharpe_gate: rolling after-cost Sharpe → enable/disable/rank                       │
│  risk_engine: sizing · pre-trade checks · loss limits · margin guard · filters      │
│  order_manager: order state machine · TTL · cancel/replace · idempotency            │
│  portfolio: positions · equity · margin level · reconciliation (broker = truth)     │
│  kill_switch · alerts (macOS notifications) · persistence (SQLite / Parquet)        │
│  api: FastAPI REST + WebSocket                                                      │
└─────────────────────────────────────────────────────────────────────────────────────┘
                    │ WebSocket / REST (localhost, LAN)
                    ▼
        TypeScript dashboard (React + Vite + lightweight-charts)

Backtester (offline): replays recorded ticks through the SAME strategy + risk_engine code
with a cost & latency model.
```

### 6.1 Order manager

- **State machine:** `PENDING_RISK → SENT → ACCEPTED → (PARTIALLY_FILLED) → FILLED → CLOSED`, plus `REJECTED`, `CANCELLED`, `EXPIRED`.
- **Limit orders** have a time-to-live (TTL). The system cancels them if they are unfilled after the TTL or the signal is no longer valid.
- **Idempotency:** each order has a unique client id. **Never resend after a timeout without reconciling first.**
- **Partial fills:** SL and TP must cover the filled volume.
- **Exits and the kill switch** may use market orders. Entries follow the strategy's chosen order type.

### 6.2 Latency engineering without a VPS

- One persistent connection, so there's no per-order connect or handshake.
- Precompute what each order needs (symbol specs, margin per lot) so the path from signal to order does almost no work.
- Never block the event loop. Keep strategy computation per tick in microseconds, or move it off the loop.
- **Measure and log** for every order: time from signal to send, and time from send to the broker's acknowledgement and fill. Show percentiles (p50/p95/p99) on the dashboard.
- Limit orders with attached SL/TP make the system less sensitive to the ~200 ms round trip. Document this trade-off.
- Write a short note on what a London VPS would change, for later.

---

## 7. Backtester and research

- **Event-driven replay of recorded ticks** through the **same** strategy and risk code that runs live.
- **Start recording live XAUUSD ticks (bid/ask) on day 1** of the demo. Also pull whatever history the API provides, within the 5 requests/second limit for historical data.
- **Cost model:**
  - Real recorded spread.
  - IC Markets commission (read it from my account or set it in config).
  - Slippage.
  - **Simulated latency** of ~200 ms (configurable) between signal and arrival.
  - **Conservative limit-fill rule:** a limit order counts as filled only if price trades *through* it, not just touches it.
- **Metrics:** after-cost Sharpe (state how it is annualised, or report it per trade), Sortino, max drawdown, win rate, expectancy, trades per day, average hold time, costs as a % of gross P&L, fill rate, and **time-to-ruin / risk-of-ruin under full-margin compounding**.
- **Validation:** walk-forward, out-of-sample split, and parameter sensitivity. Flag any result that only works without costs.
- **Monte Carlo** on trade sequences to estimate the probability of hitting the −50% kill switch.

---

## 8. Dashboard (TypeScript)

**Live page:**
- Equity and balance curve.
- Open positions and pending orders.
- Current spread.
- Margin level, with warnings at 100% and 70%.
- Daily P&L against the daily limit.
- Drawdown from peak against the kill-switch thresholds.
- Status of the strategy and its Sharpe gate.
- Latency percentiles.
- Connection status.
- **A big kill-switch button** (with a confirmation step).

**Backtest page:**
- Run list, equity curve, drawdown chart, metrics table.
- Side-by-side comparison of backtest vs demo/live (slippage, fill rate, after-cost Sharpe).

**Alerts:** kill switch fired, daily limit hit, margin warnings, disconnects/reconnects, rejected orders, stale data.

Responsive layout, dark mode, no login (localhost/LAN only). Bind to the LAN only if I enable it.

---

## 9. Suggested project layout

```
xau-exec/
  config/        default.yaml  risk.yaml  news_calendar.yaml
  engine/
    transport/   client.py  framing.py  ratelimit.py  heartbeat.py
    auth/        oauth.py
    market_data/ spots.py  bars.py  recorder.py
    strategies/  base.py  momentum_v1.py
    gate/        sharpe_gate.py
    risk/        sizing.py  checks.py  limits.py  margin_guard.py  filters.py
    orders/      manager.py  state.py
    portfolio/   positions.py  reconcile.py  equity.py
    ops/         kill_switch.py  alerts.py  latency.py
    storage/     db.py  parquet_store.py
    api/         server.py  ws.py
    main.py
  backtest/      engine.py  cost_model.py  fills.py  metrics.py  montecarlo.py  walkforward.py
  dashboard/     (Vite + React + TS)
  tests/         unit/  integration/  replay/
  scripts/       spike_phase0.py  run_demo.sh
  docs/          ARCHITECTURE.md  RUNBOOK.md  GO_LIVE_CHECKLIST.md
```

---

## 10. Phased build plan (stop for my review after each phase)

| Phase | Goal | Done when |
|---|---|---|
| **0. Design + spike** | Write `docs/ARCHITECTURE.md`. Register the Open API app, do OAuth, connect to **demo**, authorise the app and account, fetch XAUUSD symbol details, leverage and schedule, subscribe to spots, measure round-trip time, place and cancel a 0.01-lot **limit** order with SL/TP | The script prints symbol specs, round-trip percentiles and the full order lifecycle. Decision made between the asyncio client and the fallback (§4.2) |
| **1. Connection layer** | Robust transport: heartbeat, reconnect with backoff, token refresh, rate limiter, reconciliation on reconnect | Pull the network cable or kill Wi-Fi → reconnects automatically and state matches the broker |
| **2. Data** | Tick recorder (Parquet), bar builder, historical download | Hours of clean recorded ticks; gaps detected and logged |
| **3. Risk engine** | All of §5 as pure functions plus config | Unit tests cover edge cases: tiny equity, minimum lot exceeds the risk limit, margin rejection, tranches, every limit and filter |
| **4. Orders + kill switch** | Order manager, portfolio, kill switch, alerts; a dummy strategy to exercise the plumbing on demo | 100+ demo orders with no orphaned orders or positions; kill switch flattens everything in < 2 s (measured) |
| **5. Backtester + strategy** | §7, plus `momentum_v1` and the Sharpe gate | Walk-forward report including costs and risk of ruin |
| **6. API + dashboard** | FastAPI plus the TypeScript dashboard (§8) | All live metrics update in under 1 s; kill button works |
| **7. Demo forward test** | Run on demo for ≥ 2–4 weeks or ≥ N trades | Report comparing live vs backtest (slippage, fill rate, after-cost Sharpe); `GO_LIVE_CHECKLIST.md` passes |
| **8. Live** | Same code; switch the config to live with $125 | I explicitly approve the switch. **Never switch to live automatically** |

---

## 11. Testing requirements

- Unit tests for every sizing, risk and filter function, using property-based tests (e.g. Hypothesis) where useful.
- Replay tests: recorded ticks → identical decisions on every run (deterministic).
- Fault injection: disconnect mid-order, duplicate execution events, rejected orders, partial fills, stale data, token expiry, clock skew.
- A pre-flight check on startup: environment (demo/live) shown loudly, symbol specs loaded, reconciliation clean, kill-switch flag clear, clock in sync.

---

## 12. Hard rules: do NOT

- Hardcode symbol specifications, leverage or commission.
- Send any entry without SL **and** TP attached.
- Resend an order after a timeout without reconciling first.
- Commit or log secrets or tokens.
- Change risk defaults, or switch demo → live, without my explicit approval.
- Let the broker's 50% stop-out be the risk control the system relies on.
- Report Sharpe or any backtest metric without trading costs.

---

## 13. Questions to raise with me during Phase 0

- Gold's actual dynamic leverage tiers on my account, and what they imply for full-margin position size at USD 125.
- Measured round-trip time from my Mac, and whether it is compatible with the strategy's holding time.
- The real cost per round trip (spread plus commission) for 0.01 lot, compared with the strategy's typical target.
- Any Open API behaviour that conflicts with this brief (encodings, limits, events).
- How much tick history is available, and whether we need to record longer before backtests mean anything.

---

## 14. Your first response to me

1. `docs/ARCHITECTURE.md`: the design, covering every section above, with your proposed changes clearly marked.
2. A step-by-step plan for Phase 0 and Phase 1, with time estimates.
3. Your list of risks and open questions.

Then wait for my approval before writing engine code.
