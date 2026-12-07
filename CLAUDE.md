# xau-exec: shared context for every agent

Automated XAUUSD execution system on IC Markets cTrader (Open API), Python engine plus a TypeScript dashboard.
Every agent on this team (lead and teammates) loads this file. Teammates do **not** see the lead's conversation, so everything shared lives in files.

## Sources of truth (read before coding)

| File | What it is | Who edits |
|---|---|---|
| `docs/BRIEF.md` | Full requirements. §5 (risk) and §12 (hard rules) are binding | Nobody (human only) |
| `docs/CONTRACTS.md` | Shared types, interfaces, events, DB schema, API/WS schema | **lead only** |
| `docs/DECISIONS.md` | Architecture decision log (ADRs) | **lead only** |
| `docs/STATUS.md` | Per-agent status board | each agent edits **only its own section** |
| `config/risk.yaml` | Risk defaults from BRIEF §5. **Locked** | Nobody (human only) |

BRIEF §14 ("wait for my approval") is replaced by the team workflow below. Approval happens automatically through verification, except at the human gates.

## Team and file ownership

Edit **only** files you own. If you need a change in someone else's files, `SendMessage` the owner. If it's a contract change, message the lead.

| Agent | Owns |
|---|---|
| **lead** (main session) | `docs/CONTRACTS.md`, `docs/DECISIONS.md`, `docs/ARCHITECTURE.md`, `engine/contracts/`, `engine/bus.py`, `engine/config.py`, `engine/main.py`, `tests/unit/{contracts,core}/`, `tests/conftest.py`, `config/` (except `risk.yaml`), `pyproject.toml`, `Makefile`, root files, all git commits |
| **broker-connectivity** | `engine/transport/`, `engine/auth/`, `engine/market_data/`, `engine/orders/`, `engine/portfolio/`, `engine/ops/`, `scripts/`, `tests/unit/{transport,auth,market_data,orders,portfolio,ops}/`, `docs/findings/connectivity.md` |
| **risk-engine** | `engine/risk/`, `engine/gate/`, `tests/unit/{risk,gate}/`, `docs/findings/risk.md` |
| **quant-research** | `engine/strategies/`, `backtest/`, `research/`, `tests/unit/{strategies,backtest}/`, `docs/findings/quant.md` |
| **dashboard** | `engine/api/`, `engine/storage/`, `dashboard/`, `tests/unit/{api,storage}/` |
| **qa-verifier** | `tests/integration/`, `tests/replay/`, `tests/fault/`, `tests/property/`, `tests/fakes/`, `docs/reviews/`, `docs/GO_LIVE_CHECKLIST.md`, `docs/RUNBOOK.md` |

## Engineering conventions

- Python 3.12, `uv` for env and deps, `ruff` (lint and format), `mypy --strict` on `engine/` and `backtest/`, `pytest` (+ `hypothesis`, `pytest-asyncio`).
- A single asyncio event loop (`uvloop`). Never block it. CPU-heavy work goes to a process pool.
- **Units:** money and prices are `Decimal` inside the engine. Lots are `Decimal`. Timestamps are `int` UTC nanoseconds. Conversion to and from Open API scaled integers happens **only** in `engine/transport/`.
- All tunables come from `config/*.yaml` via pydantic-settings. Never hardcode symbol specs, leverage or commission.
- Types and interfaces come **only** from `engine/contracts/`. Don't redefine them locally.
- Tests marked `@pytest.mark.demo` hit the real demo API and are excluded from `make verify`.

## Workflow

1. Claim a task in the shared task list, then set your section in `docs/STATUS.md` to `IN PROGRESS: <task>`.
2. Build it with unit tests alongside, in files you own.
3. Run `make verify` yourself. A **TaskCompleted hook** runs it again and blocks completion if anything fails.
4. Mark the task complete. Update your STATUS section with what was done, how it was verified, and any open issues.
5. `SendMessage` the lead a summary of five lines or fewer: files changed, tests added, anything other agents must know.
6. The lead reviews the diff and commits (`[agent-name] task title`). Teammates never commit or push.

If you're blocked for more than one attempt, message the lead immediately with the blocker. Don't wait silently, and don't edit someone else's files to unblock yourself.

## Contract changes

`docs/CONTRACTS.md` is **frozen once Wave 0 is complete**. To change it:
1. Message the lead with the proposed change and why.
2. The lead updates CONTRACTS.md and `engine/contracts/`, writes an ADR in DECISIONS.md and notifies the affected agents.
3. Additive changes (a new optional field) are fine. Breaking changes need every affected owner to confirm.

## Hard rules (all agents)

Everything in BRIEF §12, plus:
- **Demo only.** `CTRADER_ENV` must be `demo`. Any live code path requires the CLI flag `--i-approve-live` **and** a human. Agents never set it.
- Never read, print, log or copy secret files (`.env*`, tokens). Engine code loads secrets at runtime. Agents don't need to see them.
- Never edit `config/risk.yaml`, `docs/BRIEF.md` or anything in `.claude/`.
- Never send a real order without SL **and** TP, even on demo, even in a quick script.
- Never `git push`. Only the lead commits.
- Don't weaken or skip a test to make `make verify` pass. Fix the code, or report the problem to the lead.

## Human gates (lead must stop and ask the human)

1. Switching anything to **live**.
2. Any change to **risk defaults** (`config/risk.yaml`) or to BRIEF §5 behaviour.
3. Anything that needs the human's accounts: registering the Open API app, OAuth consent, funding.
4. A breaking contract change that more than two agents disagree on.

Everything else is approved automatically once `make verify` passes and the lead has reviewed it.
