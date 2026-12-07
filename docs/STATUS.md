# STATUS board

Each agent edits **only its own section**. Format: `STATE: task`, then bullet notes. States: `IDLE`, `IN PROGRESS`, `BLOCKED`, `DONE`.

> **PIVOT 2026-12-07 (ADR-006): hybrid gateway.** Open API is READ-ONLY (spec, leverage, commission, schedule, spots, account state, ExpectedMargin, history). **All order actions go over cTrader FIX 4.4 (SSL, TRADE session; QUOTE session only if measured better).** `execution.route: fix | openapi`, default `fix`. FIX credentials are `FIX_*` keys in `.env.demo`, loaded by code at runtime only.
> Task changes: T0.1b CANCELLED. **T0.1c FIX spike = priority.** T1.1 covers both transports (Open API read-only client + FIX session layer). T2.1 executes via FIX (`ClOrdID = client_order_id`, never resend without reconcile). **qa-verifier:** T1.18 fake broker must also simulate FIX (sequence gaps, ResendRequest, session drop, delayed ExecutionReports, separate SL/TP orders); T2.9 gains FIX fault cases. If FIX can't attach SL/TP at placement, T2.1 is blocked on a human-approved protection procedure.

## Wave plan

| Wave | Goal | Parallel work | Exit criterion (checked by the lead) |
|---|---|---|---|
| **0** | Foundations | lead: CONTRACTS (frozen), `engine/contracts/`, scaffold, Makefile, `engine/bus.py` · broker-connectivity: Phase 0 spike | CONTRACTS FROZEN; `make verify` green on the scaffold; `docs/findings/connectivity.md` written |
| **1** | Build modules in isolation | broker-connectivity: transport, auth, market data · risk-engine: all of §5 · quant-research: backtester and cost model · dashboard: storage, API, live page · qa-verifier: fake broker, property tests, replay harness | Each module green on its own against the fake broker or mocks |
| **2** | Integrate | broker-connectivity: orders, portfolio, kill switch · lead plus risk-engine: `main.py` wiring · quant-research: momentum_v1 and walk-forward · dashboard: backtest page and real bus · qa-verifier: fault suite, risk and execution reviews | End-to-end on the fake broker passes; reviews have no open critical issues |
| **3** | Demo forward test | Everyone fixes their own modules; quant-research: weekly live-vs-backtest comparison; qa-verifier: runbook and go-live checklist | ≥ 2–4 weeks on demo; checklist filled in → **human decides on live** |

## lead
BLOCKED: Wave 0 exit, waiting on the HUMAN
- (1) FIX_* keys missing from .env.demo, so T0.1c can't run. (2) Open API app not active (CH_CLIENT_AUTH_FAILURE "OA client is not in active state"), so T0.1a can't run: no spec/leverage/commission/account state.
- Decision needed from the human: wait for Spotware activation vs a human-entered interim symbol spec.
- Pivot applied (ADR-006).
- DONE T0.3 scaffold (pyproject + uv.lock, package layout, ruff/mypy strict/pytest with `demo` marker).
- DONE T0.4 contracts in `engine/contracts/` (DRAFT, mirrors docs/CONTRACTS.md; JSON round-trip tests).
- DONE T0.5 `engine/bus.py` + `config/default.yaml` + `engine/config.py` (risk.yaml loaded read-only).
- DONE T0.6 `make verify` green: 88 tests. Commit 3e49c6d.
- Next: apply connectivity findings → freeze CONTRACTS (ADR) → Wave 0 report.

## broker-connectivity
BLOCKED: T0.1c FIX spike + T0.1a Open API spike (credentials / app activation; lead notified)
- `.env.demo` has no `FIX_*` keys. Expected: FIX_HOST, FIX_QUOTE_PORT, FIX_TRADE_PORT, FIX_SENDER_COMP_ID, FIX_USERNAME, FIX_PASSWORD (+ optional FIX_TARGET_COMP_ID, FIX_{QUOTE,TRADE}_SENDER_SUB_ID). `CTRADER_ACCOUNT_ID` is not an integer (must be ctidTraderAccountId).
- Open API app auth fails on demo: `CH_CLIENT_AUTH_FAILURE: OA client is not in active state` -> no account-level reads until Spotware activates the app.
- Measured without auth: Open API RTT p50 189 / p95 195 / p99 198 ms (n=300, ProtoOAVersionReq). Unauthorised sockets are closed after 30 s.
- Docs finding: cTrader FIX NewOrderSingle has NO SL/TP tags (1000-1006 only on ExecutionReport/PositionReport). Demo test pending FIX creds.
- Ready to run: `scripts/spike_fix.py`, `scripts/spike_openapi.py`. Added `engine/auth/credentials.py`, `engine/transport/openapi_pb.py` (+ unit tests).
- Draft: `docs/findings/connectivity.md`.

## risk-engine
IDLE

## quant-research
IDLE

## dashboard
IDLE

## qa-verifier
IDLE
