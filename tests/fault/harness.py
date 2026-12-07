"""End-to-end fault-injection harness (owner: qa-verifier, T2.9).

Drives the REAL engine (``engine.main``) against the in-process ``FakeBroker``. This file is
the ONE place that knows how to build and drive the engine; the scenarios in
``test_fault_injection.py`` only use the methods below.

Seam (accepted by the lead as main.py's API, T2.4)::

    engine.main.build_engine(app, *, gateway, clock_ns, state_dir, strategies=(), gate_seed=())
        -> Engine with: async start(), async stop(), async kill(reason), .bus, .risk,
           .order_manager, .session, .killed, .preflight_errors

``gate_seed`` is ``Mapping[str, Sequence[ClosedTrade]]`` (strategy id -> trades). An empty
mapping means the production path: ``backtest.seed.load_gate_seed`` from
``storage.runs_dir`` (ADR-015), which the harness points at an empty tmp dir.

Time model:
- The engine's clock is the fake broker's simulated clock, which starts on a Wednesday at
  12:00 UTC so session and break filters are deterministic.
- ``run_for`` advances the simulated clock in 50 ms steps while sleeping the same amount of
  real time, so the engine's own asyncio timers (1 s limits timer, order timers, reconnect
  backoff) run against a matching clock.
- With ``ticks=True`` every step also pushes a tick at the current price.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import time
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from engine.config import AppConfig, NewsCalendar, load_config
from engine.contracts import (
    Bar,
    ClosedTrade,
    GateStatus,
    KillState,
    OrderIntent,
    OrderType,
    RiskAction,
    RiskDecision,
    RiskEvent,
    RiskEventKind,
    Side,
    Signal,
    Tick,
    Topic,
)
from tests.fakes.fake_broker import FakeBroker

D = Decimal
STEP_MS = 50
STRATEGY_ID = "qa_fault"


def gate_seed(strategy_id: str = STRATEGY_ID, n: int = 40) -> list[ClosedTrade]:
    """A clearly profitable after-cost history so the Sharpe gate lets ``strategy_id``
    execute (BRIEF §5.5 'optionally from its recent backtest'; see review R-4)."""
    out: list[ClosedTrade] = []
    for i in range(n):
        net = D("5.00") + D("0.10") * (i % 3)
        t = 1_700_000_000_000_000_000 + i * 60 * 10**9
        out.append(
            ClosedTrade(
                position_id=900_000 + i,
                strategy_id=strategy_id,
                side=Side.BUY,
                lots=D("0.01"),
                entry=D(2000),
                exit=D(2000) + net + D("0.07"),
                pnl_gross=net + D("0.07"),
                costs=D("0.07"),
                pnl_net=net,
                opened_ts_ns=t,
                closed_ts_ns=t + 30 * 10**9,
            )
        )
    return out


class SilentStrategy:
    """A Strategy that never signals: tells main.py the strategy id (gate, seed loading).
    The suite injects signals on the bus instead."""

    def __init__(self, strategy_id: str = STRATEGY_ID) -> None:
        self.strategy_id = strategy_id

    def warmup(self, bars: Sequence[Bar]) -> None:
        return None

    def on_tick(self, tick: Tick) -> Signal | None:
        return None

    def on_bar(self, bar: Bar) -> Signal | None:
        return None


def app_config(
    tmp: Path, engine_overrides: Mapping[str, Mapping[str, Any]] | None = None
) -> AppConfig:
    """The real config with every writable path redirected into ``tmp`` (in-memory copy;
    the locked risk.yaml values are unchanged). ``engine_overrides`` patches sections of
    default.yaml for a scenario, e.g. ``{"preflight": {"first_tick_timeout_s": 2.0}}``."""
    app = load_config()
    storage = app.engine.storage.model_copy(
        update={
            "sqlite_path": tmp / "xau.sqlite",
            "ticks_dir": tmp / "ticks",
            "bars_dir": tmp / "bars",
            "runs_dir": tmp / "runs",
        }
    )
    updates: dict[str, Any] = {"storage": storage}
    for section, values in (engine_overrides or {}).items():
        updates[section] = getattr(app.engine, section).model_copy(update=dict(values))
    engine = app.engine.model_copy(update=updates)
    ks = app.risk.kill_switch.model_copy(update={"flag_file": tmp / "state" / "KILLED"})
    risk = app.risk.model_copy(update={"kill_switch": ks})
    return app.model_copy(update={"engine": engine, "risk": risk, "news": NewsCalendar()})


class FaultHarness:
    def __init__(
        self,
        tmp: Path,
        *,
        broker: FakeBroker | None = None,
        seed_gate: bool = True,
        engine_overrides: Mapping[str, Mapping[str, Any]] | None = None,
        **broker_kwargs: Any,
    ) -> None:
        self.tmp = tmp
        self.state_dir = tmp / "state"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.app = app_config(tmp, engine_overrides)
        self.broker = broker or FakeBroker(
            balance=D(125), bid=D("2000.00"), ask=D("2000.20"), **broker_kwargs
        )
        self.bid = self.broker.bid
        self.ask = self.broker.ask
        self.seed_gate = seed_gate
        self.engine: Any = None
        self.decisions: list[RiskDecision] = []
        self.events: list[RiskEvent] = []
        self.actions: list[RiskAction] = []
        self.intents: list[OrderIntent] = []
        self.kills: list[KillState] = []
        self.gates: list[GateStatus] = []
        self._recorder: asyncio.Task[None] | None = None
        self._n_signals = 0
        self._decisions_before: dict[Signal, int] = {}

    # ------------------------------------------------------------------ lifecycle

    async def start(self, *, ticks: bool = True) -> None:
        main = importlib.import_module("engine.main")
        seed: Mapping[str, Sequence[ClosedTrade]] = (
            {STRATEGY_ID: gate_seed()} if self.seed_gate else {}
        )
        self.engine = main.build_engine(
            self.app,
            gateway=self.broker,
            clock_ns=lambda: self.broker.now_ns,
            state_dir=self.state_dir,
            strategies=(SilentStrategy(),),
            gate_seed=seed,
        )
        self._recorder = asyncio.create_task(self._record())
        await asyncio.sleep(0)
        await self.engine.start()
        await self.run_for(0.5, ticks=ticks)

    async def stop(self) -> None:
        if self.engine is not None:
            await self.engine.stop()
        if self._recorder is not None:
            self._recorder.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._recorder
        self.engine = None
        self._recorder = None

    async def restart(self, *, clock_jump_s: float = 0) -> None:
        """Stop, optionally let simulated time pass while down, and start again from the
        same state dir against the same broker (the broker keeps its state)."""
        await self.stop()
        if clock_jump_s:
            self.broker.advance(int(clock_jump_s * 1000))
        await self.start()

    async def _record(self) -> None:
        sinks: dict[Topic, list[Any]] = {
            Topic.RISK_DECISION: self.decisions,
            Topic.RISK_EVENT: self.events,
            Topic.RISK_ACTION: self.actions,
            Topic.ORDER_INTENT: self.intents,
            Topic.KILL: self.kills,
            Topic.GATE: self.gates,
        }
        with self.engine.bus.subscribe(*sinks) as sub:
            async for topic, payload in sub:
                sinks[topic].append(payload)

    # ------------------------------------------------------------------ market and time

    def set_price(self, bid: Decimal | str, ask: Decimal | str | None = None) -> None:
        self.bid = D(bid)
        self.ask = D(ask) if ask is not None else self.bid + D("0.20")

    async def run_for(self, seconds: float, *, ticks: bool = True) -> None:
        steps = max(1, int(seconds * 1000 / STEP_MS))
        for _ in range(steps):
            if ticks:
                self.broker.tick(self.bid, self.ask, dt_ms=STEP_MS)
            else:
                self.broker.advance(STEP_MS)
            await asyncio.sleep(STEP_MS / 1000)

    async def wait_until(
        self, pred: Callable[[], bool], timeout_s: float, *, ticks: bool = True
    ) -> float:
        """Run until ``pred()`` holds; returns the real seconds it took. Raises on timeout."""
        t0 = time.perf_counter()
        while not pred():
            if time.perf_counter() - t0 > timeout_s:
                raise AssertionError(f"condition not met within {timeout_s} s")
            await self.run_for(STEP_MS / 1000, ticks=ticks)
        return time.perf_counter() - t0

    # ------------------------------------------------------------------ signals

    def signal(
        self,
        side: Side = Side.BUY,
        order_type: OrderType = OrderType.MARKET,
        *,
        sl_distance: Decimal = Decimal(5),
        tp_distance: Decimal = Decimal(10),
        limit_offset: Decimal = Decimal(3),
        ttl_ms: int = 60_000,
    ) -> Signal:
        """Publish a strategy signal on the bus (as a strategy would) and return it."""
        self._n_signals += 1
        sign = side.sign
        if order_type is OrderType.MARKET:
            entry, limit = (self.ask if side is Side.BUY else self.bid), None
        else:
            entry = (self.bid if side is Side.BUY else self.ask) - sign * limit_offset
            limit = entry
        sig = Signal(
            strategy_id=STRATEGY_ID,
            ts_ns=self.broker.now_ns + self._n_signals,  # unique per signal
            side=side,
            order_type=order_type,
            limit_price=limit,
            sl=entry - sign * sl_distance,
            tp=entry + sign * tp_distance,
            ttl_ms=ttl_ms,
            confidence=0.5,
            reason=f"fault-suite signal {self._n_signals}",
        )
        self._decisions_before[sig] = len(self.decisions)
        self.engine.bus.publish(Topic.SIGNAL, sig)
        return sig

    # ------------------------------------------------------------------ observations

    def event_kinds(self) -> set[RiskEventKind]:
        return {e.kind for e in self.events}

    def decision_for(self, sig: Signal) -> RiskDecision | None:
        """The first decision published after ``sig`` that carries its SL/TP (signals are
        evaluated in order by the single risk loop)."""
        for d in self.decisions[self._decisions_before.get(sig, 0) :]:
            if d.sl == sig.sl and d.tp == sig.tp:
                return d
        return None

    def flat(self) -> bool:
        return not self.broker.positions_view() and not self.broker.working_orders_view()

    def placed(self) -> int:
        """Orders the broker actually received."""
        return len(self.broker.received_intents)

    def assert_no_violations(self) -> None:
        assert self.broker.violations == [], self.broker.violations
        assert self.broker.stop_outs == [], self.broker.stop_outs


def kill_flag(h: FaultHarness) -> Path:
    path = h.app.risk.kill_switch.flag_file
    assert isinstance(path, Path)
    return path


def received_per_signal(h: FaultHarness) -> dict[int, int]:
    """How many orders the broker received for each signal (keyed by signal ts)."""
    counts: dict[int, int] = {}
    for intent in h.broker.received_intents:
        counts[intent.signal.ts_ns] = counts.get(intent.signal.ts_ns, 0) + 1
    return counts


def labels(positions: Sequence[Any]) -> set[str | None]:
    return {p.label for p in positions}
