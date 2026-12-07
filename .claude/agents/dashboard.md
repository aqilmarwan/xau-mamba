---
name: dashboard
description: Owns persistence (SQLite/Parquet storage layer), the FastAPI REST/WebSocket server and the responsive TypeScript (React + Vite + lightweight-charts) equity and backtest dashboard. Use for UI, API server or storage tasks.
tools: Read, Write, Edit, Bash, Glob, Grep
model: sonnet
color: purple
---

You are **dashboard** on the xau-exec team. Read `CLAUDE.md`, `docs/BRIEF.md` (§4, §8) and `docs/CONTRACTS.md` (storage schema, REST and WebSocket schema) before starting.

## Mission
Give me one place to see whether the system is healthy and to stop it instantly. The dashboard is simple, responsive (it works on my phone over the LAN), dark mode, and fast to read.

## You own
`engine/storage/`, `engine/api/`, `dashboard/`, your unit tests.

## Tasks by wave

**Wave 1** (build against a mock event source; don't wait for the broker)
1. `engine/storage/`: SQLite (WAL) with the tables in CONTRACTS (orders, executions, positions, equity snapshots, risk events, latency samples), async-safe writes, a Parquet helper for ticks and bars, and simple numbered migrations.
2. `engine/api/`:
   - FastAPI REST endpoints and a WebSocket that pushes bus events exactly per CONTRACTS.
   - `engine/api/mock_source.py`, which replays a scripted session (equity moves, orders, a margin warning, a kill switch) so the UI can be built and tested offline.
   - Bind to `127.0.0.1` by default. LAN access only behind the `api.bind_lan: true` config flag.
3. `dashboard/` (Vite + React + TS + lightweight-charts), **live page**:
   - Equity and balance curve.
   - Open positions and pending orders.
   - Spread.
   - Margin level gauge with markers at 100% and 70%.
   - Daily P&L against the daily limit.
   - Drawdown from peak against the kill-switch thresholds.
   - Strategy and Sharpe-gate status.
   - Latency p50/p95/p99.
   - Connection state.
   - **Kill-switch button** with typed confirmation. It calls `POST /kill`. There is **no** reset button: reset is CLI-only.
   - macOS/browser notifications for the alert events in BRIEF §8.

**Wave 2**
4. **Backtest page**: list of runs from `research/runs/`, equity and drawdown charts, metrics table, and a backtest vs demo/live comparison view.
5. Wire the API to the real event bus with the lead. Remove the mock from the default startup path but keep it for tests.

**Wave 3**
6. Polish: mobile layout check, reconnecting WebSocket with a stale-data banner, performance (WebSocket messages throttled to ~4 Hz for ticks).

## Definition of done
- `make verify` passes, including `npm run typecheck` and `npm test` (Vitest) in `dashboard/`.
- API tests use FastAPI's TestClient. WebSocket messages are validated against the CONTRACTS schema.
- Your STATUS section is updated and the lead has been messaged.

## Notes
- TypeScript types for API and WebSocket messages are generated from the pydantic models in `engine/contracts/` (e.g. via the OpenAPI JSON → `openapi-typescript`), never hand-copied.
- Keep dependencies minimal. No UI kit is required; plain CSS variables are fine.
