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
| T1.4 sizing: both modes, tranches, add-on rules | risk-engine | - | OPEN |
| T1.5 checks: SL/TP required, SL feasibility, volume rules, max positions, same direction, throttle | risk-engine | - | OPEN |
| T1.6 limits: daily, cooldown, trailing DD kill, hard-loss kill | risk-engine | - | OPEN |
| T1.7 margin_guard 100% / 70% | risk-engine | - | OPEN |
| T1.8 filters: spread, daily break from schedule (DST), news, Friday, stale, disconnected | risk-engine | - | OPEN |
| T1.9 sharpe_gate | risk-engine | - | OPEN |
| T1.10 Strategy protocol base + synthetic tick generator | quant-research | - | OPEN |
| T1.11 backtest engine (same Strategy/RiskEngine code; stub risk until T1.4-T1.8) | quant-research | T1.10 | BLOCKED |
| T1.12 cost model + conservative fills + latency injection | quant-research | - | OPEN |
| T1.13 metrics + Monte Carlo risk of ruin | quant-research | - | OPEN |
| T1.14 swap in the real RiskEngine | quant-research | T1.4-T1.8 | BLOCKED |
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
IDLE

## quant-research
IDLE

## dashboard
IDLE

## qa-verifier
IDLE
