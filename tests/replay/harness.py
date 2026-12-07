"""Deterministic replay harness: ticks -> strategy -> risk -> orders -> fake broker
(owner: qa-verifier, T1.20). BRIEF §11: recorded ticks must give identical decisions on
every run.

The harness is a test-side stand-in for the engine loop until ``engine/main.py``,
``engine/orders`` and ``engine/portfolio`` exist (Wave 2). Until then:
- portfolio state comes from the fake broker's god view (``positions_view`` and friends),
- order handling is minimal: one ``place`` per approved decision, broker-side TTL expiry,
  and risk actions executed directly (close, cancel, kill),
- bars come from a minimal time-bucket builder (``_BarBuilder``), to be replaced by the
  engine's bar builder once ``engine/market_data`` provides one.

It follows the ADR-011 wiring: ``check_limits`` on every tick and right before ``evaluate``,
with the broker's working orders, and ``MarketState.connected`` = connected and reconciled.

Every step is logged as a canonical record. ``ReplayResult.digest`` is a SHA-256 of the
canonical JSON, with Decimals normalised (``2650.10000000`` == ``2650.1``), so a replay from
Parquet (decimal128) and the same ticks in memory compare equal.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any

from pydantic import BaseModel

from engine.contracts import (
    Bar,
    ExecutionReport,
    MarketState,
    OrderIntent,
    RiskActionKind,
    RiskEngine,
    Signal,
    Strategy,
    SymbolSpec,
    Tick,
)
from tests.fakes.fake_broker import FakeBroker
from tests.fakes.specs import xauusd_spec

REPLAY_NAMESPACE = uuid.UUID("3c1e0a77-8a8f-4f3e-9a51-2d0c6b7e9f10")


def _canon(value: Any) -> Any:
    if isinstance(value, Decimal):
        n = value.normalize()
        return format(n, "f") if n != 0 else "0"
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, BaseModel):
        return _canon(value.model_dump(mode="python"))
    if isinstance(value, dict):
        return {str(k): _canon(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canon(v) for v in value]
    return value


@dataclass
class ReplayResult:
    records: list[dict[str, Any]] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    stop_outs: int = 0

    def add(self, i: int, kind: str, payload: Any) -> None:
        self.records.append({"i": i, "k": kind, "d": _canon(payload)})

    def kinds(self, kind: str) -> list[dict[str, Any]]:
        return [r["d"] for r in self.records if r["k"] == kind]

    def canonical_json(self) -> str:
        return json.dumps(self.records, sort_keys=True, separators=(",", ":"))

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()


class _BarBuilder:
    """Minimal mid-price bars of ``tf_s`` seconds on ``ts_ns`` buckets. Emits a closed bar
    when the first tick of the next bucket arrives."""

    def __init__(self, tf_s: int) -> None:
        self.tf_s = tf_s
        self.tf = f"{tf_s}s"
        self._bucket: int | None = None
        self._o = self._h = self._l = self._c = Decimal(0)
        self._n = 0
        self._spread_sum = Decimal(0)

    def update(self, tick: Tick) -> Bar | None:
        bucket = tick.ts_ns // (self.tf_s * 10**9)
        closed: Bar | None = None
        if self._bucket is not None and bucket != self._bucket:
            closed = Bar(
                tf=self.tf,
                open_ts_ns=self._bucket * self.tf_s * 10**9,
                o=self._o,
                h=self._h,
                l=self._l,
                c=self._c,
                n_ticks=self._n,
                spread_avg=self._spread_sum / self._n,
                closed=True,
            )
            self._bucket = None
        mid = tick.mid
        if self._bucket is None:
            self._bucket = bucket
            self._o = self._h = self._l = mid
            self._n = 0
            self._spread_sum = Decimal(0)
        self._h, self._l, self._c = max(self._h, mid), min(self._l, mid), mid
        self._n += 1
        self._spread_sum += tick.spread
        return closed


async def run_replay(
    ticks: Sequence[Tick],
    strategy: Strategy,
    risk: RiskEngine,
    *,
    spec: SymbolSpec | None = None,
    balance: Decimal = Decimal(125),
    seed: int = 0,
    bar_tf_s: int = 5,
    on_broker: Callable[[FakeBroker], None] | None = None,
) -> ReplayResult:
    """Replay ``ticks`` through ``strategy`` and ``risk`` against a fresh ``FakeBroker``.
    ``seed`` feeds both the broker RNG and the deterministic client_order_id sequence."""
    if not ticks:
        raise ValueError("no ticks to replay")
    spec = spec or xauusd_spec()
    first = ticks[0]
    broker = FakeBroker(
        spec,
        balance=balance,
        bid=first.bid,
        ask=first.ask,
        start_ns=first.recv_ts_ns,
        seed=seed,
    )
    if on_broker is not None:
        on_broker(broker)
    await broker.connect()
    await broker.reconcile()
    result = ReplayResult()
    bars = _BarBuilder(bar_tf_s)
    n_orders = 0
    killed = False

    for i, tick in enumerate(ticks):
        broker.tick_at(tick)
        for ev in broker.drain_events():
            if isinstance(ev, ExecutionReport):
                result.add(i, "report", ev)
        now = tick.recv_ts_ns
        market = MarketState(last_tick=tick, spread=tick.spread, stale=False, connected=True)

        # Risk limits on every tick (ADR-011); actions are level-triggered, executors idempotent.
        events, actions = risk.check_limits(
            broker.account_view(),
            broker.closed_trades,
            broker.positions_view(),
            market,
            now,
            working_orders=broker.working_orders_view(),
        )
        for e in events:
            result.add(i, "risk_event", e)
        for a in actions:
            result.add(i, "risk_action", a)
            killed = await _apply_action(broker, a.kind, a.position_id) or killed
        for ev in broker.drain_events():
            if isinstance(ev, ExecutionReport):
                result.add(i, "report", ev)

        signals: list[Signal] = []
        bar = bars.update(tick)
        if bar is not None:
            s = strategy.on_bar(bar)
            if s is not None:
                signals.append(s)
        s = strategy.on_tick(tick)
        if s is not None:
            signals.append(s)
        if killed:
            for s in signals:
                result.add(i, "shadow_signal", s)
            continue

        for sig in signals:
            result.add(i, "signal", sig)
            account = broker.account_view()
            positions = broker.positions_view()
            working = broker.working_orders_view()
            risk.check_limits(
                account, broker.closed_trades, positions, market, now, working_orders=working
            )
            em = await broker.expected_margin(spec.symbol_id, spec.min_lots)
            decision = risk.evaluate(
                sig, account, positions, spec, market, em, now, working_orders=working
            )
            result.add(i, "decision", decision)
            if not decision.approved:
                continue
            intent = OrderIntent(
                client_order_id=uuid.uuid5(REPLAY_NAMESPACE, f"{seed}:{n_orders}"),
                signal=sig,
                side=sig.side,
                order_type=sig.order_type,
                lots=decision.lots,
                limit_price=sig.limit_price,
                sl=decision.sl,
                tp=decision.tp,
                ttl_ms=sig.ttl_ms,
                label=f"{sig.strategy_id}:{n_orders}",
            )
            n_orders += 1
            result.add(i, "intent", intent)
            await broker.place(intent)
            for ev in broker.drain_events():
                if isinstance(ev, ExecutionReport):
                    result.add(i, "report", ev)

    result.add(len(ticks), "final_account", broker.account_view())
    result.add(len(ticks), "final_positions", broker.positions_view())
    result.add(len(ticks), "closed_trades", broker.closed_trades)
    result.violations = list(broker.violations)
    result.stop_outs = len(broker.stop_outs)
    return result


async def _apply_action(broker: FakeBroker, kind: RiskActionKind, position_id: int | None) -> bool:
    """Execute a risk action idempotently. Returns True when the kill switch fired."""
    live = {p.position_id for p in broker.positions_view()}
    if kind is RiskActionKind.CLOSE_POSITION:
        if position_id in live:
            await broker.close_position(position_id)
        return False
    if kind in (RiskActionKind.CANCEL_ALL, RiskActionKind.CLOSE_ALL, RiskActionKind.KILL):
        for wo in broker.working_orders_view():
            await broker.cancel(wo.broker_order_id)
    if kind in (RiskActionKind.CLOSE_ALL, RiskActionKind.KILL):
        for pid in sorted(live):
            await broker.close_position(pid)
    return kind is RiskActionKind.KILL
