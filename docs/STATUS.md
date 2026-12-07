# STATUS board

Each agent edits **only its own section**. Format: `STATE: task`, then bullet notes. States: `IDLE`, `IN PROGRESS`, `BLOCKED`, `DONE`.

> **ROUTE DECISION 2026-12-07 (ADR-009, human):** orders execute over the **Open API** with a trading-scope token, SL+TP attached at placement (BRIEF §5 unchanged). **FIX is NOT used for orders**; the FIX QUOTE session may supply prices only if T0.1c measures it better than Open API spots. `execution.route: openapi` (default; `fix` is refused). History: ADR-006 (hybrid FIX pivot) → findings §1 (FIX can't attach SL/TP, has no account data) → ADR-008 rejected → ADR-009.
> **Blockers (human):** Open API app not yet active (`CH_CLIENT_AUTH_FAILURE`), so no engine demo trading until it is; FIX_* keys are not in `.env.demo` (needed only for the optional QUOTE measurement).
> Task changes: T0.1c reduced (FIX login, RTT, QUOTE vs spots, `sltp-a` doc confirmation on a non-filling order; `sltp-b` CANCELLED). T1.1 = Open API transport with vendored protos (ADR-007), plus a FIX QUOTE session only if T0.1c justifies it. **qa-verifier:** the fake broker simulates the Open API (execution events, reconnect, duplicate/out-of-order events, token expiry); FIX simulation is needed only if the QUOTE session is adopted.

## Wave plan

| Wave | Goal | Parallel work | Exit criterion (checked by the lead) |
|---|---|---|---|
| **0** | Foundations | lead: CONTRACTS (frozen), `engine/contracts/`, scaffold, Makefile, `engine/bus.py` · broker-connectivity: Phase 0 spike | CONTRACTS FROZEN; `make verify` green on the scaffold; `docs/findings/connectivity.md` written |
| **1** | Build modules in isolation | broker-connectivity: transport, auth, market data · risk-engine: all of §5 · quant-research: backtester and cost model · dashboard: storage, API, live page · qa-verifier: fake broker, property tests, replay harness | Each module green on its own against the fake broker or mocks |
| **2** | Integrate | broker-connectivity: orders, portfolio, kill switch · lead plus risk-engine: `main.py` wiring · quant-research: momentum_v1 and walk-forward · dashboard: backtest page and real bus · qa-verifier: fault suite, risk and execution reviews | End-to-end on the fake broker passes; reviews have no open critical issues |
| **3** | Demo forward test | Everyone fixes their own modules; quant-research: weekly live-vs-backtest comparison; qa-verifier: runbook and go-live checklist | ≥ 2–4 weeks on demo; checklist filled in → **human decides on live** |

## Wave 1: DONE 2026-12-07 (exit met: every T1 task complete; HEAD a9113d7 passes `make verify` in a clean worktree: 729 py + 62 dashboard tests)
Commits: risk 5d7356d/d5991b9/a9113d7 · broker 90a9b49 · dashboard e62e288 · qa e2d6128 · quant 7367bbe · contracts ADR-011/012/014.

## Wave 2: DONE 2026-12-07 (exit met: 21-scenario fault suite passes end to end on the fake broker; no CRITICAL or HIGH open in docs/reviews/*, only R-5 LOW (demo evidence); HEAD 9af7d0d passes `make verify` in a clean worktree: 916 py + 85 dashboard tests)
Commits: T2.1-T2.3 broker 5f8a0a7/a5ec54c · T2.4 lead main.py · T2.5/T2.6 quant c99ea27/9af7d0d · T2.7/T2.8 dashboard · T2.9-T2.11 qa 87bd78e · ADR-015..018.
Human-gated proposals waiting (docs/findings/quant.md, SYNTHETIC): sharpe_threshold 0.25, min_trades 50, max_spread interim 0.20; sizing at USD 125 (full margin P(kill)=1.00).

## Wave 3 task board (demo forward test)

| Task | Owner | Depends on | State |
|---|---|---|---|
| T3.1 docs/RUNBOOK.md: start/stop, preflight, kill and reset, reconnect, incident steps, log and DB locations | qa-verifier | - | DONE (e37071e, C-10 row 206614c) |
| T3.2 engine on demo, 30+ min smoke session (preflight, ticks, gate status, account freshness, kill drill) | lead | human: Open API app active (trading scope), `.env.demo` CTRADER_ENV=demo + CTRADER_ACCOUNT_ID=ctidTraderAccountId, chmod 600 | BLOCKED (human) |
| T3.3 weekly live-vs-backtest report (script + doc), rerun T2.6 on recorded ticks once available | quant-research | recorded ticks (T3.2) for real numbers; build on fixtures now | DONE on fixtures (cecb631); first real report needs T3.2 ticks |
| T3.4 docs/GO_LIVE_CHECKLIST.md (demo-evidence items PENDING until T3.2+) | qa-verifier | T3.1 | DONE (f7d866a; C-10 PASS 206614c). Verdict NOT READY: demo evidence pending, G-4 sizing FAIL (human) |

Wave 3 exit: >= 2-4 weeks on demo; checklist filled in -> **human decides on live**.

## lead
IN PROGRESS: Wave 3 opened 2026-12-07 (Wave 2 exit met at 9af7d0d). T3.2 BLOCKED on the human (Open API activation, `.env.demo`).
- Wave 3 so far: SpecArchive wired (5708e51); ORDER_REJECTED risk events (7dca5d3); C-10 clean-reconcile pre-flight gate (ADR-019, 206614c). HEAD 206614c green in a clean worktree: 942 py + 85 dashboard.
- Remaining: T3.2 demo smoke session, then 2-4 weeks of demo forward testing, weekly T3.3 reports, gate seed from recorded ticks (checklist F-6), human decisions G-1..G-8.
- CONTRACTS FROZEN (ADR-010). `make verify` green. `docs/findings/connectivity.md` committed (af83e69).
- Route decided by the human: Open API execution (ADR-009). FIX for QUOTE prices only, if measured better.
- Human blockers (don't block Wave 1): Open API app activation (trading scope); `.env.demo` needs CTRADER_ENV=demo restored and CTRADER_ACCOUNT_ID fixed; FIX_* keys optional.
- Wave 1 started: all five teammates active; reviewing and committing per task.

## broker-connectivity
DONE: T2.1-T2.3 and all follow-ups committed (5f8a0a7, a5ec54c): ADR-016 holidays, ADR-017 deals_since + outage resolution (X-1), X-2 TaskSet, X-3 re-flatten while killed, X-5 exact costs from deals, symbol_spec re-fetch, stream recovery.
- Load check: 10 full-suite runs (5 rounds x 2 concurrent) = 10/10 green (915-916 passed, 0 failed). `make verify` green (916 py + 85 dashboard).
- **T2.1** `engine/orders/{state,manager}.py`:
  - Monotonic state machine (never moves backwards on duplicate or re-ordered reports).
  - Idempotent client_order_id and Signal: never resent.
  - OUTCOME_UNKNOWN blocks all submits until a reconcile resolves the order by clientOrderId or by label (ADR-014). An order is declared LOST only after 2 traceless reconciles.
  - TTL backstop cancel; positions without SL/TP are repaired from the intent or closed.
  - Idempotent RiskAction executor; `make_label`.
- **T2.2** `engine/portfolio/{portfolio,session}.py`:
  - Drift raises RECONCILE_MISMATCH: an unknown position is CRITICAL; a vanished position is WARN after a grace period.
  - UNPROTECTED_POSITION; ClosedTrade on `trade.closed`, with costs estimated from the spec.
  - Baselines are applied here (the gateway no longer owns them).
  - BrokerSession handles connect, reconcile, the event pump and reconnects for both the fake and the real gateway. `ready` = connected AND reconciled.
- **T2.3** `engine/ops/{kill_switch,alerts,latency,runlock}.py`:
  - Kill writes the flag file first, then blocks and stops trading, then loops reconcile -> cancel/close until flat. Concurrent triggers share one kill. Triggers: RiskAction(KILL) via the order manager or the bus (dashboard), the CLI, or the flag file.
  - CLI-only reset, refused while the engine holds `state/engine.lock`.
  - **Measured kill_to_flat on the fake broker (3 positions + 2 working orders): p50 11.5 ms, max 12 ms over 20 runs; test-asserted < 2 s.**
  - Notifier (osascript, non-blocking, deduped) + AlertRouter; LatencyRecorder.
- Lead/risk integration follow-ups (done, tested):
  - The kill trigger is latched: the first call blocks orders synchronously and runs a single flatten; every caller gets the same KillResult.
  - `MarketDataService` owns tick -> bus `tick`/`bar` + recorder, with lossless `on_tick`/`on_bar` listeners.
  - BrokerSession refreshes the account every 1 s even while flat; the gateway's periodic loop is removed.
  - `om.in_flight_entries()` and `om.cancel_in_flight_entries()`.
  - The kill is never reported flat while an entry is unacknowledged.
- Bug found and fixed by a mutation-checked test: a trade that opened and closed between two snapshots produced no ClosedTrade.

- **T1.1 transport** (`engine/transport/`):
  - `proto/`: Spotware protos vendored at commit a9676f2 ("100 Release", MIT), with sha256s in `VENDOR.json`. Generated `*_pb2.py/.pyi` come from `scripts/gen_openapi_proto.py generate|check|fetch` (protoc via `uv run --with grpcio-tools==1.86.0`; not a project dependency).
  - `framing.py`: big-endian length prefix, 32 MiB frame cap, unknown payloadTypes surfaced rather than treated as fatal.
  - `ratelimit.py`: **sliding-window** limiter, so no 1 s window ever exceeds 50 (or 5 for historical). A full token bucket would admit about 2N per sliding second.
  - `backoff.py`: exponential backoff with jitter.
  - `client.py`: clientMsgId correlation with timeouts; every inbound message also goes to listeners; fail-fast `NotConnected`; `RequestTimeout`/`ConnectionLost` mean the outcome is unknown and the caller must reconcile, nothing is retried; 10 s heartbeat; liveness probe (VersionReq) after 2x heartbeat of silence; reconnect supervisor running `session_init`; `FatalSessionError` stops reconnecting; `force_reconnect()`.
  - Tests: 43, against a local fake server (`tests/unit/transport/fake_server.py`, TCP and TLS with a self-signed cert from the openssl CLI).
- **T1.2 auth** (`engine/auth/`):
  - `tokens.py`: the token store is `state/openapi_tokens.json` (0600, atomic writes, git-ignored). The env seed pair is fingerprinted, so a new pair from the human wins over the store. Refresh goes through `ProtoOARefreshTokenReq`, rotates the pair and persists it before use. One refresh in flight at a time. A rejected refresh is non-retryable; a transport failure is retryable.
  - `session.py`: app auth (CH_CLIENT_AUTH_FAILURE is fatal), refresh if near expiry or invalidated, account discovery (refuses live and ambiguous accounts), account auth with one refresh-and-retry. Token-invalidated and account-disconnect events trigger a reconnect. `can_trade` comes from SCOPE_TRADE.
  - Tests: 44, including a check that no secret ever appears in logs.
- **T1.3 gateway + market data**:
  - `engine/transport/gateway.py` `OpenApiGateway` implements BrokerGateway and matches the QA fake's report conventions. LIMIT/STOP orders send absolute SL/TP plus GTD expiry; MARKET orders send relative SL/TP from the current quote. Wrong-side SL/TP, a view-only token, a bad volume step or extra price decimals are refused locally and nothing is sent. Reports are deduplicated by exec_id. AccountState is emitted after fills and every 1 s while positions are open. Reconnect reloads the spec and re-subscribes spots. `history()` returns the downloader.
  - `transport/{convert,spec,execution,history,errors}.py`: convert holds all scaling; spec handles the commission types, dynamic-leverage tiers and the schedule converted to UTC (DST-aware, split at the week wrap); errors is the public exception hierarchy (QA asked to subclass it).
  - `engine/market_data/`: `bars.py` is the single BarBuilder for live and backtest, checked against an independent naive reference on 3000 ticks (5s/15s/1m); `recorder.py` writes Parquet through the storage helper with session-aware gap detection and `gaps.jsonl`; `schedule.py`; `backfill.py` fetches day by day.
  - `engine/portfolio/baseline.py`: persisted start capital, day-start equity and peak equity, rolling on risk's `trading_day_start_ns`.
  - Tests: 32 gateway tests on a wire-level fake broker, plus convert/spec, history, bars/schedule, recorder/backfill and baseline tests.
- Still unverified on demo (findings §5): the scaling of the tier `leverage` field, whether USD_PER_LOT commission is per side, the tick-data delta sign (inferred and validated per page), and per-deal minimum commission, which SymbolSpec cannot carry.
- Earlier work: `engine/auth/credentials.py`, the spike scripts and `docs/findings/connectivity.md` (all committed).
- Blockers (human): Open API app activation with a trading scope; `.env.demo` must have CTRADER_ENV restored. No unit test depends on either.

## risk-engine
IDLE: main.py risk-wiring review closed (H-1, M-1 and the M-1 residual fixed by the lead; re-verified end to end). Waiting for the Wave 2 close.
Wave 1 DONE: T1.4-T1.9 plus follow-ups (committed 5d7356d, d5991b9, a9113d7).
- Entry point: `engine.risk.DefaultRiskEngine(config, news, spec=None, *, killed=False, kill_reason=None, recent_closed_trades=())` (RiskEngine protocol incl. ADR-011 `working_orders`). Gate: `engine.gate.SharpeGateImpl(gate_cfg)` (SharpeGate protocol).
- Since the commit:
  - `engine/gate/sharpe_gate.py`, with `tests/unit/gate/test_sharpe_gate.py`
  - spec optional, failing closed until known (`build_risk_engine` factory removed per lead: not in CONTRACTS)
  - `filters.trading_day_start_ns`
  - BRIEF §5 rule→test traceability (`tests/unit/risk/test_brief_coverage.py`)
  - `docs/findings/risk.md`
- Verified: tests/unit/{risk,gate} plus tests/property green (204 passed); `mypy --strict` and ruff clean on my paths.
- qa-verifier T1.19: 43/43 property tests pass, no failures. On their A6 note, the loss streak now carries over the trading-day boundary (`limits.merge_streak_history`), with 3 new tests; 221 tests green.
- Coordination: semantics sent to qa-verifier (the lead is moving it to a DefaultRiskEngine adapter in tests/fakes/risk_adapter.py). Five interface answers and the Sharpe definition (per-trade, per-notional, non-annualised) sent to quant-research, who will mirror it in their findings.
- ADR-014: SL-feasibility, stop-out and Mode B risk use per-side commission = max(rate × lots, min_commission_per_side), via `checks.loss_at_sl` (a function of lots; it replaces `loss_per_lot`). 5 new tests plus the minimum randomized in the property tests. `make verify` green (729 Python + 62 dashboard tests).
- Decided (ADR-013): A3 (kill triggers = the kill-rule rows plus manual) and A11 (friday_flatten 0 = off). Still open [human]: placeholder sharpe_threshold/max_spread.

## quant-research
DONE: T3.3 weekly live-vs-backtest report (`backtest/live_compare.py`, `backtest/live_report.py`, wrapper `research/live_vs_backtest.py`; quant.md §11), tested on fixtures written with the real storage writers; runs cleanly on an empty/missing DB. Recorded-data mode for the T2.6 scripts plus the rerun procedure (quant.md §10.1). Waiting for recorded ticks (T3.2) and a SymbolSpec snapshot (requested from broker-connectivity). (T2.5/T2.6 DONE 9af7d0d; T1.10-T1.14 DONE.)
- T1.10: `engine/strategies/base.py` (`BaseStrategy`, `LookAheadError`, `build_signal`) and `backtest/synthetic.py` (SYNTHETIC regime-switching ticks with daily-break and news spread widening).
- T1.11/T1.14: `backtest/engine.py` + `broker_sim.py` now drive the real `engine.risk.DefaultRiskEngine` per ADR-011:
  - `check_limits` on every tick, so it also precedes any `evaluate`
  - `now_ns` = tick receive time; `working_orders` passed
  - level-triggered actions executed idempotently with order latency
  - trading days from `engine.risk.filters.trading_day_start_ns`
  The stub (`backtest/stub_risk.py`) and my own calendar are deleted. About 100k ticks/s.
- T1.12: `cost_model.py` and `fills.py`.
  - Conservative fills: limits and TP fill only when price trades through; SL, STOP and TP fill at the worst of the level, the triggering tick and the next tick.
  - Latency 200 ms from config; commission from SymbolSpec, rounded up; slippage on market-type fills; margin tiers; Smart Stop Out at 50%.
- T1.13: `metrics.py`, `montecarlo.py`, `output.py`.
  - PRIMARY Sharpe = the gate's statistic (A17), computed with `engine.gate.sharpe_gate` functions. It is per trade and not annualised.
  - A `gate` replay block is added when `RiskConfig.gate` is given.
  - Monte Carlo reports P(each kill), median days and trades to ruin, and terminal-equity percentiles.
- Verified: `make verify` green (598 py tests). 99 tests in `tests/unit/{backtest,strategies}`:
  - hand-calculated costs, fills and P&L
  - determinism
  - no-look-ahead (mutation-checked)
  - real-risk wiring: no fail-closed wiring rejections on a synthetic run, and a hand-calculated daily-limit lock released at the next trading day
- Preliminary `sharpe_threshold` basis: from the zero-edge null distribution, 0.20-0.30 per trade (the 1.0 placeholder keeps everything in shadow). The final value comes from walk-forward on real ticks in Wave 2.
- Open items:
  - Bars: the backtest now uses the live `engine.market_data.bars.BarBuilder` (one implementation, BRIEF §7); look-ahead tests are mutation-checked against it. `backtest/bars.py` is deleted.
  - ADR-014 applied: every simulator knob comes from `config/default.yaml` (`BacktestSettings.from_config`, no code defaults; a test pins the YAML defaults to the earlier values), and `SymbolSpec.min_commission_per_side` is applied per side as max(rate x lots, minimum), rounded up (hand-calculated tests).
  - Unverified cTrader behaviours: marketable limit on arrival, relative SL/TP on market orders.
  - Hard-loss kill redundancy (quant.md §5).

## dashboard
DONE: T1.15 storage, T1.16 API + mock_source, T1.17 live page (Wave 1)
- Storage (`engine/storage/`): SQLite WAL, numbered migrations, one writer thread + one reader thread (never blocks the loop), Decimals as TEXT, `exec_id` de-dup, Parquet helper for ticks (`date=YYYY-MM-DD`) and bars (`tf=<tf>/date=...`) with decimal128 prices.
- API (`engine/api/`): REST per CONTRACTS §7 plus additive `GET /limits` (thresholds from locked config). `POST /kill` needs `{"confirm":"KILL"}` (422 otherwise), publishes `RiskAction(KILL)` on the bus, idempotent once `kill.killed`. No reset endpoint. WS `/ws` (envelope per CONTRACTS, tick and account coalesced to `api.ws_tick_hz`, same-origin check, slow clients cut off). Bind 127.0.0.1 unless `api.bind_lan` (`resolve_bind`). `python -m engine.api --mock` serves the scripted session plus `dashboard/dist`.
- Dashboard (`dashboard/`): Vite + React + TS + lightweight-charts. Types generated: `npm run gen:types` (pydantic -> OpenAPI incl. WS schemas -> openapi-typescript); `tests/unit/api/test_schema_sync.py` fails if `dashboard/openapi.json` is stale. Live page has every BRIEF §8 widget, typed-KILL dialog, no reset control, alerts (Notification API + in-page toasts), reconnecting WS with snapshot-then-replay and stale banner. Checked at 390 px and 1280 px.
- Verified: `uv run pytest tests/unit/api tests/unit/storage` (48 + schema sync), `make dash-check` (51 Vitest tests, tsc clean), ruff and mypy clean on my files. `make verify` currently fails ONLY in other agents' files (transport lint/mypy/tests, backtest test lint, scripts/gen_openapi_proto.py).
- Open items for the lead: (1) `websockets` is NOT installed, so uvicorn cannot serve /ws (add to pyproject); (2) there is no bus topic for `ClosedTrade`, so `/trades` stays empty until one exists (proposal: additive `trade.closed` topic; recorder already has `Database.add_closed_trade`); (3) `GET /limits` is an additive endpoint not in §7; (4) TypeScript pinned to ~5.9 because openapi-typescript needs the TS 5 JS API.

## qa-verifier
DONE: T3.1 RUNBOOK, T3.4 GO_LIVE_CHECKLIST (Wave 3). Waiting for demo access (Open API activation) to fill section F; qa never approves live, the human decides
- T3.4 DONE: docs/GO_LIVE_CHECKLIST.md: A hard rules 7 PASS; B risk 21 PASS (offline); C testing/pre-flight 10 PASS (C-10 reconciliation-clean now gated by the lead's main.py; E2E test_c10_unattributed_position_at_startup_blocks_arming; kill test seeds an own-labelled position); D connectivity 9 offline PASS / 5 demo PENDING; E phases 2 PASS / 6 PENDING; F demo evidence 9 PENDING (incl. kill drill, R-5, gate seed on recorded ticks, live-vs-backtest); G human 1 FAIL (G-4 synthetic P(kill)=1.00 at USD 125) / 7 PENDING. Every cited test id verified to exist. Verdict: NOT READY FOR LIVE.
- T3.1 DONE: docs/RUNBOOK.md (start/stop with caffeinate+tee, pre-flight table, kill switch trigger/status/reset, reconnect/reconcile/protection, alert table for every RiskEventKind incl. GATE_NOT_SEEDED and holidays, SQLite lookups, incident checklist). Every command marked [ran] (executed 2026-12-07: kill-switch CLI incl. both refusals, mock API /kill 202/422, SQLite queries on a real engine DB from a fake-broker drill, caffeinate wrapper) or [code] (needs Open API credentials).
- T2.11 DONE: `docs/reviews/execution_review.md` (T2.1-T2.3 working tree on 0418ada): 0 critical, 0 high, 1 medium (X-1 trade opened+closed during an outage declared LOST, no trade.closed: lead contract deal history + broker-connectivity), 3 low (X-2 untracked tasks, X-3 kill never re-flattens, X-4 two kill-state sources: lead main.py), 1 info. Failing tests in `tests/integration/test_execution_review.py`. Fake: MARKET SL/TP now relative to the actual fill (as on the wire).
- Responses: X-2, X-3 FIXED and verified (X-3 marker removed); X-4 → ADR-018 (flag file only, lead main.py); X-1 → ADR-017 (`BrokerGateway.deals_since`): FakeBroker implements it (`test_deals_since_reports_a_trade_made_while_disconnected`); X-1 test stays xfail until broker-connectivity's resolution path lands.
- T2.9 harness updated to the ACCEPTED seam (gate_seed mapping, SilentStrategy for the id, GATE recorded); added ADR-015 (no seed → shadow + alert; seed → executes) and ADR-016 (holiday close → block + flatten) cases: 17 scenarios, xfail until main.py.
- T2.9: `tests/fault/harness.py` (the one place that drives `engine.main.build_engine`, seam proposed to lead; sim clock = fake broker clock, Wed 12:00 UTC) + `tests/fault/test_fault_injection.py`: disconnect before/after the broker (no duplicate, label attribution), duplicate/out-of-order reports, stale data, daily limit, kill <2 s + flag survives restart, kill via flag file, clock skew small/large (pre-flight), rate-limit pressure, throttle burst, restart mid-loss-streak, unprotected position at startup. Harness mechanics smoke-tested against a stub engine.
- T2.10 DONE: `docs/reviews/risk_review.md` at 79d903e (R-1, R-2, R-6 since FIXED by risk-engine and verified; R-3/R-5 accepted, blocked; R-4 open with lead): 0 critical, 1 high (R-4 gate bootstrap, lead), 3 medium (R-1 partial-fill entry, R-2 daily-lock re-latch: risk-engine, failing tests in `tests/integration/test_risk_review.py`; R-3 holidays: lead contract), 2 low. Fake broker: one ClosedTrade per fully closed position (ADR-012).
Wave 1 DONE (committed e2d6128): T1.18 fake broker, T1.19 risk + Sharpe gate property tests, T1.20 replay harness. ADR-014 applied to the fake (Position.label, min commission per side) and to the property loss oracle; `make verify` green (730 passed)
- T1.18 `tests/fakes/fake_broker.py`: deterministic in-process Open API `BrokerGateway` (sim clock, seeded). Per-order `OrderScript`: fills/partials, slippage, rejects (execution event, order error keyed by clientMsgId, uncorrelated = silence), ack/fill delays, duplicates, reorder, positions without SL/TP, disconnect before/after the broker. Plus token expiry, rate limit, leverage/balance changes, broker SL/TP triggers, 50% Smart Stop Out (partial), expiry, clock skew, `tick_at` replay. `broker.violations` flags resend-without-reconcile, orders before reconcile, duplicate client ids; `broker.stop_outs` records stop-outs. Helpers: `tests/fakes/{specs,ticks,factories,risk_adapter}.py`. 51 self-tests.
- T1.19 `tests/property/test_risk_invariants.py` (39, incl. the cross-day loss streak after risk-engine's A6 fix) + `test_sharpe_gate_invariants.py` (7), written from BRIEF §5 before reading engine/risk. Run against `DefaultRiskEngine(risk, news, spec)` and `SharpeGateImpl` (ADR-011 wiring); **all pass, no xfail left, no risk findings**. Negative tests are differential (the same case without the fault must be approved), so a fail-closed engine can't pass them vacuously; cooldown/daily-lock tests use fresh timestamps and have positive controls. Validated against a scratch reference: 14/14 risk mutants and 3/3 gate mutants caught. `HYPOTHESIS_EXPLORE=1` for random search (clean).
- T1.20 `tests/replay/`: harness (ticks → strategy → check_limits/evaluate per ADR-011 → orders → fake broker) with canonical-JSON digest. Identical across runs, across processes with different PYTHONHASHSEED, and Parquet (decimal128) vs in-memory; stub and real risk engines. In-test `TickMomentum` until quant-research strategies exist.
- Fake broker errors now subclass `engine/transport/errors.py` (NotConnected / ConnectionLost / OpenApiError / TradingNotPermitted), per broker-connectivity; like the real gateway, `place()` refuses bad volume, wrong-side SL/TP and excess price decimals locally (`local_validation=False` to reach the broker-side rejection events); its gateway matches the fake's report conventions. Contract gaps 1-4 closed by ADR-014.
- Wave 2 plan: fault case "restart mid loss-streak across the day boundary" must drive the real startup path (main.py loading closed trades from storage into `DefaultRiskEngine(..., recent_closed_trades=...)`, risk-engine hook). Expected to fail until the lead wires it.
- T2.9 un-xfail: 5 first-run failures were all on the QA side and fixed: decision correlation by publish order; kill-test seed SL at breakeven (add-on rule); skew test ignores the startup STALE_DATA; FakeBroker.connect() after close() opens a fresh session on the same account (engine restart). Fault + integration suites: 5/5 green under CPU load (22 passed, ~71 s each). `make verify` green: 910 passed, 0 xfailed. X-1 FIXED by broker-connectivity (deal history), marker removed. Observation sent to lead: a STALE_DATA alert fires on every startup before the first tick (alert noise).
