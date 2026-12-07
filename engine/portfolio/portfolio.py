"""Portfolio: positions, working orders and account state, with the broker as the truth (T2.2).

- ``apply_snapshot`` adopts a broker reconcile and checks it against what execution reports
  led us to expect. Drift publishes ``RiskEvent(RECONCILE_MISMATCH)``:
  - a position we cannot attribute (no expected position id, label not one of our intents):
    CRITICAL;
  - an expected position missing at the broker with no CLOSED report: WARN, but only after
    ``vanish_grace_s`` (the CLOSED report may simply be behind the snapshot);
  - a lot-size difference: WARN.
- Positions without SL or TP publish ``UNPROTECTED_POSITION`` (CRITICAL, edge-triggered) and
  are handed to ``on_unprotected`` (the order manager re-protects or closes them).
- Account states get the persisted baselines (start capital, day-start, peak) from
  ``EquityBaseline`` before they are published on ``account``. Gateway values are placeholders.
- A fully closed position publishes one ``ClosedTrade`` on ``trade.closed`` (ADR-012). Costs
  are ESTIMATED from the spec (commission per side, with the minimum, x2; swap unknown = 0)
  because the execution report carries no commission/swap; equity on ``account`` stays the
  broker's exact figure.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Final
from uuid import UUID

from engine.bus import Bus
from engine.contracts import (
    AccountState,
    ClosedTrade,
    Deal,
    ExecutionReport,
    OrderIntent,
    OrderState,
    Position,
    PositionsSnapshot,
    RiskEvent,
    RiskEventKind,
    Severity,
    SymbolSpec,
    Topic,
    WorkingOrder,
)
from engine.ops.tasks import TaskSet
from engine.portfolio.baseline import EquityBaseline

log = logging.getLogger(__name__)

_RECENT_TRADES: Final = 1000
_DEAL_LOOKBACK_NS: Final = 60 * 1_000_000_000


@dataclass(slots=True)
class _Book:
    """What we know about one position beyond the latest snapshot (for ClosedTrade)."""

    position: Position
    closes: list[tuple[Decimal, Decimal]] = field(default_factory=list)  # (lots, price)
    original_lots: Decimal = Decimal(0)
    open_deals: list[Decimal] = field(default_factory=list)  # lots per opening deal

    def record_open(self, cumulative: Decimal) -> None:
        inc = cumulative - sum(self.open_deals, Decimal(0))
        if inc > 0:
            self.open_deals.append(inc)


def _vwap(deals: list[Deal]) -> Decimal:
    lots = sum((d.lots for d in deals), Decimal(0))
    return sum((d.lots * d.price for d in deals), Decimal(0)) / lots


def trade_from_deals(estimate: ClosedTrade, deals: list[Deal], digits: int) -> ClosedTrade | None:
    """The exact ClosedTrade of one position from its deals (ADR-017, X-5): broker gross P&L,
    commission of every deal and swap. ``Deal`` money is negative when charged; ``costs`` is
    positive when charged. None if the history has no closing deal for the position."""
    opening = [d for d in deals if not d.closes_position]
    closing = [d for d in deals if d.closes_position]
    if not closing:
        return None
    lots = sum((d.lots for d in closing), Decimal(0))
    q = Decimal(1).scaleb(-digits)
    entry = _vwap(opening).quantize(q) if opening else estimate.entry
    exit_px = _vwap(closing).quantize(q)
    if all(d.gross_pnl is not None for d in closing):
        gross = sum((d.gross_pnl or Decimal(0) for d in closing), Decimal(0))
    else:
        gross = estimate.pnl_gross
    costs = -(
        sum((d.commission for d in deals), Decimal(0))
        + sum((d.swap or Decimal(0) for d in closing), Decimal(0))
    )
    return estimate.model_copy(
        update={
            "lots": lots,
            "entry": entry,
            "exit": exit_px,
            "pnl_gross": gross,
            "costs": costs,
            "pnl_net": gross - costs,
            "opened_ts_ns": min((d.ts_ns for d in opening), default=estimate.opened_ts_ns),
            "closed_ts_ns": max(d.ts_ns for d in closing),
        }
    )


class Portfolio:
    def __init__(
        self,
        bus: Bus,
        *,
        spec: SymbolSpec,
        baseline: EquityBaseline,
        clock_ns: Callable[[], int] = time.time_ns,
        vanish_grace_s: float = 3.0,
    ) -> None:
        self._bus = bus
        self.spec = spec
        self._baseline = baseline
        self._clock = clock_ns
        self._vanish_grace_ns = int(vanish_grace_s * 1e9)
        self._positions: dict[int, Position] = {}
        self._working: list[WorkingOrder] = []
        self._books: dict[int, _Book] = {}
        self._expected: dict[int, Decimal] = {}  # position_id -> lots implied by reports
        self._missing_since: dict[int, int] = {}
        self._unprotected_alerted: set[int] = set()
        self._closed_ids: set[int] = set()
        self._trades: deque[ClosedTrade] = deque(maxlen=_RECENT_TRADES)
        self.account: AccountState | None = None
        self.reconciled = False
        self.snapshots = 0
        self.expected_labels: Callable[[], set[str]] = set
        self.on_unprotected: Callable[[Position], object] = lambda _p: None
        self.is_own_order: Callable[[UUID], bool] = lambda _coid: True
        self.intent_for: Callable[[UUID], OrderIntent | None] = lambda _coid: None
        self.deal_source: Callable[[int], Awaitable[list[Deal]]] | None = None
        self._deal_timeout_s = 10.0
        self.tasks = TaskSet("portfolio")

    # ------------------------------------------------------------------ views
    @property
    def positions(self) -> list[Position]:
        return list(self._positions.values())

    @property
    def working_orders(self) -> list[WorkingOrder]:
        return list(self._working)

    def recent_closed_trades(self) -> list[ClosedTrade]:
        return list(self._trades)

    # ------------------------------------------------------------------ snapshots
    def apply_snapshot(
        self, positions: Sequence[Position], working: Sequence[WorkingOrder]
    ) -> list[RiskEvent]:
        """Adopt the broker's truth; return (and publish) the drift events found."""
        now = self._clock()
        events: list[RiskEvent] = []
        broker = {p.position_id: p for p in positions}
        first = self.snapshots == 0
        labels = self.expected_labels()
        if not first:
            for pid, p in broker.items():
                if pid in self._expected or pid in self._positions:
                    exp = self._expected.get(
                        pid, self._positions[pid].lots if pid in self._positions else None
                    )
                    if exp is not None and exp != p.lots:
                        events.append(
                            self._event(
                                Severity.WARN,
                                f"position {pid}: broker {p.lots} lots, expected {exp}",
                            )
                        )
                elif not (p.label and p.label in labels):
                    events.append(
                        self._event(
                            Severity.CRITICAL,
                            f"unknown position {pid} ({p.side} {p.lots} lots, label={p.label!r})",
                        )
                    )
            for pid in set(self._positions) | set(self._expected):
                if pid in broker or pid in self._closed_ids:
                    self._missing_since.pop(pid, None)
                    continue
                since = self._missing_since.setdefault(pid, now)
                if now - since >= self._vanish_grace_ns:
                    self._missing_since.pop(pid, None)
                    self._forget(pid)
                    events.append(
                        self._event(
                            Severity.WARN,
                            f"position {pid} vanished at the broker without a CLOSED report",
                        )
                    )
        elif broker:
            log.info("startup reconcile found %d open position(s)", len(broker))
        # adopt the truth
        for pid, p in broker.items():
            book = self._books.get(pid)
            if book is None:
                self._books[pid] = _Book(p, original_lots=p.lots)
            else:
                book.position = p
                book.original_lots = max(book.original_lots, p.lots)
        keep_missing = {
            pid: self._positions[pid] for pid in self._missing_since if pid in self._positions
        }
        self._positions = {**keep_missing, **broker}
        self._expected = {pid: p.lots for pid, p in broker.items()}
        self._working = list(working)
        self.reconciled = True
        self.snapshots += 1
        self._check_protection()
        self._publish_positions()
        for ev in events:
            self._bus.publish(Topic.RISK_EVENT, ev)
        return events

    def _event(self, severity: Severity, msg: str) -> RiskEvent:
        log.error("RECONCILE_MISMATCH: %s", msg)
        return RiskEvent(
            kind=RiskEventKind.RECONCILE_MISMATCH,
            severity=severity,
            ts_ns=self._clock(),
            message=msg,
        )

    def _check_protection(self) -> None:
        for p in self._positions.values():
            if p.sl is not None and p.tp is not None:
                self._unprotected_alerted.discard(p.position_id)
                continue
            if p.position_id not in self._unprotected_alerted:
                self._unprotected_alerted.add(p.position_id)
                missing = " and ".join(x for x, v in (("SL", p.sl), ("TP", p.tp)) if v is None)
                self._bus.publish(
                    Topic.RISK_EVENT,
                    RiskEvent(
                        kind=RiskEventKind.UNPROTECTED_POSITION,
                        severity=Severity.CRITICAL,
                        ts_ns=self._clock(),
                        message=f"position {p.position_id} has no {missing}",
                    ),
                )
            self.on_unprotected(p)

    def mark_disconnected(self) -> None:
        self.reconciled = False

    # ------------------------------------------------------------------ reports
    def on_report(self, rep: ExecutionReport) -> None:
        pid = rep.position_id
        if pid is None:
            return
        if rep.state is OrderState.CLOSED:
            self._on_closed(rep, pid)
        elif rep.state in (OrderState.PARTIALLY_FILLED, OrderState.FILLED):
            book = self._books.get(pid)
            if book is not None and self._is_closing_fill(rep, book):
                book.closes.append((rep.filled_lots, rep.fill_price or book.position.entry_price))
                self._expected[pid] = self._expected.get(pid, book.position.lots) - rep.filled_lots
            else:
                self._expected[pid] = rep.filled_lots
                self._open_book_from_fill(rep, pid)

    def _open_book_from_fill(self, rep: ExecutionReport, pid: int) -> None:
        """Book a position from its opening fill so a trade that opens and closes between
        two snapshots still produces a ClosedTrade. The next snapshot replaces it."""
        intent = self.intent_for(rep.client_order_id)
        if intent is None or rep.fill_price is None:
            return
        book = self._books.get(pid)
        if book is not None:
            book.original_lots = max(book.original_lots, rep.filled_lots)
            book.record_open(rep.filled_lots)
            return
        provisional = Position(
            position_id=pid,
            side=intent.side,
            lots=rep.filled_lots,
            entry_price=rep.fill_price,
            sl=intent.sl,
            tp=intent.tp,
            unrealized_pnl=Decimal(0),
            opened_ts_ns=rep.ts_ns,
            strategy_id=intent.signal.strategy_id,
            label=intent.label,
        )
        self._books[pid] = _Book(provisional, original_lots=rep.filled_lots)
        self._books[pid].record_open(rep.filled_lots)

    def _is_closing_fill(self, rep: ExecutionReport, book: _Book) -> bool:
        """A fill on a position we already hold, reported on a client_order_id that is not
        one of our intents, is a partial close (CONTRACTS §3: synthetic id of the closing
        order). Opening fills always carry the opening intent's id."""
        del book
        return not self.is_own_order(rep.client_order_id)

    def _on_closed(self, rep: ExecutionReport, pid: int) -> None:
        if pid in self._closed_ids:
            return
        self._closed_ids.add(pid)
        book = self._books.pop(pid, None)
        self._expected.pop(pid, None)
        self._missing_since.pop(pid, None)
        self._positions.pop(pid, None)
        self._unprotected_alerted.discard(pid)
        if book is None:
            log.warning("CLOSED for position %s never seen in a snapshot: no ClosedTrade", pid)
            return
        estimate = self._estimated_trade(rep, pid, book)
        self._publish_positions()
        if estimate is None:
            return
        if self.deal_source is None:
            self._publish_trade(estimate)
        else:
            self.tasks.spawn(self._exact_trade(estimate), name=f"closed-trade-{pid}")

    def _estimated_trade(self, rep: ExecutionReport, pid: int, book: _Book) -> ClosedTrade | None:
        """From reports and the spec. Commission is charged per DEAL with the minimum
        (review X-5); swap is unknown here (0)."""
        exit_price = rep.fill_price or book.position.entry_price
        closes = [*book.closes, (rep.filled_lots, exit_price)]
        lots = sum((c[0] for c in closes), Decimal(0))
        if lots <= 0:
            return None
        vwap = sum((c[0] * c[1] for c in closes), Decimal(0)) / lots
        p = book.position
        gross = (vwap - p.entry_price) * p.side.sign * lots * self.spec.contract_size
        opens = book.open_deals or [book.original_lots or lots]
        costs = sum((self._commission(x) for x in opens), Decimal(0)) + sum(
            (self._commission(c[0]) for c in closes), Decimal(0)
        )
        return ClosedTrade(
            position_id=pid,
            strategy_id=p.strategy_id,
            side=p.side,
            lots=lots,
            entry=p.entry_price,
            exit=vwap.quantize(Decimal(1).scaleb(-self.spec.digits)),
            pnl_gross=gross,
            costs=costs,
            pnl_net=gross - costs,
            opened_ts_ns=p.opened_ts_ns,
            closed_ts_ns=rep.ts_ns,
        )

    async def _exact_trade(self, estimate: ClosedTrade) -> None:
        """Replace the estimate with the broker's deals (real commission, swap, gross P&L);
        publish the estimate if the history is unavailable. Exactly one publication."""
        trade = estimate
        try:
            assert self.deal_source is not None
            async with asyncio.timeout(self._deal_timeout_s):
                deals = await self.deal_source(max(0, estimate.opened_ts_ns - _DEAL_LOOKBACK_NS))
            mine = [d for d in deals if d.position_id == estimate.position_id]
            exact = trade_from_deals(estimate, mine, self.spec.digits)
            if exact is not None:
                trade = exact
        except Exception as e:  # history is a refinement; never lose the trade over it
            log.warning(
                "deal history for position %s unavailable (%r): using estimate",
                estimate.position_id,
                e,
            )
        self._publish_trade(trade)

    def _publish_trade(self, trade: ClosedTrade) -> None:
        self._trades.append(trade)
        self._bus.publish(Topic.TRADE_CLOSED, trade)

    def _commission(self, lots: Decimal) -> Decimal:
        per_side = self.spec.commission_per_lot_side * lots
        minimum = self.spec.min_commission_per_side
        return max(per_side, minimum) if minimum is not None else per_side

    def _forget(self, pid: int) -> None:
        self._positions.pop(pid, None)
        self._expected.pop(pid, None)
        self._books.pop(pid, None)

    # ------------------------------------------------------------------ account
    def on_account(self, state: AccountState) -> AccountState:
        base = self._baseline.observe(state.equity, state.ts_ns)
        acc = state.model_copy(
            update={
                "start_capital": base.start_capital,
                "day_start_equity": base.day_start_equity,
                "peak_equity": base.peak_equity,
            }
        )
        self.account = acc
        self._bus.publish(Topic.ACCOUNT, acc)
        return acc

    def _publish_positions(self) -> None:
        self._bus.publish(
            Topic.POSITIONS,
            PositionsSnapshot(
                ts_ns=self._clock(), positions=self.positions, working_orders=self.working_orders
            ),
        )
