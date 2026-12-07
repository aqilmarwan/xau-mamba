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

## lead
DONE: Wave 0 (exit criteria met 2026-12-07)
- CONTRACTS FROZEN (ADR-010). `make verify` green. `docs/findings/connectivity.md` committed (af83e69).
- Route decided by the human: Open API execution (ADR-009). FIX for QUOTE prices only, if measured better.
- Human blockers (don't block Wave 1): Open API app activation (trading scope); `.env.demo` needs CTRADER_ENV=demo restored and CTRADER_ACCOUNT_ID fixed; FIX_* keys optional.
- Next: Wave 1.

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
