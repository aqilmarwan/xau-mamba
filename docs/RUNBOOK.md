# RUNBOOK: xau-exec (demo phase)

- **Owner:** qa-verifier. **Audience:** the human operator.
- **Scope:** running the engine on the IC Markets cTrader **demo** account from this Mac.
- **Times:** UTC unless noted. The dashboard shows Asia/Kuala_Lumpur.

Every command below is marked:
- **[ran]**: executed while writing this runbook (2026-12-07), against the fake broker or temporary files.
- **[code]**: taken from the code and verified there, but it needs the real broker (Open API credentials) to run end to end.

> **Live trading is out of scope for this phase.** The `--i-approve-live` flag exists in `engine.main`, but it is **human only and never used in this phase** (CLAUDE.md hard rule, BRIEF §10 Phase 8). The engine refuses to start unless `CTRADER_ENV=demo`.

> **Current blocker (2026-12-07):** Spotware has not yet activated the Open API application, so the engine cannot connect to demo yet. Everything here that touches the broker is **[code]** until that changes.

---

## 1. Where things live

| What | Path | Notes |
|---|---|---|
| Engine state | `state/` | `KILLED` (kill flag), `engine.lock` (run lock), `equity_baseline.json` (start capital, day-start, peak), `openapi_tokens.json` (**secret**) |
| Trades, orders, risk events, latency, equity | `state/xau.sqlite` | SQLite WAL (CONTRACTS §8) |
| Recorded ticks | `data/ticks/XAUUSD/date=YYYY-MM-DD/*.parquet` | Recorded from the first demo day (BRIEF §7) |
| Bars | `data/bars/` | |
| Backtest runs (gate seed source, ADR-015) | `research/runs/<run_id>/` | `meta.json`, `metrics.json`, `trades.parquet` |
| Config | `config/default.yaml`, `config/news_calendar.yaml` | `config/risk.yaml` is **locked**: only you change it |
| Logs | stderr of the engine process | Tee it to a file yourself (see §2) |
| Dashboard | <http://127.0.0.1:8787/> | Served by the engine; `api.bind_lan: true` exposes it on the LAN |

**Never open, print, copy or share** `.env*` or `state/openapi_tokens.json`. Never commit them either.

## 2. Start and stop

**Before the first start:**
- The dashboard is built once into `dashboard/dist` (`cd dashboard && npm run build`). The engine serves it. Without the build the API still runs, but the page is missing.
- **The engine refuses to trade without a dashboard:** if the API server can't bind port 8787, the engine stops.
- Keep macOS NTP time sync on (System Settings → General → Date & Time). Use wired Ethernet if you can.

**Start** (from the repo root, in its own terminal window). `caffeinate` keeps the Mac awake (BRIEF §4.9), and `tee` keeps a log:
```sh
mkdir -p logs
caffeinate -dims uv run python -m engine.main 2>&1 | tee -a "logs/engine-$(date -u +%Y-%m-%d).log"
```
[code] for the engine run. The `caffeinate … | tee` wrapper is [ran], with `--help`.

What a normal start looks like in the log:
1. `xau-exec starting: ENV=DEMO SYMBOL=XAUUSD ROUTE=openapi`
2. Connect, then reconcile (the broker is the truth). The kill flag is enforced if present.
3. `gate <strategy> seeded with N backtest trades`, **or** a `GATE_NOT_SEEDED` alert (see §5).
4. On the first tick: `pre-flight passed; strategy loop armed (killed=False)`.

**Stop:**
- Press **Ctrl-C** in the engine's terminal. From elsewhere: `pkill -INT -f "python -m engine.main"`.
- Log line: `shutting down (positions stay at the broker with their SL/TP)`.
- Open positions keep their broker-side SL and TP.
- Stopping does **not** flatten. Use the kill switch (§3) if you want to be flat.

**Restart:** stop, then start again. On every start the engine:
- reconciles positions and orders with the broker
- reloads today's closed trades and the current loss streak from SQLite (BRIEF §5.2: a cooldown survives a restart)
- re-applies the kill flag if it exists (the engine starts killed and flattens)
- re-seeds the Sharpe gate

Only one engine can run at a time (`state/engine.lock`).

### Pre-flight results (BRIEF §11)

| Message | Meaning | What to do |
|---|---|---|
| `pre-flight failed: symbol schedule is empty …` (engine exits) | The broker returned no trading schedule | Check the symbol in cTrader; retry later; tell the lead |
| `pre-flight failed: <strategy> needs timeframe '…', not in config` (engine exits) | `config/default.yaml` `timeframes` is missing one the strategy needs | Add the timeframe (lead-owned config) |
| `clock out of sync: broker vs local X s > 2.0 s; strategy loop NOT armed (check NTP)` | Local clock is off (limit `preflight.max_clock_skew_s`) | Fix NTP, then restart. The risk loop and kill switch still run, but no strategy orders |
| `no tick received since start; strategy loop not armed` (CRITICAL `STALE_DATA`, after `preflight.first_tick_timeout_s` = 30 s) | No price feed. The market may be closed (weekend or holiday), or the subscription failed | Check the market hours. If it's open, restart |
| `unattributed at startup: position … (label=…); strategy loop NOT armed (close or cancel it in cTrader, then restart)` (CRITICAL `RECONCILE_MISMATCH`) | The startup reconcile found a position without one of our labels, or a pending order without our client id (e.g. opened by hand) | Close or cancel it in cTrader, then restart. The risk loop, protection and the kill switch keep running meanwhile |
| `pre-flight passed; strategy loop armed (killed=False)` | Ready | Nothing |
| `… armed (killed=True)` | The kill flag exists: the engine flattens and won't trade | See §3 reset |

## 3. Kill switch (BRIEF §5.2, ADR-013, ADR-018)

**What it does:**
1. Writes `state/KILLED` first (fsynced).
2. Blocks all orders and stops the strategy loop.
3. Cancels every pending order and closes every position at market, then repeats until the broker reports flat.
4. Sends a critical alert, with `kill_to_flat` latency on the dashboard.

While killed, it re-checks at least once a second and re-flattens anything that appears.

**It fires on its own on:**
- trailing drawdown of −40% from peak
- hard loss of −50% from start capital
- the risk-control watchdog: risk checks failing for more than about 3 s

The daily −25% limit and the 3-loss cooldown do **not** kill (ADR-013): the daily limit closes everything and locks entries until the next trading day; the loss streak pauses entries for 30 minutes.

**Trigger it manually (any one is enough):**

| Way | Command | |
|---|---|---|
| Dashboard | the big **KILL** button, then type `KILL` to confirm | the same path as below |
| API | `curl -X POST -H 'Content-Type: application/json' -d '{"confirm":"KILL"}' http://127.0.0.1:8787/kill` | [ran] on the mock API: `202 {"accepted":true,…}`; a wrong body gets 422 |
| CLI / flag file | `uv run python -m engine.ops.kill_switch kill --reason "why"` | [ran]: writes the flag; a running engine flattens within about 1 s |

**Check:** `uv run python -m engine.ops.kill_switch status` [ran]. It prints JSON:
```json
{"killed": true, "flag": {"reason": "manual (CLI): why", "source": "cli", "ts_ns": …}, "flag_file": ".../state/KILLED"}
```

**Reset (CLI only; there is deliberately no API reset):**
1. Stop the engine (§2).
2. Understand why it fired (§6) and decide, as the human, that trading may resume.
3. Run `uv run python -m engine.ops.kill_switch reset --i-confirm-reset` [ran]. Its outcomes:
   - without `--i-confirm-reset`: refused, exit 2
   - while an engine is running: `refusing: an engine is running. Stop it first, then reset.`, exit 3
   - otherwise: `kill flag removed …; the next engine start may trade`
4. Start the engine (§2).

The flag file is the only source of truth for "killed" (ADR-018). The `kill_state` table in SQLite is history only. Deleting the file by hand works too, but the CLI is the safe way: it refuses while the engine runs.

## 4. Connection, reconcile and protection

- **Disconnects:** the engine reconnects with backoff and jitter. Every reconnect is followed by a reconcile, and **no new order is sent until the reconcile has finished** (ADR-011). Alerts on the dashboard: `DISCONNECTED`, and connection state changes.
- **Unknown outcomes:** if an order was in flight when the link dropped, every new order is blocked until the broker's truth resolves it. The truth means a working order with our id, a position with our label (ADR-014), or the deal history (ADR-017). **It is never re-sent** (BRIEF §12). An order is declared lost only when two reconciles and the deal history show no trace of it.
- **`RECONCILE_MISMATCH`:**
  - **CRITICAL:** a position the engine can't attribute, e.g. opened by hand in cTrader. At startup this also stops the strategy loop arming (§2 pre-flight table).
  - **WARN:** an expected position vanished without a close report, or the lot sizes differ.
  - The engine adopts the broker's numbers.
  - **Action:** look in cTrader. A position you opened by hand counts towards margin and the same-direction rule. Close it in cTrader, or use the kill switch.
- **`UNPROTECTED_POSITION` (CRITICAL):** a position without SL or TP. The engine re-applies SL/TP from the original intent. If that's impossible, it closes the position at market, and no entries are made meanwhile. **Action:** confirm in cTrader that the position has SL/TP or is gone. If neither within about 10 s, kill.

## 5. Alerts and what to do

Risk events appear on the dashboard. WARN and CRITICAL ones also appear as macOS notifications, CRITICAL with a sound. So do kill-switch changes, broker link changes and rejected orders. Kinds (`RiskEventKind`):

| Alert | Severity | What the engine already did | Your action |
|---|---|---|---|
| `KILL_SWITCH` | critical | Flattened and stopped (§3) | Find the cause (§6); reset only after deciding (§3) |
| `TRAILING_DD_KILL` / `HARD_LOSS_KILL` | critical | Kill switch | Same. These are the BRIEF's account-level stops |
| `DAILY_LIMIT` | critical | Closed everything; entries locked until the next trading day (after the daily break) | Nothing required. Review the day |
| `COOLDOWN` | warn | Entries paused 30 min after 3 consecutive net losses | Nothing required |
| `MARGIN_WARN` | warn | Margin level < 100%: entries blocked | Watch it. Consider reducing exposure |
| `MARGIN_CLOSE` | critical | Margin level < 70%: closing the worst position, then the next if still low | Check cTrader. The broker's 50% stop-out must never be reached |
| `UNPROTECTED_POSITION` | critical | Re-protect or close (§4) | Verify in cTrader |
| `RECONCILE_MISMATCH` | warn/critical | Adopted the broker's truth (§4) | Investigate positions you didn't expect |
| `DISCONNECTED` | warn | No orders until reconnected and reconciled | Check the network. Repeated drops: use Ethernet |
| `STALE_DATA` | warn/critical | No new orders while prices are older than 5 s. CRITICAL if there's no tick since start (§2) or no account state from the broker | Market closed? Network? If prices are stale and the market is open for more than a few minutes, restart |
| `SPREAD_BLOCK` / `SESSION_BLOCK` / `NEWS_BLOCK` | info (SESSION_BLOCK is warn for the pre-close flatten windows) | Entries blocked (spread above max, daily break or weekend window, news blackout). Before the weekly close (and holidays, ADR-016) positions are closed `friday_flatten_minutes_before_close` (30) minutes early | Nothing. Keep `config/news_calendar.yaml` up to date |
| Rejected order (notification `order rejected: <error>`) | notification | The order is final (REJECTED); nothing is re-sent. The contract's `ORDER_REJECTED` risk-event kind is not emitted: rejections arrive as order reports and notifications | Repeated rejections: check margin, market hours and symbol limits in cTrader |
| `GATE_NOT_SEEDED` | warn | No qualifying backtest run for the strategy (ADR-015): every signal is **shadow only** (logged, never sent) | Expected until quant-research publishes a qualifying walk-forward run in `research/runs/`. Restart after it exists |

**Holidays (ADR-016):** broker holidays and early closes (e.g. 24/25/31 Dec, 1 Jan) are read from the symbol's holiday list. They are treated like the weekly close: entries blocked before them, positions flattened 30 minutes before.

## 6. Looking things up (SQLite) [ran]

These are read-only queries; the engine can keep running. Times are UTC.
```sh
# latest risk events
sqlite3 -header -column state/xau.sqlite "SELECT datetime(ts_ns/1000000000,'unixepoch') AS utc, severity, kind, substr(message,1,60) AS message FROM risk_events ORDER BY ts_ns DESC LIMIT 20;"
# latest closed trades (net of costs)
sqlite3 -header -column state/xau.sqlite "SELECT position_id, strategy_id, side, lots, entry, exit, pnl_net, datetime(closed_ts_ns/1000000000,'unixepoch') AS closed_utc FROM closed_trades ORDER BY closed_ts_ns DESC LIMIT 20;"
# latest orders
sqlite3 -header -column state/xau.sqlite "SELECT substr(client_order_id,1,8) AS coid, side, order_type, lots, sl, tp, state FROM orders ORDER BY created_ts_ns DESC LIMIT 20;"
# kill history and kill-to-flat latency
sqlite3 -header -column state/xau.sqlite "SELECT killed, reason, datetime(ts_ns/1000000000,'unixepoch') AS utc FROM kill_state;"
sqlite3 -header -column state/xau.sqlite "SELECT stage, round(ms,1) AS ms, datetime(ts_ns/1000000000,'unixepoch') AS utc FROM latency_samples WHERE stage='kill_to_flat' ORDER BY ts_ns DESC LIMIT 5;"
```
These queries ran against the database of a real engine run on the fake broker: a losing trade, a dashboard-path kill, and a restart with the engine still killed.

## 7. Incident checklist

When something looks wrong, work through this in order:

1. **Am I flat if I need to be?** If in doubt, trigger the **kill switch** (§3) first and investigate after. It's always safe: it only reduces exposure.
2. **What does the broker say?** Open cTrader: positions, their SL/TP, pending orders, margin level. The broker is the truth.
3. **What did the engine see?** Check the dashboard's alerts, the engine log (`logs/engine-*.log`), and the risk events and orders in SQLite (§6).
4. **Is the link healthy?** Look for connection status, `DISCONNECTED` or `STALE_DATA`. Try the network and cTrader's own connection.
5. **Is the engine still running?** If it crashed, positions keep their broker-side SL/TP. Fix the cause and restart (§2). The startup reconcile adopts whatever the broker has.
6. **Write it down:**
   - the time (UTC)
   - what you saw
   - what you did
   - the relevant log lines and SQLite rows
   Then send it to the team (lead) before resetting a kill switch.
7. **Reset** the kill switch only after deciding the cause is understood (§3).

**Never:**
- Edit `config/risk.yaml` as a quick fix; that's a human decision with its own process.
- Delete `state/xau.sqlite` or `state/equity_baseline.json`. The baseline holds start capital and peak equity, which the kill rules use.
- Start a second engine.
- Use `--i-approve-live`.
