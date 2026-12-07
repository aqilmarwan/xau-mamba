"""Numbered SQLite migrations (CONTRACTS §8).

Append-only: never edit a released migration, add a new one. Each migration is a list of
statements applied in one transaction together with its ``schema_version`` row.
Money, prices and lots are stored as TEXT (exact Decimal strings). The ``payload`` column
holds the full contract model JSON so no field is ever lost to a column choice.
"""

from __future__ import annotations

from typing import Final

MIGRATIONS: Final[tuple[tuple[int, str, tuple[str, ...]], ...]] = (
    (
        1,
        "initial schema",
        (
            """CREATE TABLE orders (
                client_order_id TEXT PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                side TEXT NOT NULL,
                order_type TEXT NOT NULL,
                lots TEXT NOT NULL,
                limit_price TEXT,
                sl TEXT NOT NULL,
                tp TEXT NOT NULL,
                label TEXT NOT NULL,
                state TEXT NOT NULL,
                created_ts_ns INTEGER NOT NULL,
                updated_ts_ns INTEGER NOT NULL,
                payload TEXT NOT NULL
            )""",
            "CREATE INDEX idx_orders_created ON orders (created_ts_ns)",
            """CREATE TABLE executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                exec_id TEXT UNIQUE,
                client_order_id TEXT NOT NULL,
                broker_order_id INTEGER,
                position_id INTEGER,
                state TEXT NOT NULL,
                filled_lots TEXT NOT NULL,
                fill_price TEXT,
                ack_latency_ms REAL,
                error TEXT,
                ts_ns INTEGER NOT NULL,
                payload TEXT NOT NULL
            )""",
            "CREATE INDEX idx_executions_order ON executions (client_order_id)",
            "CREATE INDEX idx_executions_ts ON executions (ts_ns)",
            """CREATE TABLE positions (
                position_id INTEGER PRIMARY KEY,
                side TEXT NOT NULL,
                lots TEXT NOT NULL,
                entry_price TEXT NOT NULL,
                sl TEXT,
                tp TEXT,
                unrealized_pnl TEXT NOT NULL,
                opened_ts_ns INTEGER NOT NULL,
                strategy_id TEXT,
                updated_ts_ns INTEGER NOT NULL,
                payload TEXT NOT NULL
            )""",
            """CREATE TABLE closed_trades (
                position_id INTEGER PRIMARY KEY,
                strategy_id TEXT,
                side TEXT NOT NULL,
                lots TEXT NOT NULL,
                entry TEXT NOT NULL,
                exit TEXT NOT NULL,
                pnl_gross TEXT NOT NULL,
                costs TEXT NOT NULL,
                pnl_net TEXT NOT NULL,
                opened_ts_ns INTEGER NOT NULL,
                closed_ts_ns INTEGER NOT NULL,
                payload TEXT NOT NULL
            )""",
            "CREATE INDEX idx_closed_trades_closed ON closed_trades (closed_ts_ns)",
            """CREATE TABLE equity_snapshots (
                ts_ns INTEGER PRIMARY KEY,
                balance TEXT NOT NULL,
                equity TEXT NOT NULL,
                margin_used TEXT NOT NULL,
                free_margin TEXT NOT NULL,
                margin_level_pct TEXT,
                peak_equity TEXT NOT NULL,
                day_start_equity TEXT NOT NULL,
                payload TEXT NOT NULL
            )""",
            """CREATE TABLE risk_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                severity TEXT NOT NULL,
                ts_ns INTEGER NOT NULL,
                message TEXT NOT NULL,
                payload TEXT NOT NULL
            )""",
            "CREATE INDEX idx_risk_events_ts ON risk_events (ts_ns)",
            """CREATE TABLE latency_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stage TEXT NOT NULL,
                ms REAL NOT NULL,
                ts_ns INTEGER NOT NULL
            )""",
            "CREATE INDEX idx_latency_stage_ts ON latency_samples (stage, ts_ns)",
            """CREATE TABLE kill_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                killed INTEGER NOT NULL,
                reason TEXT,
                ts_ns INTEGER NOT NULL
            )""",
        ),
    ),
)

LATEST_VERSION: Final[int] = MIGRATIONS[-1][0]
