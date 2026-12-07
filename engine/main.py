"""Engine composition root (owner: lead, T2.4).

Wires the modules together; contains no trading logic of its own. Design:
docs/findings/risk.md §5 (risk-engine's accepted proposal) and ADR-011/015/017/018.

Data flow::

    gateway ─ MarketDataService ─ on_tick/on_bar ─► strategies ─► bus SIGNAL ─┐
                     │ (lossless callbacks)                                   │
                     └──────────────── tick ──────────────────────────────────┤
    BrokerSession/Portfolio ─► bus ACCOUNT, POSITIONS, TRADE_CLOSED, KILL ────┤
    1 s timer ────────────────────────────────────────────────────────────────┤
                                                                              ▼
                                   RiskLoop (the ONLY caller of the risk engine)
                    check_limits on every input and right before evaluate (ADR-011)
                    ├─► RiskEvent / RiskAction on the bus, actions → OrderManager.execute
                    └─► approved Signal → OrderIntent → OrderManager.submit

Rules enforced here:
- One task owns ``DefaultRiskEngine``; the clock is read here and passed in.
- Shadow signals (gate closed, ADR-015) never reach ``evaluate`` (approvals feed the throttle).
- Signals are ignored until pre-flight passes (BRIEF §11), and after a kill.
- The kill flag file is the single source of truth at startup (ADR-018).
- Approved-but-not-yet-registered intents count as working orders (no double tranche).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import re
import signal
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from backtest.seed import load_gate_seed
from engine.api.recorder import Recorder
from engine.bus import Bus
from engine.config import REPO_ROOT, AppConfig, load_config
from engine.contracts import (
    Bar,
    BrokerGateway,
    ClosedTrade,
    KillState,
    MarketState,
    OrderIntent,
    OrderState,
    RiskAction,
    RiskActionKind,
    RiskEvent,
    RiskEventKind,
    Severity,
    Side,
    Signal,
    Strategy,
    SymbolSpec,
    Tick,
    Topic,
    WorkingOrder,
)
from engine.gate.sharpe_gate import SharpeGateImpl, SignalRoute
from engine.market_data.recorder import TickRecorder
from engine.market_data.service import MarketDataService
from engine.market_data.spec_archive import SpecArchive
from engine.ops.alerts import AlertRouter, Notifier
from engine.ops.kill_switch import KillSwitch
from engine.ops.latency import LatencyRecorder
from engine.ops.runlock import RunLock
from engine.orders.manager import OrderManager, make_label
from engine.portfolio.baseline import EquityBaseline
from engine.portfolio.portfolio import Portfolio
from engine.portfolio.session import BrokerSession
from engine.risk import DefaultRiskEngine
from engine.risk.filters import trading_day_start_ns
from engine.storage import Database
from engine.transport.errors import BrokerError

log = logging.getLogger("xau.main")

NS_PER_S: Final = 1_000_000_000
_TIMER: Final = object()  # loop wake-up marker

LoopItem = Tick | Signal | ClosedTrade | KillState | object


def _abs(path: Path) -> Path:
    return path if path.is_absolute() else REPO_ROOT / path


_LABEL: Final = re.compile(r"^(?P<sid>.+):(?P<cid>[0-9a-f]{32})$")


def _is_own_label(label: str | None, strategy_prefixes: set[str]) -> bool:
    """True if ``label`` has the shape ``make_label`` gives one of our strategies."""
    m = _LABEL.match(label or "")
    return m is not None and m["sid"] in strategy_prefixes


@dataclass
class _MarginQuote:
    margin: Decimal
    price: Decimal
    ts_ns: int


@dataclass
class Engine:
    """A running (or startable) engine. Build it with :func:`build_engine`."""

    app: AppConfig
    gateway: BrokerGateway
    clock_ns: Callable[[], int]
    state_dir: Path
    strategies: Sequence[Strategy]
    gate_seed: Mapping[str, Sequence[ClosedTrade]]
    notifier: Notifier
    bus: Bus = field(default_factory=Bus)
    preflight_errors: list[str] = field(default_factory=list)

    # Built in start() (they need the broker's symbol spec / storage).
    db: Database | None = None
    spec: SymbolSpec | None = None
    risk: DefaultRiskEngine | None = None
    gate: SharpeGateImpl | None = None
    order_manager: OrderManager | None = None
    portfolio: Portfolio | None = None
    session: BrokerSession | None = None
    kill_switch: KillSwitch | None = None
    market_data: MarketDataService | None = None
    latency: LatencyRecorder | None = None

    def __post_init__(self) -> None:
        self._queue: asyncio.Queue[LoopItem] = asyncio.Queue()
        self._tasks: list[asyncio.Task[None]] = []
        self._action_tasks: dict[tuple[str, int | None], asyncio.Task[None]] = {}
        self._submit_tasks: set[asyncio.Task[None]] = set()
        self._pending_submit: dict[uuid.UUID, OrderIntent] = {}
        self._last_tick: Tick | None = None
        self._margin: _MarginQuote | None = None
        self._today: list[ClosedTrade] = []
        self._last_actions: frozenset[tuple[str, int | None, str]] = frozenset()
        self._armed = False  # pre-flight passed (first tick checked)
        self._strategies_stopped = False
        self._first_tick_seen = False
        self._lock = RunLock(self.state_dir / "engine.lock")
        self._last_limits_ok: float | None = None
        self._ready_since: float | None = None
        self._account_ready_since: float | None = None
        self._watchdog_fired = False
        self._no_account_alerted = False
        self._started = False

    # ------------------------------------------------------------------ public API

    @property
    def killed(self) -> bool:
        return self.kill_switch is not None and self.kill_switch.killed

    @property
    def armed(self) -> bool:
        """True once pre-flight passed and the strategy loop may trade."""
        return self._armed and not self._strategies_stopped and not self.killed

    async def kill(self, reason: str, source: str = "dashboard") -> None:
        """Same path as POST /kill and the CLI: latch the risk engine, then the switch."""
        if self.risk is not None and not self.risk.killed:
            self.risk.kill(reason)
        if self.kill_switch is not None:
            await self.kill_switch.trigger(reason, source)

    async def start(self) -> None:
        if self._started:
            raise RuntimeError("engine already started")
        self._started = True
        app = self.app
        cfg = app.engine
        self._lock.acquire()
        log.warning(
            "xau-exec starting: ENV=%s SYMBOL=%s ROUTE=%s",
            cfg.env.upper(),
            cfg.symbol,
            cfg.execution.route,
        )

        self.db = await Database.open(_abs(cfg.storage.sqlite_path))
        await self.gateway.connect()
        spec = await self.gateway.symbol_spec(cfg.symbol)
        self.spec = spec
        self._check_static_preflight(spec)

        # --- modules ----------------------------------------------------------
        om = OrderManager(self.gateway, self.bus, clock_ns=self.clock_ns)
        account_id = getattr(self.gateway, "account_id", None) or 0
        baseline = EquityBaseline(
            int(account_id), lambda: self._spec().schedule, self.state_dir / "equity_baseline.json"
        )
        pf = Portfolio(self.bus, spec=spec, baseline=baseline, clock_ns=self.clock_ns)
        session = BrokerSession(
            self.gateway, om, pf, self.bus, reconnect=cfg.reconnect, clock_ns=self.clock_ns
        )
        ks = KillSwitch(
            _abs(app.risk.kill_switch.flag_file),
            self.gateway,
            om,
            self.bus,
            notifier=self.notifier,
            stop_strategy=self._stop_strategies,
            request_reconcile=session.request_reconcile,
            on_connection_error=session.connection_error,
            clock_ns=self.clock_ns,
        )
        self.order_manager, self.portfolio, self.session, self.kill_switch = om, pf, session, ks
        self.latency = LatencyRecorder(self.bus)

        # --- risk engine (ADR-018: the flag file alone says "killed") ---------
        recent = await self.db.closed_trades_since_last_win()
        now = self.clock_ns()
        self._today = await self.db.closed_trades(
            from_ts_ns=trading_day_start_ns(spec.schedule, now)
        )
        self.risk = DefaultRiskEngine(
            app.risk,
            app.news,
            spec,
            killed=ks.killed,
            kill_reason=ks.reason,
            recent_closed_trades=recent,
        )

        # --- Sharpe gate (ADR-015: seeded from backtest OOS trades) -----------
        sids = [s.strategy_id for s in self.strategies]
        self.gate = SharpeGateImpl(app.risk.gate, strategy_ids=sids)
        real_trades = await self.db.closed_trades(from_ts_ns=0)  # oldest first
        for sid in sids:
            seed = list(self.gate_seed.get(sid, ()))
            if not self.gate_seed:
                seed = load_gate_seed(_abs(cfg.storage.runs_dir), sid)
            if seed:
                self.gate.seed(seed)
                log.info("gate %s seeded with %d backtest trades", sid, len(seed))
            # Real trades count after the seed (seed() must come first, ADR-015).
            for t in real_trades:
                if t.strategy_id == sid:
                    self.gate.update(t)

        # --- market data -------------------------------------------------------
        recorder = None
        archive = None
        if cfg.market_data.record_ticks:
            recorder = TickRecorder(
                _abs(cfg.storage.ticks_dir),
                spec.name,
                lambda: self._spec().schedule,
                gap_alert_s=cfg.market_data.gap_alert_s,
            )
            # the spec in force next to the recorded ticks, for backtests on them (T3.3)
            archive = SpecArchive(_abs(cfg.storage.ticks_dir), spec.name)
        md = MarketDataService(
            self.gateway,
            self.bus,
            spec=spec,
            timeframes=cfg.timeframes,
            recorder=recorder,
            spec_archive=archive,
            clock_ns=self.clock_ns,
        )
        md.on_tick(self._on_tick)
        md.on_bar(self._on_bar)
        self.market_data = md

        # --- background tasks (subscribers first, so nothing is missed) -------
        self._spawn(self._forward_bus(), "loop-bus")
        self._spawn(Recorder(self.db).run(self.bus), "storage-recorder")
        self._spawn(AlertRouter(self.bus, self.notifier).run(), "alerts")
        self._spawn(self.notifier.run(), "notifier")
        self._spawn(self.latency.run(), "latency")
        self._spawn(self._risk_loop(), "risk-loop")
        await asyncio.sleep(0)  # let the subscriptions register

        await session.start()
        self._check_reconcile_clean(sids)
        await ks.enforce_on_startup()
        self._spawn(ks.watch(), "kill-watch")
        self._spawn(md.run(), "market-data")
        self._spawn(self._timer(), "loop-timer")
        self._spawn(self._margin_loop(), "margin-cache")
        self._spawn(self._spec_loop(), "spec-refresh")
        self._spawn(self._first_tick_watchdog(), "preflight-first-tick")

        for sid in sids:
            self._publish_gate(sid)
            if self.gate.n_trades(sid) == 0:
                self._event(
                    RiskEventKind.GATE_NOT_SEEDED,
                    Severity.WARN,
                    f"{sid}: no backtest seed (ADR-015); every signal is shadow until "
                    f"{app.risk.gate.min_trades} after-cost trades pass the gate",
                )
                self.notifier.notify(f"{sid}: gate has no backtest seed, shadow only")

    async def stop(self) -> None:
        recorder = [t for t in self._tasks if t.get_name() == "storage-recorder"]
        others = [
            *[t for t in self._tasks if t not in recorder],
            *self._action_tasks.values(),
            *self._submit_tasks,
        ]
        for t in others:
            t.cancel()
        for t in others:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if self.session is not None:
            await self.session.stop()
        # Close the bus last: the storage recorder drains what is queued, then ends,
        # so every trade.closed reaches storage before a restart (findings A6).
        self.bus.close()
        for t in recorder:
            try:
                await asyncio.wait_for(t, 5)
            except (TimeoutError, asyncio.CancelledError, Exception):
                log.exception("storage recorder did not drain cleanly")
        self._tasks.clear()
        self._action_tasks.clear()
        self._submit_tasks.clear()
        if self.db is not None:
            await self.db.close()
        self._lock.release()

    # ------------------------------------------------------------------ pre-flight

    def _check_static_preflight(self, spec: SymbolSpec) -> None:
        """BRIEF §11 checks that need no ticks. The first-tick checks run in _on_tick."""
        errors = self.preflight_errors
        if not spec.schedule:
            errors.append("symbol schedule is empty (cannot place session filters)")
        tfs = set(self.app.engine.timeframes)
        for s in self.strategies:
            for tf in getattr(s, "required_timeframes", ()):
                if tf not in tfs:
                    errors.append(f"{s.strategy_id} needs timeframe {tf!r}, not in config")
        if errors:
            for e in errors:
                log.error("pre-flight: %s", e)
            raise RuntimeError("pre-flight failed: " + "; ".join(errors))

    def _check_reconcile_clean(self, sids: Sequence[str]) -> None:
        """BRIEF §11 "reconciliation clean" (go-live checklist C-10): after the startup
        reconcile, every open position must carry a label one of our strategies made
        (ADR-014) and every working order must have our client order id. Anything else
        (opened by hand, another tool) blocks arming until a human resolves it and restarts.
        The risk loop, protection and the kill switch keep running either way."""
        assert self.portfolio is not None
        ours = {make_label(sid, uuid.UUID(int=0)).rsplit(":", 1)[0] for sid in sids}
        foreign = [
            f"position {p.position_id} ({p.side} {p.lots} lots, label={p.label!r})"
            for p in self.portfolio.positions
            if not _is_own_label(p.label, ours)
        ]
        foreign += [
            f"working order {o.broker_order_id} ({o.side} {o.lots} lots)"
            for o in self.portfolio.working_orders
            if o.client_order_id is None
        ]
        if not foreign:
            return
        msg = (
            f"unattributed at startup: {'; '.join(foreign)}; strategy loop NOT armed "
            "(close or cancel it in cTrader, then restart)"
        )
        self.preflight_errors.append(msg)
        log.error("pre-flight: %s", msg)
        self._event(RiskEventKind.RECONCILE_MISMATCH, Severity.CRITICAL, msg)
        self.notifier.notify(msg, critical=True)

    def _check_first_tick(self, tick: Tick) -> None:
        skew_s = abs(tick.ts_ns - tick.recv_ts_ns) / NS_PER_S
        limit = self.app.engine.preflight.max_clock_skew_s
        if skew_s > limit:
            msg = (
                f"clock out of sync: broker vs local {skew_s:.1f} s > {limit:.1f} s; "
                "strategy loop NOT armed (check NTP)"
            )
            self.preflight_errors.append(msg)
            log.error("pre-flight: %s", msg)
            self.notifier.notify(msg, critical=True)
            return
        if not self.preflight_errors:
            self._armed = True
            log.warning("pre-flight passed; strategy loop armed (killed=%s)", self.killed)

    async def _first_tick_watchdog(self) -> None:
        await asyncio.sleep(self.app.engine.preflight.first_tick_timeout_s)
        if not self._first_tick_seen:
            msg = "no tick received since start; strategy loop not armed"
            self.preflight_errors.append(msg)
            log.error("pre-flight: %s", msg)
            self._event(RiskEventKind.STALE_DATA, Severity.CRITICAL, msg)
            self.notifier.notify(msg, critical=True)

    # ------------------------------------------------------------------ inputs

    def _spec(self) -> SymbolSpec:
        assert self.spec is not None
        return self.spec

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        self._tasks.append(asyncio.create_task(coro, name=name))

    def _on_tick(self, tick: Tick) -> None:
        self._queue.put_nowait(tick)
        if not self._first_tick_seen:
            self._first_tick_seen = True
            self._check_first_tick(tick)
        for s in self.strategies:
            self._emit(s.on_tick(tick))

    def _on_bar(self, bar: Bar) -> None:
        for s in self.strategies:
            self._emit(s.on_bar(bar))

    def _emit(self, sig: Signal | None) -> None:
        if sig is not None and not self._strategies_stopped:
            self.bus.publish(Topic.SIGNAL, sig)

    def _stop_strategies(self) -> None:
        self._strategies_stopped = True
        log.warning("strategy loop stopped")

    async def _forward_bus(self) -> None:
        with self.bus.subscribe(
            Topic.ACCOUNT,
            Topic.POSITIONS,
            Topic.TRADE_CLOSED,
            Topic.CONNECTION,
            Topic.SIGNAL,
            Topic.KILL,
        ) as sub:  # lossless (mixed topics)
            async for _topic, payload in sub:
                self._queue.put_nowait(payload)

    async def _timer(self) -> None:
        period = self.app.engine.runtime.loop_timer_s
        while True:
            await asyncio.sleep(period)
            self._queue.put_nowait(_TIMER)
            await self._watchdog(period)

    async def _watchdog(self, period: float) -> None:
        """The §5 controls must never go silently offline (risk review M-1, L-1)."""
        assert self.session is not None
        assert self.portfolio is not None
        mono = time.monotonic()
        if not self.session.ready:
            self._ready_since = None
            self._account_ready_since = None
            return
        if self._ready_since is None:
            self._ready_since = mono
        if self.portfolio.account is None:
            if mono - self._ready_since > 10 * period and not self._no_account_alerted:
                self._no_account_alerted = True
                msg = "no account state from the broker since the session became ready"
                log.error(msg)
                self._event(RiskEventKind.STALE_DATA, Severity.CRITICAL, msg)
                self.notifier.notify(msg, critical=True)
            return
        if self._account_ready_since is None:
            self._account_ready_since = mono
        # Measure from the last successful check, or, if none ever succeeded, from when the
        # checks first became possible (ready + account): risk re-review, M-1 residual gap.
        last = self._last_limits_ok
        if last is None:
            last = self._account_ready_since
        if mono - last > 3 * period and not self._watchdog_fired:
            self._watchdog_fired = True
            msg = (
                f"risk limit checks have not completed for {mono - last:.1f} s: "
                "risk controls offline, triggering the kill switch"
            )
            log.critical(msg)
            self.notifier.notify(msg, critical=True)
            await self.kill(msg, source="watchdog")

    # ------------------------------------------------------------------ the risk loop

    async def _risk_loop(self) -> None:
        while True:
            item = await self._queue.get()
            now = self.clock_ns()
            try:
                if isinstance(item, Tick):
                    self._last_tick = item
                elif isinstance(item, Signal):
                    self._on_signal(item, now)
                    continue  # _on_signal already ran check_limits right before evaluate
                elif isinstance(item, ClosedTrade):
                    self._on_trade_closed(item, now)
                elif (
                    isinstance(item, KillState)
                    and item.killed
                    and self.risk is not None
                    and not self.risk.killed
                ):
                    self.risk.kill(item.reason or "kill switch")
                self._run_limits(now)
            except Exception:  # never let one bad input stop risk control
                log.exception("risk loop error on %r", type(item).__name__)

    def _market(self, now: int) -> MarketState:
        t = self._last_tick
        stale_ns = int(self.app.risk.filters.stale_after_seconds * NS_PER_S)
        stale = t is None or now - t.recv_ts_ns > stale_ns
        assert self.session is not None
        return MarketState(
            last_tick=t,
            spread=t.spread if t is not None else Decimal(0),
            stale=stale,
            connected=self.session.ready,  # connected AND reconciled (ADR-011)
        )

    def _working(self, now: int) -> list[WorkingOrder]:
        """Every entry order that may still execute, for ``working_orders=`` (ADR-011).

        Own orders come from the order manager (current state, including acknowledged but
        unfilled entries and partial-fill remainders: risk review H-1). Broker-reported
        orders the manager does not own (or no longer considers working) come from the last
        reconciled snapshot. Approved intents not yet registered are placeholders."""
        assert self.portfolio is not None
        assert self.order_manager is not None
        om = self.order_manager
        out: list[WorkingOrder] = []
        seen: set[uuid.UUID] = set()
        for o in om.working():
            i = o.intent
            remaining = i.lots - o.filled_lots
            if remaining <= 0:
                continue
            out.append(
                WorkingOrder(
                    broker_order_id=o.broker_order_id or 0,
                    client_order_id=i.client_order_id,
                    position_id=o.position_id,
                    side=i.side,
                    order_type=i.order_type,
                    lots=remaining,
                    price=i.limit_price,
                    sl=i.sl,
                    tp=i.tp,
                    state=o.state,
                    ts_ns=o.send_ts_ns or now,
                )
            )
            seen.add(i.client_order_id)
        for w in self.portfolio.working_orders:
            coid = w.client_order_id
            if coid is not None and (coid in seen or coid in om.orders):
                continue  # the manager's view is newer (or the order is finished)
            out.append(w)
        for coid, i in self._pending_submit.items():  # approved, not yet registered
            if coid in seen or coid in om.orders:
                continue
            out.append(
                WorkingOrder(
                    broker_order_id=0,
                    client_order_id=coid,
                    position_id=None,
                    side=i.side,
                    order_type=i.order_type,
                    lots=i.lots,
                    price=i.limit_price,
                    sl=i.sl,
                    tp=i.tp,
                    state=OrderState.SENT,
                    ts_ns=now,
                )
            )
        return out

    def _run_limits(self, now: int) -> None:
        assert self.risk is not None
        assert self.portfolio is not None
        account = self.portfolio.account
        if account is None:
            return  # nothing to check yet; evaluate fails closed without an account
        day0 = trading_day_start_ns(self._spec().schedule, now)
        self._today = [t for t in self._today if t.closed_ts_ns >= day0]
        events, actions = self.risk.check_limits(
            account,
            self._today,
            self.portfolio.positions,
            self._market(now),
            now,
            working_orders=self._working(now),
        )
        for e in events:
            if e.kind is RiskEventKind.STALE_DATA and not self._first_tick_seen:
                # Startup, no price yet: entries are blocked regardless (market.stale), and
                # _first_tick_watchdog raises the alert if prices never arrive. Avoids an
                # alert on every start that would teach the human to ignore it (qa LOW).
                continue
            self.bus.publish(Topic.RISK_EVENT, e)
        keys = frozenset((a.kind.value, a.position_id, a.reason) for a in actions)
        if keys != self._last_actions:  # publish on change; execute every time
            for a in actions:
                self.bus.publish(Topic.RISK_ACTION, a)
            self._last_actions = keys
        for a in actions:
            self._execute(a)
        self._last_limits_ok = time.monotonic()

    def _execute(self, action: RiskAction) -> None:
        """Level-triggered actions -> at most one in-flight execute per target.

        BLOCK_ENTRIES is advisory (findings §5.3): ``evaluate`` already refuses every entry
        while the condition holds and lifts the block the moment it clears. Forwarding it
        to the order manager would keep refusing approved entries for its TTL afterwards."""
        if action.kind is RiskActionKind.BLOCK_ENTRIES:
            return
        key = (action.kind.value, action.position_id)
        running = self._action_tasks.get(key)
        if running is not None and not running.done():
            return
        assert self.order_manager is not None
        self._action_tasks[key] = asyncio.create_task(
            self._safe(self.order_manager.execute(action), f"execute {key}")
        )

    def _on_trade_closed(self, t: ClosedTrade, now: int) -> None:
        self._today.append(t)
        if t.strategy_id is not None and self.gate is not None:
            self.gate.update(t)
            self._publish_gate(t.strategy_id)

    def _publish_gate(self, sid: str) -> None:
        assert self.gate is not None
        self.bus.publish(Topic.GATE, self.gate.status(sid, self.clock_ns()))

    def _on_signal(self, sig: Signal, now: int) -> None:
        assert self.risk is not None
        assert self.gate is not None
        assert self.portfolio is not None
        if not self.armed:
            log.info("signal ignored (armed=%s killed=%s): %s", self._armed, self.killed, sig)
            return
        if self.gate.route(sig.strategy_id) is not SignalRoute.EXECUTE:
            log.info("shadow signal %s %s: %s", sig.strategy_id, sig.side, sig.reason)
            return  # never evaluate: approvals count toward the throttle
        self._run_limits(now)  # ADR-011: immediately before evaluate
        account = self.portfolio.account
        if account is None:
            log.info("signal skipped: no account state yet")
            return
        d = self.risk.evaluate(
            sig,
            account,
            self.portfolio.positions,
            self._spec(),
            self._market(now),
            self._margin_per_min_lot(sig, now),
            now,
            working_orders=self._working(now),
        )
        self.bus.publish(Topic.RISK_DECISION, d)
        if not d.approved:
            return
        coid = uuid.uuid4()
        intent = OrderIntent(
            client_order_id=coid,
            signal=sig,
            side=sig.side,
            order_type=sig.order_type,
            lots=d.lots,
            limit_price=sig.limit_price,
            sl=d.sl,
            tp=d.tp,
            ttl_ms=sig.ttl_ms,
            label=make_label(sig.strategy_id, coid),
        )
        self._pending_submit[coid] = intent
        self.bus.publish(Topic.ORDER_INTENT, intent)
        assert self.latency is not None
        self.latency.record("signal_to_send", max(0.0, (now - sig.ts_ns) / 1e6), now)
        task = asyncio.create_task(self._submit(intent))
        self._submit_tasks.add(task)
        task.add_done_callback(self._submit_tasks.discard)

    async def _submit(self, intent: OrderIntent) -> None:
        assert self.order_manager is not None
        try:
            res = await self.order_manager.submit(intent)
            log.info("submit %s -> %s", intent.label, res)
        except Exception:
            log.exception("submit %s failed", intent.label)
        finally:
            self._pending_submit.pop(intent.client_order_id, None)

    # ------------------------------------------------------------------ margin / spec

    def _margin_per_min_lot(self, sig: Signal, now: int) -> Decimal:
        """ExpectedMargin for one minimum lot, scaled up after a rally; 0 (fail closed)
        when missing or older than runtime.margin_max_age_s."""
        q = self._margin
        max_age = int(self.app.engine.runtime.margin_max_age_s * NS_PER_S)
        if q is None or now - q.ts_ns > max_age or q.price <= 0:
            return Decimal(0)
        t = self._last_tick
        entry = sig.limit_price
        if entry is None and t is not None:
            entry = t.ask if sig.side is Side.BUY else t.bid
        if entry is None:
            return Decimal(0)
        return q.margin * max(Decimal(1), entry / q.price)

    async def _refresh_margin(self) -> None:
        spec, t = self._spec(), self._last_tick
        if t is None:
            return
        m = await self.gateway.expected_margin(spec.symbol_id, spec.min_lots)
        self._margin = _MarginQuote(margin=m, price=t.ask, ts_ns=self.clock_ns())

    async def _margin_loop(self) -> None:
        period = self.app.engine.runtime.margin_refresh_s
        while True:
            await self._safe(self._refresh_margin(), "expected margin")
            await asyncio.sleep(period if self._margin is not None else 0.5)

    async def _spec_loop(self) -> None:
        period = self.app.engine.runtime.spec_refresh_s
        while True:
            await asyncio.sleep(period)
            await self._safe(self._refresh_spec(), "spec refresh")

    async def _refresh_spec(self) -> None:
        spec = await self.gateway.symbol_spec(self.app.engine.symbol)
        if spec != self.spec:
            log.warning("symbol spec changed; updating risk engine and portfolio")
            self.spec = spec
            assert self.risk is not None
            assert self.portfolio is not None
            self.risk.update_spec(spec)
            self.portfolio.spec = spec
            if self.market_data is not None:
                self.market_data.update_spec(spec)
            self._margin = None  # leverage tiers or min lot may have changed

    # ------------------------------------------------------------------ helpers

    def _event(self, kind: RiskEventKind, sev: Severity, msg: str) -> None:
        self.bus.publish(
            Topic.RISK_EVENT, RiskEvent(kind=kind, severity=sev, ts_ns=self.clock_ns(), message=msg)
        )

    @staticmethod
    async def _safe(coro: Awaitable[object], what: str) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except BrokerError as e:  # refusals, rate limits, disconnects: expected, retried
            log.warning("%s failed: %r", what, e)
        except Exception:
            log.exception("%s failed", what)


def build_engine(
    app: AppConfig,
    *,
    gateway: BrokerGateway,
    clock_ns: Callable[[], int] = time.time_ns,
    state_dir: Path | None = None,
    strategies: Sequence[Strategy] = (),
    gate_seed: Mapping[str, Sequence[ClosedTrade]] | None = None,
    notifier: Notifier | None = None,
) -> Engine:
    """Build an engine (nothing runs until ``await engine.start()``).

    ``gate_seed`` maps strategy_id → seed trades. ``None`` or an empty mapping means
    "load from research/runs via backtest.seed.load_gate_seed" (production behaviour).
    ``notifier`` defaults to a DISABLED notifier, so tests never pop macOS alerts.
    """
    return Engine(
        app=app,
        gateway=gateway,
        clock_ns=clock_ns,
        state_dir=state_dir or REPO_ROOT / "state",
        strategies=tuple(strategies),
        gate_seed=dict(gate_seed or {}),
        notifier=notifier or Notifier(enabled=False),
    )


def build_strategies(app: AppConfig, spec_digits: int) -> list[Strategy]:
    """Enabled strategies from config."""
    from engine.strategies.momentum_v1 import MomentumV1

    out: list[Strategy] = []
    for sid, sc in app.engine.strategies.items():
        if not sc.enabled:
            continue
        if sid == "momentum_v1":
            out.append(MomentumV1.from_config(sc.params, digits=spec_digits))
        else:
            raise ValueError(f"unknown strategy {sid!r} in config")
    return out


async def _run(args: argparse.Namespace) -> None:  # pragma: no cover - needs the broker
    from engine.api.server import ApiServer
    from engine.auth.credentials import load_env, load_openapi_credentials, require_demo_env
    from engine.auth.tokens import TokenManager, TokenStore
    from engine.transport.client import ClientSettings
    from engine.transport.gateway import OpenApiGateway

    app = load_config(i_approve_live=args.i_approve_live)
    env = load_env()
    if not args.i_approve_live:
        require_demo_env(env)
    creds = load_openapi_credentials(env, allow_live=args.i_approve_live)
    oa = app.engine.openapi
    rc = app.engine.reconnect
    settings = ClientSettings(
        host=creds.host,
        port=creds.port,
        heartbeat_s=oa.heartbeat_s,
        request_timeout_s=oa.request_timeout_s,
        rate_limit_per_s=oa.rate_limit_per_s,
        historical_rate_limit_per_s=oa.historical_rate_limit_per_s,
        initial_backoff_s=rc.initial_backoff_s,
        max_backoff_s=rc.max_backoff_s,
        jitter=rc.jitter,
    )
    gateway = OpenApiGateway(
        settings,
        creds,
        TokenManager(creds, TokenStore()),
        symbol=app.engine.symbol,
        allow_live=args.i_approve_live,
    )
    # Strategies need the spec's digits: build them once the spec is known.
    await gateway.connect()
    spec = await gateway.symbol_spec(app.engine.symbol)
    engine = build_engine(
        app,
        gateway=gateway,
        strategies=build_strategies(app, spec.digits),
        notifier=Notifier(),
    )
    await engine.start()
    assert engine.db is not None
    # Fail loud if the dashboard cannot bind: no kill button means no trading.
    api = ApiServer(
        app,
        engine.bus,
        engine.db,
        kill=engine.kill,
        dashboard_dist=REPO_ROOT / "dashboard" / "dist",
    )
    try:
        await api.start()
    except Exception:
        await engine.stop()
        raise
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await stop.wait()
    finally:
        log.warning("shutting down (positions stay at the broker with their SL/TP)")
        await api.stop()  # before engine.stop(), which closes the bus and the db
        await engine.stop()


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    p = argparse.ArgumentParser(prog="python -m engine.main", description="xau-exec engine")
    p.add_argument(
        "--i-approve-live",
        action="store_true",
        help="allow env=live (human decision only; CLAUDE.md hard rule)",
    )
    p.add_argument("--log-level", default="INFO")
    args = p.parse_args(argv)
    logging.basicConfig(
        level=args.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        import uvloop

        uvloop.install()
    except ImportError:
        pass
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_run(args))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
