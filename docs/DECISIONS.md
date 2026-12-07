# DECISIONS (ADR log, owner: lead)

Format: `ADR-NNN | date | status | decision | why | consequences`

- **ADR-001 | setup | accepted** | Python 3.12 engine on a single asyncio loop (uvloop); TypeScript dashboard (React + Vite + lightweight-charts) | BRIEF §4 | Heavy compute goes to a process pool.
- **ADR-002 | setup | accepted (pending Phase 0)** | Thin asyncio-native Open API client reusing compiled `_pb2` classes from `ctrader-open-api`; fallback is OpenApiPy on Twisted's asyncio reactor | One event loop shared with FastAPI; full control of timing | broker-connectivity confirms or reverses this in `docs/findings/connectivity.md`.
- **ADR-003 | setup | accepted** | Claude Code **agent team**: lead plus 5 teammates sharing one checkout, with strict per-folder ownership | Agent-team teammates share the working tree; ownership prevents overwrites; only the lead commits | A teammate must never edit another agent's files.
- **ADR-004 | setup | accepted** | Tasks are approved automatically when `make verify` passes (enforced by the TaskCompleted hook) and the lead has reviewed them. Human gates: live, risk defaults, account actions, disputed breaking contract changes | The user asked for automatic approval through testing | `config/risk.yaml` is locked by a permission deny rule.
- **ADR-005 | setup | accepted** | Risk defaults per BRIEF §5 (full-margin compounding, margin usage 0.90, tranches 0.6/0.25/0.15, kill at −50% from start or −40% from peak) | Chosen by the human | Changes are human-only.
