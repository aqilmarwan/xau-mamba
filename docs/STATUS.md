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
IN PROGRESS: Wave 0
- Pivot applied (ADR-006). Kit committed (bb5879f).
- T0.1c FIX spike → broker-connectivity (priority), then T0.1a read-only Open API spike, then T0.2 findings.
- Lead doing T0.3 scaffold, T0.4 contracts, T0.5 bus + config loader, T0.6 make verify.

## broker-connectivity
IDLE

## risk-engine
IDLE

## quant-research
IDLE

## dashboard
IDLE

## qa-verifier
IDLE
