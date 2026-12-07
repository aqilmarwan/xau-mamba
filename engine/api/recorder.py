"""Persist bus events into SQLite. DB errors are logged, never raised into the bus path."""

from __future__ import annotations

import asyncio
import logging

from pydantic import BaseModel

from engine.bus import Bus
from engine.contracts import (
    AccountState,
    ClosedTrade,
    ExecutionReport,
    KillState,
    LatencySample,
    OrderIntent,
    PositionsSnapshot,
    RiskEvent,
    Topic,
)
from engine.storage import Database

log = logging.getLogger(__name__)

_TOPICS = (
    Topic.ORDER_INTENT,
    Topic.ORDER_REPORT,
    Topic.POSITIONS,
    Topic.ACCOUNT,
    Topic.RISK_EVENT,
    Topic.LATENCY,
    Topic.KILL,
    Topic.TRADE_CLOSED,
)


class Recorder:
    def __init__(
        self,
        db: Database,
        *,
        equity_interval_s: float = 1.0,
        flush_interval_s: float = 0.25,
        latency_batch: int = 200,
    ) -> None:
        self.db = db
        self._eq_interval_ns = int(equity_interval_s * 1e9)
        self._flush_s = flush_interval_s
        self._lat_batch = latency_batch
        self._last_eq_ts: int | None = None
        self._lat: list[LatencySample] = []

    async def _flush_latency(self) -> None:
        batch, self._lat = self._lat, []
        if batch:
            await self.db.add_latency_samples(batch)

    async def handle(self, payload: BaseModel) -> None:
        match payload:
            case OrderIntent():
                await self.db.upsert_order(payload, "SENT", payload.signal.ts_ns)
            case ExecutionReport():
                await self.db.record_execution(payload)
            case PositionsSnapshot():
                await self.db.replace_positions(payload)
            case AccountState():
                last = self._last_eq_ts
                if last is None or payload.ts_ns - last >= self._eq_interval_ns:
                    self._last_eq_ts = payload.ts_ns
                    await self.db.add_equity_snapshot(payload)
            case RiskEvent():
                await self.db.add_risk_event(payload)
            case ClosedTrade():
                await self.db.add_closed_trade(payload)
            case KillState():
                await self.db.set_kill_state(payload)
            case LatencySample():
                self._lat.append(payload)
                if len(self._lat) >= self._lat_batch:
                    await self._flush_latency()
            case _:
                pass

    async def run(self, bus: Bus) -> None:
        with bus.subscribe(*_TOPICS) as sub:
            while True:
                try:
                    _topic, payload = await asyncio.wait_for(sub.get(), self._flush_s)
                except TimeoutError:
                    await self._safe(self._flush_latency())
                    continue
                except StopAsyncIteration:
                    break
                await self._safe(self.handle(payload))
            await self._safe(self._flush_latency())

    @staticmethod
    async def _safe(coro: object) -> None:
        try:
            await coro  # type: ignore[misc]
        except Exception:
            log.exception("recorder write failed")
