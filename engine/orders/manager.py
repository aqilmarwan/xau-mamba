"""Order manager over the Open API (T2.1, ADR-009, BRIEF §6.1 and §12).

Guarantees:
- **Idempotent client ids**: a ``client_order_id`` (or an identical ``Signal``) is sent at
  most once. Re-submitting returns ``DUPLICATE`` and sends nothing.
- **Never resend after an unknown outcome**: ``ConnectionLost`` / ``RequestTimeout`` on
  ``place()`` (or no acknowledgement within ``ack_timeout_s``) marks the order
  OUTCOME_UNKNOWN, blocks every new submission and asks for a reconcile. The order is then
  resolved from the broker's truth: a working order with our ``clientOrderId``, or a position
  carrying our unique label (ADR-014). Only after two reconciles ``lost_grace_s`` apart find
  no trace is it declared lost (REJECTED, ``error="LOST_AFTER_RECONCILE"``); it is never
  re-sent.
- **TTL**: the broker expires LIMIT/STOP orders (GTD) and the manager also cancels at
  ``ttl + ttl_grace_s`` as a backstop.
- **Partial fills / protection**: SL+TP are attached at placement, so the broker applies them
  to the filled volume. Positions reported WITHOUT SL/TP are repaired with ``amend_sltp`` from
  the intent, and closed at market if that fails or the intent is unknown (``protect``).
- **Risk actions are idempotent** (level-triggered, ADR-011): repeated CLOSE/CANCEL actions
  do not stack requests while one is in flight.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol
from uuid import UUID

from engine.bus import Bus
from engine.contracts import (
    BrokerGateway,
    Deal,
    ExecutionReport,
    ExecutionRoute,
    LatencySample,
    OrderIntent,
    OrderState,
    OrderType,
    Position,
    RiskAction,
    RiskActionKind,
    RiskEvent,
    RiskEventKind,
    Severity,
    Signal,
    Topic,
    WorkingOrder,
)
from engine.ops.tasks import TaskSet
from engine.orders.state import ManagedOrder, apply_report
from engine.transport.errors import (
    BrokerError,
    ConnectionLost,
    NotConnected,
    OpenApiError,
    RequestTimeout,
    TradingNotPermitted,
)

log = logging.getLogger(__name__)

_DEDUPE_CAPACITY: Final = 20_000
MAX_LABEL_LEN: Final = 100
_DEAL_LOOKBACK_NS: Final = 60 * 1_000_000_000  # clock-skew margin for the deal query


def _vwap(deals: Sequence[Deal]) -> Decimal:
    lots = sum((d.lots for d in deals), Decimal(0))
    return sum((d.lots * d.price for d in deals), Decimal(0)) / lots


def make_label(strategy_id: str, client_order_id: UUID) -> str:
    """Unique, attributable broker label for an intent (ADR-014). <= 100 characters."""
    return f"{strategy_id[:40]}:{client_order_id.hex}"


class SubmitResult(StrEnum):
    SENT = "SENT"
    DUPLICATE = "DUPLICATE"  # already submitted: nothing sent
    REFUSED_BLOCKED = "REFUSED_BLOCKED"  # killed, entries blocked, unreconciled, unknown pending
    REFUSED_LOCAL = "REFUSED_LOCAL"  # invalid intent (gateway or manager validation)
    NOT_CONNECTED = "NOT_CONNECTED"  # nothing sent
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"  # may have reached the broker: reconcile pending


class PortfolioView(Protocol):
    @property
    def positions(self) -> Sequence[Position]: ...
    @property
    def working_orders(self) -> Sequence[WorkingOrder]: ...


@dataclass(frozen=True, slots=True)
class OrderManagerConfig:
    ack_timeout_s: float = 10.0
    ttl_grace_s: float = 1.0
    cancel_retry_s: float = 5.0
    lost_grace_s: float = 2.0
    block_entries_ttl_s: float = 5.0
    close_retry_s: float = 3.0
    timer_interval_s: float = 0.25


class OrderManager:
    def __init__(
        self,
        gateway: BrokerGateway,
        bus: Bus,
        *,
        clock_ns: Callable[[], int] = time.time_ns,
        config: OrderManagerConfig | None = None,
        portfolio: PortfolioView | None = None,
    ) -> None:
        self._gw = gateway
        self._bus = bus
        self._clock = clock_ns
        self.cfg = config or OrderManagerConfig()
        self._portfolio = portfolio
        self.orders: dict[UUID, ManagedOrder] = {}
        self._labels: dict[str, UUID] = {}
        self._signals: OrderedDict[Signal, UUID] = OrderedDict()
        self._seen_exec: OrderedDict[str, None] = OrderedDict()
        self._closing: dict[int, int] = {}  # position_id -> request time
        self._cancelling: dict[int, int] = {}  # broker_order_id -> request time
        self._protecting: set[int] = set()
        self._block_until_ns = 0
        self._block_reason = ""
        self.killed = False
        self.kill_reason: str | None = None
        self.ready = False  # connected AND reconciled (set by the session)
        self.request_reconcile: Callable[[str], None] = lambda _reason: None
        self.on_kill: Callable[[str, str], Awaitable[object]] | None = None
        self.on_connection_error: Callable[[BaseException], None] = lambda _e: None
        self.tasks = TaskSet("orders")

    # ------------------------------------------------------------------ queries
    def set_portfolio(self, portfolio: PortfolioView) -> None:
        self._portfolio = portfolio

    @property
    def unknown_outcomes(self) -> list[ManagedOrder]:
        return [o for o in self.orders.values() if o.outcome_unknown]

    def blocked_reason(self) -> str | None:
        if self.killed:
            return f"KILLED: {self.kill_reason}"
        if not self.ready:
            return "NOT_READY: not connected or not reconciled"
        if self.unknown_outcomes:
            return "OUTCOME_UNKNOWN: an earlier order must be reconciled first"
        if self._clock() < self._block_until_ns:
            return f"ENTRIES_BLOCKED: {self._block_reason}"
        return None

    @property
    def can_submit(self) -> bool:
        return self.blocked_reason() is None

    def working(self) -> list[ManagedOrder]:
        return [o for o in self.orders.values() if o.working]

    def in_flight_entries(self) -> list[WorkingOrder]:
        """Intents sent but not yet visible at the broker (no acknowledgement yet), as
        placeholder WorkingOrders (``broker_order_id=0``, state SENT). Pass them to the risk
        engine's ``working_orders=`` so a second tranche cannot race an unacknowledged one."""
        out: list[WorkingOrder] = []
        for o in self.orders.values():
            if o.state is not OrderState.SENT or (o.acked and not o.outcome_unknown):
                continue
            i = o.intent
            out.append(
                WorkingOrder(
                    broker_order_id=0,
                    client_order_id=i.client_order_id,
                    position_id=None,
                    side=i.side,
                    order_type=i.order_type,
                    lots=i.lots,
                    price=i.limit_price,
                    sl=i.sl,
                    tp=i.tp,
                    state=OrderState.SENT,
                    ts_ns=o.send_ts_ns or self._clock(),
                )
            )
        return out

    def cancel_in_flight_entries(self, reason: str) -> int:
        """Flag every unacknowledged entry to be cancelled the moment the broker acknowledges
        it (it has no broker id yet). MARKET entries cannot be cancelled: their positions are
        handled by close actions. Returns the number of orders flagged."""
        n = 0
        for o in self.orders.values():
            if o.state is OrderState.SENT and o.intent.order_type is not OrderType.MARKET:
                if not o.cancel_on_ack:
                    log.info(
                        "will cancel %s on acknowledgement: %s", o.intent.client_order_id, reason
                    )
                o.cancel_on_ack = True
                n += 1
        return n

    def expected_labels(self) -> set[str]:
        """Labels of intents that may still create or own a position (for attribution)."""
        return {
            o.intent.label
            for o in self.orders.values()
            if o.working or o.outcome_unknown or o.state is OrderState.FILLED
        }

    def intent_for(self, client_order_id: UUID) -> OrderIntent | None:
        order = self.orders.get(client_order_id)
        return None if order is None else order.intent

    def intent_for_position(self, position: Position) -> OrderIntent | None:
        for o in self.orders.values():
            if o.position_id == position.position_id:
                return o.intent
        if position.label and position.label in self._labels:
            return self.orders[self._labels[position.label]].intent
        return None

    # ------------------------------------------------------------------ submit
    def _publish_local(self, order: ManagedOrder, state: OrderState, error: str) -> None:
        order.state = state
        order.error = error
        self._bus.publish(
            Topic.ORDER_REPORT,
            ExecutionReport(
                client_order_id=order.intent.client_order_id,
                broker_order_id=None,
                position_id=None,
                state=state,
                filled_lots=Decimal(0),
                fill_price=None,
                ts_ns=self._clock(),
                send_ts_ns=None,
                ack_latency_ms=None,
                error=error,
                route=ExecutionRoute.OPENAPI,
                exec_id=f"local:{order.intent.client_order_id}:{state}",
            ),
        )
        if state is OrderState.REJECTED:
            self._rejected(order, error)

    def _rejected(self, order: ManagedOrder, reason: str | None) -> None:
        """One ``RiskEvent(ORDER_REJECTED)`` per order (CONTRACTS §4): broker rejection,
        local refusal, not connected, or lost after reconcile (CRITICAL: an order that may
        have traded is unaccounted for). The alert router notifies from this event."""
        if order.rejection_reported:
            return
        order.rejection_reported = True
        lost = (reason or "").startswith("LOST_AFTER_RECONCILE")
        self._bus.publish(
            Topic.RISK_EVENT,
            RiskEvent(
                kind=RiskEventKind.ORDER_REJECTED,
                severity=Severity.CRITICAL if lost else Severity.WARN,
                ts_ns=self._clock(),
                message=(
                    f"order {order.intent.client_order_id} ({order.intent.side} "
                    f"{order.intent.order_type} {order.intent.lots}) rejected: "
                    f"{reason or 'unknown'}"
                ),
            ),
        )

    def _validate(self, intent: OrderIntent) -> str | None:
        if not intent.label or len(intent.label) > MAX_LABEL_LEN:
            return "label must be 1-100 characters"
        if intent.label in self._labels:
            return "label already used by another intent (attribution needs unique labels)"
        if intent.order_type is not OrderType.MARKET and intent.limit_price is None:
            return "LIMIT/STOP intent without price"
        return None

    async def submit(self, intent: OrderIntent) -> SubmitResult:
        """Send ``intent`` once. Never raises for business reasons; never resends."""
        coid = intent.client_order_id
        if coid in self.orders or intent.signal in self._signals:
            log.warning("duplicate submit of %s ignored", coid)
            return SubmitResult.DUPLICATE
        order = ManagedOrder(intent=intent)
        self.orders[coid] = order
        self._remember_signal(intent.signal, coid)
        blocked = self.blocked_reason()
        if blocked is not None:
            self._publish_local(order, OrderState.REJECTED, f"REFUSED: {blocked}")
            return SubmitResult.REFUSED_BLOCKED
        invalid = self._validate(intent)
        if invalid is not None:
            self._publish_local(order, OrderState.REJECTED, f"REFUSED_LOCAL: {invalid}")
            return SubmitResult.REFUSED_LOCAL
        self._labels[intent.label] = coid
        order.state = OrderState.SENT
        order.send_ts_ns = self._clock()
        self._bus.publish(Topic.ORDER_INTENT, intent)
        self._latency("signal_to_send", (order.send_ts_ns - intent.signal.ts_ns) / 1e6)
        try:
            await self._gw.place(intent)
        except TradingNotPermitted as e:
            self._publish_local(order, OrderState.REJECTED, f"REFUSED_LOCAL: {e}")
            return SubmitResult.REFUSED_LOCAL
        except NotConnected as e:
            self._publish_local(order, OrderState.REJECTED, "NOT_CONNECTED: nothing sent")
            self.on_connection_error(e)
            return SubmitResult.NOT_CONNECTED
        except (ConnectionLost, RequestTimeout) as e:
            order.outcome_unknown = True
            log.error("place(%s) outcome unknown (%r): reconciling, never resending", coid, e)
            self.on_connection_error(e)
            self.request_reconcile(f"outcome unknown for {coid}")
            return SubmitResult.OUTCOME_UNKNOWN
        except OpenApiError as e:  # place is fire-and-forget; treat a refusal as a reject
            self._publish_local(order, OrderState.REJECTED, f"{e.error_code}: {e.description}")
            return SubmitResult.REFUSED_LOCAL
        return SubmitResult.SENT

    def _remember_signal(self, signal: Signal, coid: UUID) -> None:
        self._signals[signal] = coid
        if len(self._signals) > _DEDUPE_CAPACITY:
            self._signals.popitem(last=False)

    # ------------------------------------------------------------------ reports
    def is_duplicate(self, exec_id: str | None) -> bool:
        if exec_id is None:
            return False
        if exec_id in self._seen_exec:
            return True
        self._seen_exec[exec_id] = None
        if len(self._seen_exec) > _DEDUPE_CAPACITY:
            self._seen_exec.popitem(last=False)
        return False

    def on_report(self, rep: ExecutionReport) -> bool:
        """Apply a broker report. Returns False for a duplicate (already processed)."""
        if self.is_duplicate(rep.exec_id):
            return False
        order = self.orders.get(rep.client_order_id)
        if order is not None:
            was_acked = order.acked
            t = apply_report(order, rep)
            if t.note:
                log.info("order %s: %s", rep.client_order_id, t.note)
            if t.changed and t.after is OrderState.REJECTED:
                self._rejected(order, rep.error)
            if not was_acked and rep.ack_latency_ms is not None:
                self._latency("send_to_ack", rep.ack_latency_ms)
            if (
                rep.state in (OrderState.PARTIALLY_FILLED, OrderState.FILLED)
                and order.send_ts_ns is not None
                and t.changed
            ):
                self._latency("send_to_fill", max(0.0, (rep.ts_ns - order.send_ts_ns) / 1e6))
            if order.broker_order_id is not None and order.terminal:
                self._cancelling.pop(order.broker_order_id, None)
            if order.cancel_on_ack and order.working and order.broker_order_id is not None:
                bid = order.broker_order_id
                self.tasks.spawn(self.cancel_order(bid, "cancel on ack"), name=f"cancel-{bid}")
        if rep.state is OrderState.CLOSED and rep.position_id is not None:
            self._closing.pop(rep.position_id, None)
            self._protecting.discard(rep.position_id)
        self._bus.publish(Topic.ORDER_REPORT, rep)
        return True

    # ------------------------------------------------------------------ reconcile
    def on_reconciled(self, positions: Sequence[Position], working: Sequence[WorkingOrder]) -> None:
        """Resolve every order against the broker's truth (called after each reconcile)."""
        by_coid = {w.client_order_id: w for w in working if w.client_order_id is not None}
        by_label = {p.label: p for p in positions if p.label}
        live_positions = {p.position_id for p in positions}
        live_order_ids = {w.broker_order_id for w in working}
        for order in list(self.orders.values()):
            coid = order.intent.client_order_id
            if order.terminal:
                continue
            w = by_coid.get(coid)
            pos = by_label.get(order.intent.label)
            if w is not None:
                order.broker_order_id = w.broker_order_id
                order.outcome_unknown = False
                order.missed_reconciles = 0
                order.acked = True
                if order.state is OrderState.SENT:
                    order.state = w.state
            elif pos is not None:
                order.position_id = pos.position_id
                order.outcome_unknown = False
                order.missed_reconciles = 0
                order.acked = True
                if order.filled_lots < pos.lots:
                    order.filled_lots = pos.lots
                    order.fill_price = pos.entry_price
                if order.state in (
                    OrderState.SENT,
                    OrderState.ACCEPTED,
                    OrderState.PARTIALLY_FILLED,
                ):
                    order.state = OrderState.FILLED
            elif order.state is OrderState.FILLED:
                if order.position_id is not None and order.position_id not in live_positions:
                    # closed while we were not looking (lost CLOSED report)
                    order.state = OrderState.CLOSED
            elif order.outcome_unknown or (order.state is OrderState.SENT and not order.acked):
                # Not visible as a working order or a labelled position. The deal history
                # decides next (resolve_from_deals): it may have opened AND closed meanwhile.
                order.missed_reconciles += 1
                self.request_reconcile(f"confirm unknown order {coid}")
            elif order.working and order.acked and order.broker_order_id not in live_order_ids:
                # gone at the broker without a report reaching us
                if order.has_fill:
                    order.state = (
                        OrderState.CLOSED
                        if order.position_id not in live_positions
                        else OrderState.FILLED
                    )
                else:
                    self._publish_local(order, OrderState.CANCELLED, "GONE_AFTER_RECONCILE")
        for pid in list(self._closing):
            if pid not in live_positions:
                self._closing.pop(pid)

    def _lost_candidates(self) -> list[ManagedOrder]:
        return [
            o
            for o in self.orders.values()
            if not o.terminal
            and (o.outcome_unknown or (o.state is OrderState.SENT and not o.acked))
            and o.missed_reconciles >= 1
        ]

    def _may_declare_lost(self, order: ManagedOrder) -> bool:
        return order.missed_reconciles >= 2 and (
            order.send_ts_ns is None
            or self._clock() - order.send_ts_ns >= self.cfg.lost_grace_s * 1e9
        )

    def _declare_lost(self, order: ManagedOrder, why: str) -> None:
        order.outcome_unknown = False
        self._publish_local(order, OrderState.REJECTED, "LOST_AFTER_RECONCILE")
        log.critical("order %s declared lost: %s", order.intent.client_order_id, why)

    async def resolve_from_deals(self) -> list[ExecutionReport]:
        """Resolve unknown-outcome orders that a reconcile could not see, from the broker's
        deal history (ADR-017, review X-1). Returns synthetic reports to feed through the
        normal path (``on_report`` then the portfolio): FILLED for an opening deal carrying
        the order's label, and CLOSED when closing deals fully closed that position, which
        lets the portfolio publish the ClosedTrade of a trade that lived only during an
        outage. Exec ids reuse ``oa:deal:{dealId}``, so late real reports are de-duplicated.
        An order is declared LOST only when neither reconciles nor deals show it."""
        candidates = self._lost_candidates()
        if not candidates:
            return []
        since = min((o.send_ts_ns or self._clock()) for o in candidates) - _DEAL_LOOKBACK_NS
        try:
            deals = await self._gw.deals_since(max(0, since))
        except OpenApiError as e:
            # The broker refused the history: fall back to "two traceless reconciles".
            log.error("deal history refused (%s): resolving by reconcile only", e.error_code)
            for o in candidates:
                if self._may_declare_lost(o):
                    self._declare_lost(o, "no order/position; deal history unavailable")
            return []
        except BrokerError as e:
            self.on_connection_error(e)
            return []
        reports: list[ExecutionReport] = []
        for o in candidates:
            opening = [d for d in deals if d.label == o.intent.label and not d.closes_position]
            if not opening:
                if self._may_declare_lost(o):
                    self._declare_lost(o, "no order, no position and no deal")
                continue
            pid = opening[0].position_id
            lots = sum((d.lots for d in opening), Decimal(0))
            coid = o.intent.client_order_id
            reports.append(
                ExecutionReport(
                    client_order_id=coid,
                    broker_order_id=opening[0].order_id,
                    position_id=pid,
                    state=OrderState.FILLED,
                    filled_lots=lots,
                    fill_price=_vwap(opening),
                    ts_ns=opening[-1].ts_ns,
                    send_ts_ns=o.send_ts_ns,
                    ack_latency_ms=None,
                    error=None,
                    route=ExecutionRoute.OPENAPI,
                    exec_id=f"oa:deal:{opening[0].deal_id}",
                )
            )
            closing = [d for d in deals if d.position_id == pid and d.closes_position]
            if closing and sum((d.lots for d in closing), Decimal(0)) >= lots:
                last = closing[-1]
                reports.append(
                    ExecutionReport(
                        client_order_id=coid,
                        broker_order_id=last.order_id,
                        position_id=pid,
                        state=OrderState.CLOSED,
                        filled_lots=last.lots,
                        fill_price=last.price,
                        ts_ns=last.ts_ns,
                        send_ts_ns=None,
                        ack_latency_ms=None,
                        error=None,
                        route=ExecutionRoute.OPENAPI,
                        exec_id=f"oa:deal:{last.deal_id}",
                    )
                )
            closed = bool(reports) and reports[-1].state is OrderState.CLOSED
            log.warning(
                "order %s resolved from deal history: %s",
                coid,
                "opened and closed during the outage" if closed else "filled",
            )
        return reports

    # ------------------------------------------------------------------ actions
    async def execute(self, action: RiskAction) -> None:
        """Run a RiskAction. Idempotent: safe to call repeatedly (level-triggered)."""
        kind = action.kind
        if kind is RiskActionKind.BLOCK_ENTRIES:
            self._block_until_ns = self._clock() + int(self.cfg.block_entries_ttl_s * 1e9)
            self._block_reason = action.reason
        elif kind is RiskActionKind.CLOSE_POSITION:
            assert action.position_id is not None
            await self.close_position(action.position_id, action.reason)
        elif kind is RiskActionKind.CLOSE_ALL:
            await self.close_all(action.reason)
        elif kind is RiskActionKind.CANCEL_ALL:
            await self.cancel_all(action.reason)
        elif kind is RiskActionKind.KILL:
            if self.on_kill is None:
                log.critical("KILL requested but no kill switch is wired: %s", action.reason)
                self.killed = True
                self.kill_reason = action.reason
            else:
                await self.on_kill(action.reason, "risk.action")

    async def close_position(self, position_id: int, reason: str) -> bool:
        now = self._clock()
        started = self._closing.get(position_id)
        if started is not None and now - started < self.cfg.close_retry_s * 1e9:
            return False  # already in flight
        self._closing[position_id] = now
        log.warning("closing position %s: %s", position_id, reason)
        try:
            await self._gw.close_position(position_id)
        except OpenApiError as e:
            log.error("close %s refused: %s", position_id, e.error_code)
            self._closing.pop(position_id, None)
            self.request_reconcile(f"close of {position_id} refused ({e.error_code})")
            return False
        except BrokerError as e:
            self.on_connection_error(e)
            self.request_reconcile(f"close of {position_id} interrupted")
            return False
        return True

    async def close_all(self, reason: str) -> None:
        positions = list(self._portfolio.positions) if self._portfolio else []
        await asyncio.gather(*(self.close_position(p.position_id, reason) for p in positions))

    async def cancel_order(self, broker_order_id: int, reason: str) -> bool:
        now = self._clock()
        started = self._cancelling.get(broker_order_id)
        if started is not None and now - started < self.cfg.cancel_retry_s * 1e9:
            return False
        self._cancelling[broker_order_id] = now
        log.info("cancelling order %s: %s", broker_order_id, reason)
        try:
            await self._gw.cancel(broker_order_id)
        except OpenApiError as e:
            self._cancelling.pop(broker_order_id, None)
            self.request_reconcile(f"cancel of {broker_order_id} refused ({e.error_code})")
            return False
        except BrokerError as e:
            self.on_connection_error(e)
            self.request_reconcile(f"cancel of {broker_order_id} interrupted")
            return False
        return True

    async def cancel_all(self, reason: str) -> None:
        self.cancel_in_flight_entries(reason)
        ids = {o.broker_order_id for o in self.working() if o.broker_order_id is not None}
        if self._portfolio is not None:
            ids |= {w.broker_order_id for w in self._portfolio.working_orders}
        await asyncio.gather(*(self.cancel_order(i, reason) for i in sorted(ids)))

    async def protect(self, position: Position) -> None:
        """Repair a position without SL/TP from its intent, or close it (never leave it)."""
        pid = position.position_id
        if pid in self._protecting:
            return
        self._protecting.add(pid)
        intent = self.intent_for_position(position)
        try:
            if intent is not None:
                try:
                    await self._gw.amend_sltp(pid, intent.sl, intent.tp)
                    log.warning("position %s re-protected with SL/TP from its intent", pid)
                    return
                except (OpenApiError, TradingNotPermitted) as e:
                    log.error("re-protecting %s failed (%s): closing it", pid, e)
            await self.close_position(pid, "unprotected position")
        except BrokerError as e:
            self.on_connection_error(e)
        finally:
            self._protecting.discard(pid)

    # ------------------------------------------------------------------ timers
    async def check_timers(self) -> None:
        """TTL backstop cancels and missing-acknowledgement detection."""
        now = self._clock()
        for order in list(self.orders.values()):
            if order.send_ts_ns is None or order.terminal:
                continue
            age_s = (now - order.send_ts_ns) / 1e9
            if order.state is OrderState.SENT and not order.acked and not order.outcome_unknown:
                if age_s >= self.cfg.ack_timeout_s:
                    order.outcome_unknown = True
                    log.error(
                        "no acknowledgement for %s: outcome unknown", order.intent.client_order_id
                    )
                    self.request_reconcile("missing acknowledgement")
                continue
            if (
                order.intent.order_type is not OrderType.MARKET
                and order.state in (OrderState.ACCEPTED, OrderState.PARTIALLY_FILLED)
                and order.broker_order_id is not None
                and age_s >= order.intent.ttl_ms / 1000 + self.cfg.ttl_grace_s
            ):
                await self.cancel_order(order.broker_order_id, "TTL backstop")

    async def run(self) -> None:
        while True:
            try:
                await self.check_timers()
            except Exception:
                log.exception("order timer check failed")
            await asyncio.sleep(self.cfg.timer_interval_s)

    # ------------------------------------------------------------------ helpers
    def _latency(self, stage: str, ms: float) -> None:
        with contextlib.suppress(ValueError):
            self._bus.publish(
                Topic.LATENCY, LatencySample(stage=stage, ms=max(0.0, ms), ts_ns=self._clock())
            )

    @staticmethod
    def new_client_order_id() -> UUID:
        return uuid.uuid4()
