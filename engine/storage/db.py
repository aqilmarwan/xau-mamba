"""Async-safe SQLite storage (WAL).

Design: one dedicated writer thread owns the write connection and one dedicated reader
thread owns the read connection. Every public coroutine hands a closure to its thread via
``loop.run_in_executor`` so the event loop is never blocked by disk I/O. WAL lets the
reader run while the writer commits. Decimals are TEXT; the full contract model JSON is
kept in ``payload``.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Self

from engine.contracts import (
    AccountState,
    ClosedTrade,
    ExecutionReport,
    KillState,
    LatencySample,
    OrderIntent,
    PositionsSnapshot,
    RiskEvent,
)
from engine.storage.migrations import LATEST_VERSION, MIGRATIONS


def _s(value: object) -> str | None:
    return None if value is None else str(value)


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations. Returns the resulting schema version."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        "version INTEGER PRIMARY KEY, description TEXT NOT NULL, applied_ts_ns INTEGER NOT NULL)"
    )
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()
    current = int(row[0])
    if current > LATEST_VERSION:
        raise RuntimeError(f"database schema v{current} is newer than code (v{LATEST_VERSION})")
    for version, description, statements in MIGRATIONS:
        if version <= current:
            continue
        conn.execute("BEGIN")
        try:
            for stmt in statements:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_version (version, description, applied_ts_ns) "
                "VALUES (?, ?, strftime('%s','now') * 1000000000)",
                (version, description),
            )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    return LATEST_VERSION


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


class Database:
    """Use ``await Database.open(path)``; close with ``await db.close()``."""

    def __init__(self, path: str, writer: sqlite3.Connection, reader: sqlite3.Connection) -> None:
        self.path = path
        self._w = writer
        self._r = reader
        self._wx = ThreadPoolExecutor(max_workers=1, thread_name_prefix="db-writer")
        self._rx = ThreadPoolExecutor(max_workers=1, thread_name_prefix="db-reader")
        self._closed = False

    @classmethod
    async def open(cls, path: str | Path) -> Self:
        p = str(path)
        if p != ":memory:":
            Path(p).parent.mkdir(parents=True, exist_ok=True)

        def init() -> tuple[sqlite3.Connection, sqlite3.Connection]:
            w = _connect(p)
            migrate(w)
            return w, _connect(p)

        # Opened on a throwaway thread; the connections are thereafter only used by their own
        # executor thread (check_same_thread=False allows the hand-over).
        w, r = await asyncio.get_running_loop().run_in_executor(None, init)
        return cls(p, w, r)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        def shut() -> None:
            self._w.close()

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._wx, shut)
        await loop.run_in_executor(self._rx, self._r.close)
        self._wx.shutdown(wait=True)
        self._rx.shutdown(wait=True)

    async def _write[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        def run() -> T:
            self._w.execute("BEGIN")
            try:
                out = fn(self._w)
            except BaseException:
                self._w.execute("ROLLBACK")
                raise
            self._w.execute("COMMIT")
            return out

        return await asyncio.get_running_loop().run_in_executor(self._wx, run)

    async def _read[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._rx, fn, self._r)

    # ------------------------------------------------------------------ writes

    async def schema_version(self) -> int:
        return await self._read(
            lambda c: int(c.execute("SELECT MAX(version) FROM schema_version").fetchone()[0])
        )

    async def upsert_order(self, intent: OrderIntent, state: str, ts_ns: int) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute(
                "INSERT INTO orders (client_order_id, strategy_id, side, order_type, lots, "
                "limit_price, sl, tp, label, state, created_ts_ns, updated_ts_ns, payload) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(client_order_id) DO UPDATE SET state=excluded.state, "
                "updated_ts_ns=excluded.updated_ts_ns",
                (
                    str(intent.client_order_id),
                    intent.signal.strategy_id,
                    intent.side.value,
                    intent.order_type.value,
                    str(intent.lots),
                    _s(intent.limit_price),
                    str(intent.sl),
                    str(intent.tp),
                    intent.label,
                    state,
                    ts_ns,
                    ts_ns,
                    intent.model_dump_json(),
                ),
            )

        await self._write(fn)

    async def record_execution(self, rep: ExecutionReport) -> bool:
        """Store an execution report; returns False if ``exec_id`` was already stored."""

        def fn(c: sqlite3.Connection) -> bool:
            cur = c.execute(
                "INSERT OR IGNORE INTO executions (exec_id, client_order_id, broker_order_id, "
                "position_id, state, filled_lots, fill_price, ack_latency_ms, error, ts_ns, "
                "payload) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rep.exec_id,
                    str(rep.client_order_id),
                    rep.broker_order_id,
                    rep.position_id,
                    rep.state.value,
                    str(rep.filled_lots),
                    _s(rep.fill_price),
                    rep.ack_latency_ms,
                    rep.error,
                    rep.ts_ns,
                    rep.model_dump_json(),
                ),
            )
            inserted = cur.rowcount == 1
            if inserted:
                c.execute(
                    "UPDATE orders SET state=?, updated_ts_ns=? WHERE client_order_id=?",
                    (rep.state.value, rep.ts_ns, str(rep.client_order_id)),
                )
            return inserted

        return await self._write(fn)

    async def replace_positions(self, snap: PositionsSnapshot) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute("DELETE FROM positions")
            c.executemany(
                "INSERT INTO positions (position_id, side, lots, entry_price, sl, tp, "
                "unrealized_pnl, opened_ts_ns, strategy_id, updated_ts_ns, payload) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        p.position_id,
                        p.side.value,
                        str(p.lots),
                        str(p.entry_price),
                        _s(p.sl),
                        _s(p.tp),
                        str(p.unrealized_pnl),
                        p.opened_ts_ns,
                        p.strategy_id,
                        snap.ts_ns,
                        p.model_dump_json(),
                    )
                    for p in snap.positions
                ],
            )

        await self._write(fn)

    async def add_closed_trade(self, t: ClosedTrade) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute(
                "INSERT OR REPLACE INTO closed_trades (position_id, strategy_id, side, lots, "
                "entry, exit, pnl_gross, costs, pnl_net, opened_ts_ns, closed_ts_ns, payload) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    t.position_id,
                    t.strategy_id,
                    t.side.value,
                    str(t.lots),
                    str(t.entry),
                    str(t.exit),
                    str(t.pnl_gross),
                    str(t.costs),
                    str(t.pnl_net),
                    t.opened_ts_ns,
                    t.closed_ts_ns,
                    t.model_dump_json(),
                ),
            )

        await self._write(fn)

    async def add_equity_snapshot(self, a: AccountState) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute(
                "INSERT OR REPLACE INTO equity_snapshots (ts_ns, balance, equity, margin_used, "
                "free_margin, margin_level_pct, peak_equity, day_start_equity, payload) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    a.ts_ns,
                    str(a.balance),
                    str(a.equity),
                    str(a.margin_used),
                    str(a.free_margin),
                    _s(a.margin_level_pct),
                    str(a.peak_equity),
                    str(a.day_start_equity),
                    a.model_dump_json(),
                ),
            )

        await self._write(fn)

    async def add_risk_event(self, e: RiskEvent) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute(
                "INSERT INTO risk_events (kind, severity, ts_ns, message, payload) "
                "VALUES (?,?,?,?,?)",
                (e.kind.value, e.severity.value, e.ts_ns, e.message, e.model_dump_json()),
            )

        await self._write(fn)

    async def add_latency_samples(self, samples: Iterable[LatencySample]) -> None:
        rows = [(s.stage, s.ms, s.ts_ns) for s in samples]
        if not rows:
            return

        def fn(c: sqlite3.Connection) -> None:
            c.executemany("INSERT INTO latency_samples (stage, ms, ts_ns) VALUES (?,?,?)", rows)

        await self._write(fn)

    async def set_kill_state(self, k: KillState) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute(
                "INSERT INTO kill_state (id, killed, reason, ts_ns) VALUES (1,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET killed=excluded.killed, "
                "reason=excluded.reason, ts_ns=excluded.ts_ns",
                (int(k.killed), k.reason, k.ts_ns),
            )

        await self._write(fn)

    # ------------------------------------------------------------------- reads

    async def get_kill_state(self) -> KillState | None:
        def fn(c: sqlite3.Connection) -> KillState | None:
            r = c.execute("SELECT killed, reason, ts_ns FROM kill_state WHERE id=1").fetchone()
            if r is None:
                return None
            return KillState(killed=bool(r["killed"]), reason=r["reason"], ts_ns=r["ts_ns"])

        return await self._read(fn)

    async def list_positions(self) -> list[dict[str, Any]]:
        return await self._read(
            lambda c: [dict(r) for r in c.execute("SELECT * FROM positions ORDER BY position_id")]
        )

    async def list_orders(self, limit: int = 200) -> list[dict[str, Any]]:
        return await self._read(
            lambda c: [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM orders ORDER BY created_ts_ns DESC LIMIT ?", (limit,)
                )
            ]
        )

    async def orders_between(
        self, from_ts_ns: int | None = None, to_ts_ns: int | None = None
    ) -> list[dict[str, Any]]:
        lo, hi = _range(from_ts_ns, to_ts_ns)
        return await self._read(
            lambda c: [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM orders WHERE created_ts_ns BETWEEN ? AND ? "
                    "ORDER BY created_ts_ns",
                    (lo, hi),
                )
            ]
        )

    async def executions_between(
        self, from_ts_ns: int | None = None, to_ts_ns: int | None = None
    ) -> list[dict[str, Any]]:
        lo, hi = _range(from_ts_ns, to_ts_ns)
        return await self._read(
            lambda c: [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM executions WHERE ts_ns BETWEEN ? AND ? ORDER BY ts_ns, id",
                    (lo, hi),
                )
            ]
        )

    async def list_executions(self, client_order_id: str) -> list[dict[str, Any]]:
        return await self._read(
            lambda c: [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM executions WHERE client_order_id=? ORDER BY ts_ns, id",
                    (client_order_id,),
                )
            ]
        )

    async def closed_trades(
        self, from_ts_ns: int | None = None, to_ts_ns: int | None = None, limit: int = 5000
    ) -> list[ClosedTrade]:
        """Chronological (oldest first). When more than ``limit`` rows match, the NEWEST
        ``limit`` are returned, never the oldest."""
        lo, hi = _range(from_ts_ns, to_ts_ns)

        def fn(c: sqlite3.Connection) -> list[ClosedTrade]:
            rows = c.execute(
                "SELECT payload FROM (SELECT closed_ts_ns, position_id, payload FROM "
                "closed_trades WHERE closed_ts_ns BETWEEN ? AND ? "
                "ORDER BY closed_ts_ns DESC, position_id DESC LIMIT ?) "
                "ORDER BY closed_ts_ns, position_id",
                (lo, hi, limit),
            ).fetchall()
            return [ClosedTrade.model_validate_json(r["payload"]) for r in rows]

        return await self._read(fn)

    async def closed_trades_since_last_win(
        self, strategy_id: str | None = None, limit: int = 1000
    ) -> list[ClosedTrade]:
        """Closed trades AFTER the most recent trade with ``pnl_net > 0`` (every trade if there
        was never a win), oldest first: the current loss streak, which must survive a restart.
        ``strategy_id`` restricts to one strategy; ``limit`` caps a pathological streak (the
        newest ``limit`` are kept). Compared as Decimals, never as floats."""

        def fn(c: sqlite3.Connection) -> list[ClosedTrade]:
            sql = "SELECT payload FROM closed_trades"
            args: tuple[Any, ...] = ()
            if strategy_id is not None:
                sql += " WHERE strategy_id = ?"
                args = (strategy_id,)
            sql += " ORDER BY closed_ts_ns DESC, position_id DESC"
            out: list[ClosedTrade] = []
            for row in c.execute(sql, args):
                trade = ClosedTrade.model_validate_json(row["payload"])
                if trade.pnl_net > 0:
                    break
                out.append(trade)
                if len(out) >= limit:
                    break
            out.reverse()
            return out

        return await self._read(fn)

    async def equity_snapshots(
        self, from_ts_ns: int | None = None, to_ts_ns: int | None = None, limit: int = 20000
    ) -> list[AccountState]:
        """Oldest first. When over ``limit`` the most recent ``limit`` rows are returned."""
        lo, hi = _range(from_ts_ns, to_ts_ns)

        def fn(c: sqlite3.Connection) -> list[AccountState]:
            rows = c.execute(
                "SELECT payload FROM (SELECT ts_ns, payload FROM equity_snapshots "
                "WHERE ts_ns BETWEEN ? AND ? ORDER BY ts_ns DESC LIMIT ?) ORDER BY ts_ns",
                (lo, hi, limit),
            ).fetchall()
            return [AccountState.model_validate_json(r["payload"]) for r in rows]

        return await self._read(fn)

    async def risk_events(self, limit: int = 100) -> list[RiskEvent]:
        """Newest first."""

        def fn(c: sqlite3.Connection) -> list[RiskEvent]:
            rows = c.execute(
                "SELECT payload FROM risk_events ORDER BY ts_ns DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [RiskEvent.model_validate_json(r["payload"]) for r in rows]

        return await self._read(fn)

    async def latency_values(self, stage: str, limit: int = 5000) -> list[float]:
        def fn(c: sqlite3.Connection) -> list[float]:
            rows = c.execute(
                "SELECT ms FROM latency_samples WHERE stage=? ORDER BY ts_ns DESC, id DESC LIMIT ?",
                (stage, limit),
            ).fetchall()
            return [float(r["ms"]) for r in rows]

        return await self._read(fn)

    async def latency_stages(self) -> list[str]:
        return await self._read(
            lambda c: [
                r["stage"]
                for r in c.execute("SELECT DISTINCT stage FROM latency_samples ORDER BY stage")
            ]
        )

    async def table_names(self) -> Sequence[str]:
        return await self._read(
            lambda c: [
                r["name"]
                for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1")
            ]
        )


def _range(lo: int | None, hi: int | None) -> tuple[int, int]:
    return (0 if lo is None else lo, (2**63 - 1) if hi is None else hi)
