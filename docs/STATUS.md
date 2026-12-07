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

## Wave 1 task board (lead maintains; owners self-claim unblocked tasks in their lane)

| Task | Owner | Depends on | State |
|---|---|---|---|
| T1.1 Open API transport: vendored protos (ADR-007), framing, clientMsgId correlation, 10 s heartbeat, reconnect with backoff+jitter, rate limiters 50/s and 5/s. FIX QUOTE session only if T0.1c later justifies it | broker-connectivity | - | OPEN |
| T1.2 auth: token storage and refresh (secrets never logged) | broker-connectivity | - | OPEN |
| T1.3 BrokerGateway (Open API) + market_data: ticks, bar builder, Parquet recorder with gap detection, historical downloader | broker-connectivity | T1.1, T1.2 | BLOCKED |
| T1.4 sizing: both modes, tranches, add-on rules | risk-engine | - | DONE 5d7356d |
| T1.5 checks: SL/TP required, SL feasibility, volume rules, max positions, same direction, throttle | risk-engine | - | DONE 5d7356d |
| T1.6 limits: daily, cooldown, trailing DD kill, hard-loss kill | risk-engine | - | DONE 5d7356d |
| T1.7 margin_guard 100% / 70% | risk-engine | - | DONE 5d7356d |
| T1.8 filters: spread, daily break from schedule (DST), news, Friday, stale, disconnected | risk-engine | - | DONE 5d7356d |
| T1.9 sharpe_gate | risk-engine | - | OPEN |
| T1.10 Strategy protocol base + synthetic tick generator | quant-research | - | OPEN |
| T1.11 backtest engine (same Strategy/RiskEngine code; stub risk until T1.4-T1.8) | quant-research | T1.10 | BLOCKED |
| T1.12 cost model + conservative fills + latency injection | quant-research | - | OPEN |
| T1.13 metrics + Monte Carlo risk of ruin | quant-research | - | OPEN |
| T1.14 swap in the real RiskEngine | quant-research | T1.4-T1.8 | OPEN |
| T1.15 storage: SQLite WAL schema per CONTRACTS §8, migrations, Parquet helper | dashboard | - | OPEN |
| T1.16 FastAPI REST + WebSocket per CONTRACTS §7 with mock_source | dashboard | T1.15 | BLOCKED |
| T1.17 TypeScript live page (all BRIEF §8 widgets, kill button with typed confirmation, NO reset), generated TS types | dashboard | T1.16 | BLOCKED |
| T1.18 tests/fakes/fake_broker.py (scripted Open API scenarios) | qa-verifier | - | OPEN |
| T1.19 property tests for risk invariants from BRIEF §5 only (xfail(strict=True) until the code exists) | qa-verifier | - | OPEN |
| T1.20 replay harness + determinism test | qa-verifier | T1.18 | BLOCKED |

Wave 1 exit: every T1 task complete and green, each module passes against the fake broker or mocks.

## lead
IN PROGRESS: Wave 1 (Wave 0 exit met 2026-12-07)
- CONTRACTS FROZEN (ADR-010). `make verify` green. `docs/findings/connectivity.md` committed (af83e69).
- Route decided by the human: Open API execution (ADR-009). FIX for QUOTE prices only, if measured better.
- Human blockers (don't block Wave 1): Open API app activation (trading scope); `.env.demo` needs CTRADER_ENV=demo restored and CTRADER_ACCOUNT_ID fixed; FIX_* keys optional.
- Wave 1 started: all five teammates active; reviewing and committing per task.

## broker-connectivity
IDLE (T0.2 written; T0.1a/T0.1c demo runs BLOCKED on credentials and Open API app activation, lead notified)
- T0.2: `docs/findings/connectivity.md` written. Demo-dependent parts are marked PENDING. §10 covers what FIX alone can and cannot provide (human decision input). §1 gives the SL/TP answer (docs: not attachable on FIX NewOrderSingle; demo confirmation pending).
- Blockers: the last load failed with `missing key CTRADER_ENV` (after the 15:52 edit) and `missing key FIX_HOST`. The Open API app is inactive (`CH_CLIENT_AUTH_FAILURE`).
- Verified on demo: Open API framing and `clientMsgId` correlation, ProtoOAVersionReq (v102) before auth, RTT p50/p95/p99 189/195/198 ms (n=300), unauthorised sockets dropped after 30 s.
- Spike scripts ready to run: `scripts/spike_fix.py` (ADR-009 scope: rtt, quote, sltp-a on a non-filling order, status; `sltp-b`/`ack` removed) and `scripts/spike_openapi.py`. Both refuse unless CTRADER_ENV=demo.
- Findings updated for ADR-009: §1 decision, §6 Open API exec_id dedupe rule (deal.dealId for fills), §9 Open API for everything and FIX QUOTE optional.
- Written ahead of Wave 1, for the lead to review when Wave 1 opens (left as is):
  - `engine/auth/credentials.py`: runtime loader, SecretStr, demo guards, `require_demo_env`
  - `engine/transport/openapi_pb.py`: `_pb2` import shim, no Twisted
  - `tests/unit/auth/test_credentials.py`, `tests/unit/transport/test_openapi_pb.py`
- `make verify` green (111 passed).

## risk-engine
IN PROGRESS: T1.4-T1.9 (sizing, checks, limits, margin_guard, filters, sharpe_gate)

## quant-research
IN PROGRESS: T1.10-T1.13 (strategy base + synthetic ticks, backtest engine with stub risk, cost/fill/latency model, metrics + Monte Carlo). T1.14 blocked on T1.4-T1.8.

## dashboard
DONE: T1.15 storage, T1.16 API + mock_source, T1.17 live page (Wave 1)
- Storage (`engine/storage/`): SQLite WAL, numbered migrations, one writer thread + one reader thread (never blocks the loop), Decimals as TEXT, `exec_id` de-dup, Parquet helper for ticks (`date=YYYY-MM-DD`) and bars (`tf=<tf>/date=...`) with decimal128 prices.
- API (`engine/api/`): REST per CONTRACTS §7 plus additive `GET /limits` (thresholds from locked config). `POST /kill` needs `{"confirm":"KILL"}` (422 otherwise), publishes `RiskAction(KILL)` on the bus, idempotent once `kill.killed`. No reset endpoint. WS `/ws` (envelope per CONTRACTS, tick and account coalesced to `api.ws_tick_hz`, same-origin check, slow clients cut off). Bind 127.0.0.1 unless `api.bind_lan` (`resolve_bind`). `python -m engine.api --mock` serves the scripted session plus `dashboard/dist`.
- Dashboard (`dashboard/`): Vite + React + TS + lightweight-charts. Types generated: `npm run gen:types` (pydantic -> OpenAPI incl. WS schemas -> openapi-typescript); `tests/unit/api/test_schema_sync.py` fails if `dashboard/openapi.json` is stale. Live page has every BRIEF §8 widget, typed-KILL dialog, no reset control, alerts (Notification API + in-page toasts), reconnecting WS with snapshot-then-replay and stale banner. Checked at 390 px and 1280 px.
- Verified: `uv run pytest tests/unit/api tests/unit/storage` (48 + schema sync), `make dash-check` (51 Vitest tests, tsc clean), ruff and mypy clean on my files. `make verify` currently fails ONLY in other agents' files (transport lint/mypy/tests, backtest test lint, scripts/gen_openapi_proto.py).
- Open items for the lead: (1) `websockets` is NOT installed, so uvicorn cannot serve /ws (add to pyproject); (2) there is no bus topic for `ClosedTrade`, so `/trades` stays empty until one exists (proposal: additive `trade.closed` topic; recorder already has `Database.add_closed_trade`); (3) `GET /limits` is an additive endpoint not in §7; (4) TypeScript pinned to ~5.9 because openapi-typescript needs the TS 5 JS API.

## qa-verifier
IN PROGRESS: T1.18 fake broker, T1.19 risk property tests, T1.20 replay harness
