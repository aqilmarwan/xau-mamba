"""In-process fake of the cTrader **Open API** ``BrokerGateway`` (owner: qa-verifier, T1.18).

It implements ``engine.contracts.BrokerGateway`` and simulates the broker side of the Open API
(ADR-009: orders over the Open API with SL+TP attached at placement). It never touches the
network and is fully deterministic: there is no wall clock and no unseeded randomness.

Quick start
-----------
::

    broker = FakeBroker(balance=Decimal("125"), bid=Decimal("2650.00"), ask=Decimal("2650.20"))
    await broker.connect()
    await broker.reconcile()                  # broker = truth; required after every connect
    await broker.place(intent)                # results arrive via broker.events()
    broker.tick("2650.50", "2650.70", dt_ms=100)   # move the market, trigger fills/SL/TP
    reports = broker.drain_reports()          # or: async for ev in broker.events(): ...

Simulated time
--------------
The fake owns a simulated clock, ``broker.now_ns``. It only moves through ``tick(dt_ms=...)``
and ``advance(ms)``. Broker-side processing is instantaneous; *delivery* of reports to the
client can be delayed per order (``OrderScript.ack_delay_ms`` / ``fill_delay_ms``). Delayed
events are released, in (due time, sequence) order, when the clock reaches them.
``reconcile()`` is never delayed: it always shows the broker's true state.

Per-order scripting
-------------------
``OrderScript`` describes how the broker treats one order: forced rejection (as an
``ORDER_REJECTED`` execution event, as a ``ProtoOAOrderErrorEvent`` correlated by
``clientMsgId``, or as an error whose ``clientMsgId`` is not echoed, so nothing arrives),
partial fills, slippage, delayed acks/fills, duplicated and re-ordered events, positions left
WITHOUT SL/TP, and a disconnect at three points around the order. Scripts are consumed FIFO
via ``script_next(...)`` or bound to a ``client_order_id`` via ``script_for(...)``; otherwise
``default_script`` applies.

Report conventions (what the fake emits; see ``docs/CONTRACTS.md`` §3)
--------------------------------------------------------------------
- ``ACCEPTED``: ``exec_id = "oa:ORDER_ACCEPTED:{orderId}:{ts_ms}"``,
  ``ack_latency_ms = ack_delay_ms``.
- Fills: ``PARTIALLY_FILLED`` / ``FILLED`` with ``exec_id = "oa:deal:{dealId}"``.
  ``filled_lots`` is the order's **cumulative** filled volume (Open API
  ``order.executedVolume``) and ``fill_price`` is the **volume-weighted average** fill price.
- ``CANCELLED`` / ``EXPIRED``: ``exec_id = "oa:ORDER_CANCELLED|ORDER_EXPIRED:{orderId}:{ts_ms}"``.
  A MARKET order whose scripted chunks do not cover its volume is IOC: the rest is CANCELLED.
- ``REJECTED`` via execution event: ``exec_id = "oa:ORDER_REJECTED:{clientOrderId}:{ts_ms}"``;
  via order error: ``exec_id = "oa:err:{clientMsgId}:{errorCode}"``. ``broker_order_id`` is
  None and ``error = "{code}: {description}"``.
- Position closes (``close_position``, broker-side SL/TP, Smart Stop Out) are broker-created
  closing orders. A **full** close reports ``CLOSED`` with the *opening* intent's
  ``client_order_id`` (a ``uuid5`` of the position id when the position was not opened by an
  intent). A **partial** close (``close_position(lots=...)`` or Smart Stop Out) reports
  ``FILLED`` with a ``uuid5`` of the closing order id and ``filled_lots`` = lots closed.
  ``error`` carries ``"SMART_STOP_OUT"`` for stop-outs and is None otherwise. Use
  ``broker.deals`` for the reason of every deal.
- MARKET orders get SL/TP as distances from the reference price at placement (Open API
  ``relativeStopLoss``/``relativeTakeProfit``), so the position's SL/TP follow the actual
  fill price; LIMIT/STOP orders carry the intent's absolute SL/TP.
- ``Position.label`` is the opening ``OrderIntent.label`` (Open API ``tradeData.label``,
  ADR-014), also after a disconnect, so reconcile can attribute a lost fill to its intent.
  Commission per side is max(rate x lots, ``min_commission_per_side``) (ADR-014).
- ``closed_trades`` holds ONE ``ClosedTrade`` per fully closed position, aggregating any
  partial closes (ADR-012 ``trade.closed``); ``deals`` has every individual deal.
- ``AccountState`` is emitted after every deal, balance or margin change and, while positions
  are open, on every tick (``account_on_tick``).

Errors raised by requests (subclasses of ``engine.transport.errors``)
-------------------------------------------------------------------
``NotConnectedError`` (``NotConnected``: nothing was sent, also for
``DisconnectAt.BEFORE_BROKER``), ``ConnectionLostError`` (``ConnectionLost``: outcome unknown,
reconcile; ``DisconnectAt.AFTER_BROKER_RAISE``), and ``OpenApiError`` subclasses carrying a
ProtoOAErrorCode name in ``error_code``: ``TokenExpiredError`` (CH_ACCESS_TOKEN_INVALID),
``RateLimitedError`` (REQUEST_FREQUENCY_EXCEEDED) and ``RequestRejectedError`` (for example
``ORDER_NOT_FOUND`` on ``cancel``, ``TRADING_BAD_STOPS`` on ``amend_sltp``).
Like the real gateway, ``place()`` raises ``TradingNotPermittedError`` (``TradingNotPermitted``,
nothing sent, no script consumed) for bad volume, SL/TP on the wrong side or too many price
decimals. ``local_validation=False`` sends such orders anyway, to exercise the broker-side
TRADING_BAD_VOLUME / TRADING_BAD_STOPS rejection events. ``place()``
never raises for a business rejection: that arrives as a REJECTED report.

QA checks
---------
``broker.violations`` lists every breach the fake can see by itself: an order placed before
``reconcile()`` after a (re)connect, the same ``client_order_id`` received twice, a re-send
of a ``client_order_id`` (or of an identical ``Signal``) without a ``reconcile()`` in
between (BRIEF §6.1, §12). ``broker.stop_outs`` lists every Smart Stop Out; the §5.3 margin
guard should keep it empty.

Test-side "god view" accessors (``positions_view``, ``working_orders_view``,
``account_view``, ``deals``, ``closed_trades``, ``received_intents``, ``delivered``,
``lost_events``) need no connection and do not count as requests.
"""

from __future__ import annotations

import asyncio
import heapq
import random
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID

from engine.contracts import (
    AccountState,
    ClosedTrade,
    Deal,
    ExecutionReport,
    LeverageTier,
    OrderIntent,
    OrderState,
    OrderType,
    Position,
    Side,
    Signal,
    SymbolSpec,
    Tick,
    WorkingOrder,
)
from engine.transport.errors import (
    BrokerError,
    ConnectionLost,
    NotConnected,
    OpenApiError,
    TradingNotPermitted,
)
from tests.fakes.specs import WEDNESDAY_NOON_NS, xauusd_spec

FAKE_NAMESPACE = uuid.UUID("6f1d3c8e-2b7a-4c55-9e0f-5a1b2c3d4e5f")
CENT = Decimal("0.01")
NS_PER_MS = 1_000_000

Event = ExecutionReport | AccountState


# ------------------------------------------------------------------------------- errors


class FakeBrokerError(BrokerError):
    """Marker base for every error raised by the fake (a ``engine.transport.errors``
    ``BrokerError``, so the order manager catches the same types for both gateways)."""


class BrokerDisconnectedError(FakeBrokerError, ConnectionError):
    """Common base of the fake's two connection errors. Never raised itself."""


class NotConnectedError(BrokerDisconnectedError, NotConnected):
    """No connection: nothing was sent (incl. ``DisconnectAt.BEFORE_BROKER``)."""


class ConnectionLostError(BrokerDisconnectedError, ConnectionLost):
    """Dropped in flight (``DisconnectAt.AFTER_BROKER_RAISE``): outcome unknown, reconcile."""


class FakeOpenApiError(FakeBrokerError, OpenApiError):
    """The broker answered with an error; ``error_code`` is a ProtoOAErrorCode name."""

    @property
    def code(self) -> str:
        return self.error_code


class RequestRejectedError(FakeOpenApiError):
    """A synchronous request (cancel, close, amend, symbol lookup) refused by the broker."""


class TokenExpiredError(FakeOpenApiError):
    """Access token expired or invalidated (``ProtoOAAccountsTokenInvalidatedEvent``)."""

    def __init__(self, request: str, description: str = "") -> None:
        super().__init__(request, "CH_ACCESS_TOKEN_INVALID", description)


class TradingNotPermittedError(FakeBrokerError, TradingNotPermitted):
    """Refused locally by the gateway, nothing sent (mirrors the real Open API gateway)."""


class RateLimitedError(FakeOpenApiError):
    def __init__(self, request: str, description: str = "") -> None:
        super().__init__(request, "REQUEST_FREQUENCY_EXCEEDED", description)


# ------------------------------------------------------------------------------ scripts


class RejectVia(StrEnum):
    EXECUTION_EVENT = "execution_event"  # ProtoOAExecutionEvent(ORDER_REJECTED)
    ORDER_ERROR = "order_error"  # ProtoOAOrderErrorEvent, correlated by clientMsgId
    ORDER_ERROR_UNCORRELATED = "order_error_uncorrelated"  # clientMsgId not echoed: silence


class DisconnectAt(StrEnum):
    BEFORE_BROKER = "before_broker"  # place() raises; the broker never saw the order
    AFTER_BROKER_RAISE = "after_broker_raise"  # broker processed it; place() raises anyway
    AFTER_BROKER_SILENT = "after_broker_silent"  # broker processed it; place() returns; no acks


@dataclass(frozen=True)
class OrderScript:
    """How the fake broker treats one order. The defaults give a clean, instant order."""

    reject: str | None = None  # broker error code, e.g. "NOT_ENOUGH_MONEY"
    reject_via: RejectVia = RejectVia.EXECUTION_EVENT
    # Chunk sizes in lots. None = fill the whole volume at once. MARKET: all chunks fill on
    # placement and any remainder is CANCELLED (IOC). LIMIT/STOP: one chunk per qualifying
    # price update; once the chunks run out the remainder keeps working without filling.
    fills: tuple[Decimal, ...] | None = None
    slippage: Decimal = Decimal(0)  # adverse price move on MARKET/STOP fills
    ack_delay_ms: int = 0  # delivery delay of ACCEPTED / REJECTED / CANCELLED / EXPIRED
    fill_delay_ms: int = 0  # delivery delay of fill reports
    duplicate: bool = False  # deliver every report of this order twice (same exec_id)
    reorder: Literal["none", "reverse", "shuffle"] = "none"  # within each batch, seeded
    attach_sltp: bool = True  # False: the position is reported WITHOUT SL/TP
    disconnect: DisconnectAt | None = None


# ----------------------------------------------------------------------- god-view records


@dataclass(frozen=True)
class FakeDeal:
    deal_id: int
    broker_order_id: int
    position_id: int
    side: Side  # side of the deal itself (a close of a BUY position is a SELL deal)
    lots: Decimal
    price: Decimal
    ts_ns: int
    kind: Literal["open", "close"]
    reason: Literal["fill", "close", "sl", "tp", "stop_out"]
    commission: Decimal
    pnl_gross: Decimal  # 0 for opening deals
    label: str | None = None  # the position's label (OrderIntent.label) when known


@dataclass(frozen=True)
class StopOut:
    ts_ns: int
    position_id: int
    lots: Decimal
    margin_level_before: Decimal


@dataclass
class _Order:
    broker_order_id: int
    client_order_id: UUID
    client_msg_id: str
    intent: OrderIntent | None
    side: Side
    order_type: OrderType
    lots: Decimal
    price: Decimal | None
    sl: Decimal | None
    tp: Decimal | None
    script: OrderScript
    send_ts_ns: int
    expiry_ns: int | None
    chunks: list[Decimal] | None
    state: OrderState = OrderState.ACCEPTED
    # MARKET orders carry RELATIVE SL/TP on the wire (absolute ones are not supported for
    # MARKET, Open API proto): distances from the reference price at placement.
    sl_distance: Decimal | None = None
    tp_distance: Decimal | None = None
    filled: Decimal = Decimal(0)
    filled_value: Decimal = Decimal(0)
    position_id: int | None = None

    @property
    def remaining(self) -> Decimal:
        return self.lots - self.filled

    @property
    def working(self) -> bool:
        return self.state in (OrderState.ACCEPTED, OrderState.PARTIALLY_FILLED)


@dataclass
class _Position:
    position_id: int
    side: Side
    lots: Decimal
    entry_price: Decimal
    sl: Decimal | None
    tp: Decimal | None
    opened_ts_ns: int
    strategy_id: str | None
    open_client_order_id: UUID | None
    label: str | None = None
    open_commission: Decimal = Decimal(0)
    # Accumulated closing deals, for the single ClosedTrade per position (ADR-012).
    closed_lots: Decimal = Decimal(0)
    closed_value: Decimal = Decimal(0)
    closed_pnl: Decimal = Decimal(0)
    closed_costs: Decimal = Decimal(0)


@dataclass(order=True)
class _Pending:
    due_ns: int
    seq: int
    event: Event = field(compare=False)


# --------------------------------------------------------------------------- streams


class _Stream[T]:
    """Async iterator over a queue; ends on a ``None`` sentinel."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[T | None] = asyncio.Queue()
        self.closed = False

    def __aiter__(self) -> _Stream[T]:
        return self

    async def __anext__(self) -> T:
        if self.closed and self.queue.empty():
            raise StopAsyncIteration
        item = await self.queue.get()
        if item is None:
            self.closed = True
            raise StopAsyncIteration
        return item

    def end(self) -> None:
        if not self.closed:
            self.queue.put_nowait(None)


# ------------------------------------------------------------------------------ broker


def _dec(value: Decimal | str | int) -> Decimal:
    if isinstance(value, float):
        raise TypeError("floats are not allowed; pass str, int or Decimal")
    return value if isinstance(value, Decimal) else Decimal(value)


class FakeBroker:
    """A deterministic in-process ``BrokerGateway`` simulating the cTrader Open API.

    Constructor parameters are broker/market facts for the simulation, not risk settings:
    ``stop_out_level_pct`` is the broker's Smart Stop Out level (IC Markets: 50%),
    ``rate_limit_per_s`` the per-connection request limit (Open API: 50/s; None disables it),
    ``clock_skew_ns`` the offset of broker timestamps from the local clock,
    ``sl_slippage`` / ``close_slippage`` the adverse slippage on SL triggers and market closes,
    ``random_slippage_max`` an extra seeded random slippage in [0, max] on MARKET/STOP fills.
    """

    def __init__(
        self,
        spec: SymbolSpec | None = None,
        *,
        balance: Decimal | str | int = Decimal(125),
        bid: Decimal | str | int = Decimal("2650.00"),
        ask: Decimal | str | int = Decimal("2650.20"),
        start_ns: int = WEDNESDAY_NOON_NS,
        seed: int = 0,
        stop_out_level_pct: Decimal = Decimal(50),
        rate_limit_per_s: int | None = 50,
        clock_skew_ns: int = 0,
        account_on_tick: bool = True,
        broker_side_expiry: bool = True,
        sl_slippage: Decimal = Decimal(0),
        close_slippage: Decimal = Decimal(0),
        random_slippage_max: Decimal = Decimal(0),
        local_validation: bool = True,
        default_script: OrderScript | None = None,
    ) -> None:
        self.spec = spec or xauusd_spec()
        self._point = Decimal(1).scaleb(-self.spec.digits)
        self.bid = _dec(bid)
        self.ask = _dec(ask)
        self.now_ns = start_ns
        self.seed = seed
        self._rng = random.Random(seed)
        self.stop_out_level_pct = stop_out_level_pct
        self.rate_limit_per_s = rate_limit_per_s
        self.clock_skew_ns = clock_skew_ns
        self.account_on_tick = account_on_tick
        self.broker_side_expiry = broker_side_expiry
        self.sl_slippage = sl_slippage
        self.close_slippage = close_slippage
        self.random_slippage_max = random_slippage_max
        self.default_script = default_script or OrderScript()
        self.market_open = True
        self.fail_next_amend: str | None = None
        self.refresh_fails = False
        self.local_validation = local_validation

        self.balance = _dec(balance)
        self.start_capital = self.balance
        self.day_start_equity = self.balance
        self.peak_equity = self.balance

        self.connected = False
        self.closed = False
        self.token_valid = True
        self._token_requests_left: int | None = None
        self._needs_reconcile = True
        self.reconcile_count = 0

        self._orders: dict[int, _Order] = {}
        self._positions: dict[int, _Position] = {}
        self._next_order_id = 1_000_001
        self._next_position_id = 2_000_001
        self._next_deal_id = 3_000_001
        self._next_msg_id = 1
        self._seq = 0
        self._pending: list[_Pending] = []
        self._scripts_fifo: list[OrderScript] = []
        self._scripts_by_id: dict[UUID, OrderScript] = {}
        self._events: _Stream[Event] = _Stream()
        self._tick_streams: list[_Stream[Tick]] = []
        self._request_times: list[int] = []
        self._attempted_since_reconcile: set[UUID] = set()
        self._signals_since_reconcile: list[Signal] = []

        # god view (public, read-only by convention)
        self.requests: list[tuple[int, str]] = []
        self.received_intents: list[OrderIntent] = []
        self.received_count: Counter[UUID] = Counter()
        self.deals: list[FakeDeal] = []
        self.closed_trades: list[ClosedTrade] = []
        self.stop_outs: list[StopOut] = []
        self.violations: list[str] = []
        self.delivered: list[Event] = []
        self.lost_events: list[Event] = []
        self.uncorrelated_errors: list[tuple[str, str]] = []  # (clientMsgId, code)

    # ===================================================================== gateway API

    async def connect(self) -> None:
        """(Re)connect and (re)authorise. Refreshes an expired token unless
        ``refresh_fails``. Every connect requires a ``reconcile()`` before new orders.
        After ``close()`` this opens a NEW client session to the same account (an engine
        restart): fresh ``events()`` and tick streams; broker state is kept (``reopen``)."""
        if self.closed:
            self.reopen()
        if not self.token_valid:
            if self.refresh_fails:
                raise TokenExpiredError("connect", "token refresh failed")
            self.token_valid = True
            self._token_requests_left = None
        self.connected = True
        self._needs_reconcile = True

    async def close(self) -> None:
        self.connected = False
        self.closed = True
        self._events.end()
        for s in self._tick_streams:
            s.end()

    async def symbol_spec(self, name: str) -> SymbolSpec:
        self._request("symbol_spec")
        if name != self.spec.name:
            raise RequestRejectedError("symbol_spec", "SYMBOL_NOT_FOUND", name)
        return self.spec

    def subscribe_ticks(self, symbol_id: int) -> AsyncIterator[Tick]:
        """Ticks are delivered only while connected (a dropped connection loses them)."""
        if symbol_id != self.spec.symbol_id:
            raise RequestRejectedError("subscribe_ticks", "SYMBOL_NOT_FOUND", str(symbol_id))
        stream: _Stream[Tick] = _Stream()
        self._tick_streams.append(stream)
        return stream

    async def account_state(self) -> AccountState:
        self._request("account_state")
        return self._account()

    async def expected_margin(self, symbol_id: int, lots: Decimal) -> Decimal:
        """Margin for ``lots`` on its own (not incremental to open positions), at the ask,
        using the piecewise dynamic-leverage tiers. Like ``ProtoOAExpectedMarginReq``."""
        self._request("expected_margin")
        if symbol_id != self.spec.symbol_id:
            raise RequestRejectedError("expected_margin", "SYMBOL_NOT_FOUND", str(symbol_id))
        return self._margin_for_notional(lots * self.spec.contract_size * self.ask).quantize(CENT)

    async def place(self, intent: OrderIntent) -> None:
        if self.local_validation:
            self._validate_locally(intent)
        self._request("place")
        cid = intent.client_order_id
        if self._needs_reconcile:
            self.violations.append(f"place({cid}) before reconcile() after connect")
        if cid in self._attempted_since_reconcile:
            self.violations.append(f"re-send of client_order_id {cid} without reconcile()")
        if intent.signal in self._signals_since_reconcile:
            self.violations.append(
                f"identical signal placed again without reconcile() (client_order_id {cid})"
            )
        self._attempted_since_reconcile.add(cid)
        self._signals_since_reconcile.append(intent.signal)
        script = self._take_script(cid)
        msg_id = f"fake-msg-{self._next_msg_id}"
        self._next_msg_id += 1

        if script.disconnect is DisconnectAt.BEFORE_BROKER:
            self.disconnect()
            raise NotConnectedError("connection lost before the order reached the broker")

        self.received_intents.append(intent)
        self.received_count[cid] += 1
        if self.received_count[cid] > 1:
            self.violations.append(f"broker received client_order_id {cid} twice")
        self._new_order(intent, script, msg_id)

        if script.disconnect in (DisconnectAt.AFTER_BROKER_RAISE, DisconnectAt.AFTER_BROKER_SILENT):
            self.disconnect()
            if script.disconnect is DisconnectAt.AFTER_BROKER_RAISE:
                raise ConnectionLostError("connection lost after the order reached the broker")
            return
        self._after_change()

    async def cancel(self, broker_order_id: int) -> None:
        self._request("cancel")
        order = self._orders.get(broker_order_id)
        if order is None or not order.working:
            raise RequestRejectedError("cancel", "ORDER_NOT_FOUND", str(broker_order_id))
        order.state = OrderState.CANCELLED
        self._emit_batch(
            order, [self._report(order, OrderState.CANCELLED)], order.script.ack_delay_ms
        )
        self._after_change()

    async def close_position(self, position_id: int, lots: Decimal | None = None) -> None:
        self._request("close_position")
        pos = self._positions.get(position_id)
        if pos is None:
            raise RequestRejectedError("close_position", "POSITION_NOT_FOUND", str(position_id))
        close_lots = pos.lots if lots is None else lots
        if not self._volume_ok(close_lots) or close_lots > pos.lots:
            raise RequestRejectedError("close_position", "TRADING_BAD_VOLUME", str(close_lots))
        price = self._exit_price(pos.side, self.close_slippage)
        self._close(pos, close_lots, price, "close")
        self._after_change()

    async def amend_sltp(self, position_id: int, sl: Decimal, tp: Decimal) -> None:
        self._request("amend_sltp")
        pos = self._positions.get(position_id)
        if pos is None:
            raise RequestRejectedError("amend_sltp", "POSITION_NOT_FOUND", str(position_id))
        if self.fail_next_amend is not None:
            code, self.fail_next_amend = self.fail_next_amend, None
            raise RequestRejectedError("amend_sltp", code, "scripted amend failure")
        ref = self.bid if pos.side is Side.BUY else self.ask
        if not self._stops_ok(pos.side, ref, sl, tp):
            detail = f"sl={sl} tp={tp} ref={ref}"
            raise RequestRejectedError("amend_sltp", "TRADING_BAD_STOPS", detail)
        pos.sl, pos.tp = sl, tp

    async def reconcile(self) -> tuple[list[Position], list[WorkingOrder]]:
        self._request("reconcile")
        self._needs_reconcile = False
        self._attempted_since_reconcile.clear()
        self._signals_since_reconcile.clear()
        self.reconcile_count += 1
        return self.positions_view(), self.working_orders_view()

    async def deals_since(self, ts_ns: int) -> list[Deal]:
        """Executions at or after ``ts_ns`` (broker clock), chronological, like
        ``ProtoOADealListReq`` (ADR-017). Commission is negative when charged."""
        self._request("deals_since")
        out: list[Deal] = []
        for d in self.deals:
            ts = max(0, d.ts_ns + self.clock_skew_ns)
            if ts < ts_ns:
                continue
            closing = d.kind == "close"
            out.append(
                Deal(
                    deal_id=d.deal_id,
                    order_id=d.broker_order_id,
                    position_id=d.position_id,
                    label=d.label,
                    side=d.side,
                    lots=d.lots,
                    price=d.price,
                    ts_ns=ts,
                    commission=-d.commission,
                    closes_position=closing,
                    gross_pnl=d.pnl_gross if closing else None,
                    swap=Decimal(0) if closing else None,
                )
            )
        return out

    def events(self) -> AsyncIterator[Event]:
        """The single client-side event stream (like one socket). Ends on ``close()``."""
        return self._events

    # ================================================================== scenario control

    def script_next(self, *scripts: OrderScript) -> None:
        """Queue scripts for the next ``place()`` calls, in order."""
        self._scripts_fifo.extend(scripts)

    def script_for(self, client_order_id: UUID, script: OrderScript) -> None:
        self._scripts_by_id[client_order_id] = script

    def tick(self, bid: Decimal | str | int, ask: Decimal | str | int, *, dt_ms: int = 0) -> Tick:
        """Advance the clock by ``dt_ms``, set the market, deliver the tick to subscribers
        (if connected) and run broker-side triggers: working orders, SL/TP, Smart Stop Out.
        The tick's ``ts_ns`` is the broker clock (local clock + ``clock_skew_ns``)."""
        self._advance_clock(dt_ms * NS_PER_MS)
        b, a = _dec(bid), _dec(ask)
        t = Tick(
            ts_ns=max(0, self.now_ns + self.clock_skew_ns), recv_ts_ns=self.now_ns, bid=b, ask=a
        )
        self._apply_tick(t)
        return t

    def tick_at(self, tick: Tick) -> Tick:
        """Replay a recorded tick: the clock jumps to ``tick.recv_ts_ns`` (never backwards)
        and the tick is delivered unchanged."""
        if tick.recv_ts_ns < self.now_ns:
            raise ValueError("time cannot go backwards")
        self._advance_clock(tick.recv_ts_ns - self.now_ns)
        self._apply_tick(tick)
        return tick

    def _apply_tick(self, t: Tick) -> None:
        self.bid, self.ask = t.bid, t.ask
        if self.connected:
            for s in self._tick_streams:
                s.queue.put_nowait(t)
        self._trigger_orders()
        self._trigger_sltp()
        self._smart_stop_out()
        if self.account_on_tick and self._positions:
            self._emit_account()
        self._flush()

    def advance(self, ms: int) -> None:
        """Advance the clock without a price update (e.g. stale data): runs broker-side
        expiry and releases delayed events."""
        if ms < 0:
            raise ValueError("time cannot go backwards")
        self._advance_clock(ms * NS_PER_MS)
        self._flush()

    def reopen(self) -> None:
        """A NEW client (e.g. the engine restarted) for the same broker account after
        ``close()``; ``connect()`` calls it automatically. Broker state (positions, orders,
        deals, balance) is kept; the old client's event and tick streams stay ended and
        undelivered events are lost. ``reconcile()`` is needed again, as after any connect."""
        if not self.closed:
            return
        self.closed = False
        self.connected = False
        while self._pending:
            self.lost_events.append(heapq.heappop(self._pending).event)
        self._events = _Stream()
        self._tick_streams = []

    def disconnect(self) -> None:
        """Drop the connection. Undelivered events are lost (``lost_events``)."""
        self.connected = False
        while self._pending:
            self.lost_events.append(heapq.heappop(self._pending).event)

    def expire_token(self, after_requests: int = 0) -> None:
        """Invalidate the access token now, or after ``after_requests`` more successful
        requests (the next one after those fails)."""
        if after_requests <= 0:
            self.token_valid = False
        else:
            self._token_requests_left = after_requests

    def set_leverage_tiers(self, tiers: Sequence[LeverageTier]) -> None:
        """Broker changes dynamic leverage: margin is recomputed (may trigger stop-out)."""
        self.spec = self.spec.model_copy(update={"leverage_tiers": list(tiers)})
        self._smart_stop_out()
        self._emit_account()
        self._flush()

    def adjust_balance(self, delta: Decimal | str | int) -> None:
        """Deposit/withdrawal/swap/adjustment (may trigger stop-out)."""
        self.balance += _dec(delta)
        self._smart_stop_out()
        self._emit_account()
        self._flush()

    def start_new_day(self) -> None:
        self.day_start_equity = self._equity()

    def seed_position(
        self,
        side: Side,
        lots: Decimal | str,
        entry_price: Decimal | str,
        *,
        sl: Decimal | str | None = None,
        tp: Decimal | str | None = None,
        strategy_id: str | None = None,
        label: str | None = None,
    ) -> int:
        """Create a pre-existing position (e.g. found by reconciliation at startup)."""
        pid = self._new_position_id()
        self._positions[pid] = _Position(
            position_id=pid,
            side=side,
            lots=_dec(lots),
            entry_price=_dec(entry_price),
            sl=None if sl is None else _dec(sl),
            tp=None if tp is None else _dec(tp),
            opened_ts_ns=self.now_ns,
            strategy_id=strategy_id,
            open_client_order_id=None,
            label=label,
        )
        return pid

    def strip_sltp(self, position_id: int) -> None:
        """Remove SL and TP from a position on the broker side (unprotected path)."""
        pos = self._positions[position_id]
        pos.sl = pos.tp = None

    def inject(self, event: Event, delay_ms: int = 0) -> None:
        """Deliver an arbitrary event (e.g. a stale or foreign report)."""
        self._schedule(event, delay_ms)
        self._flush()

    def redeliver(self, exec_id: str, delay_ms: int = 0) -> None:
        """Deliver again a report that was already delivered (duplicate on the wire)."""
        for ev in self.delivered:
            if isinstance(ev, ExecutionReport) and ev.exec_id == exec_id:
                self.inject(ev, delay_ms)
                return
        raise KeyError(exec_id)

    # =================================================================== god-view access

    def positions_view(self) -> list[Position]:
        return [self._position_model(p) for _, p in sorted(self._positions.items())]

    def working_orders_view(self) -> list[WorkingOrder]:
        return [
            WorkingOrder(
                broker_order_id=o.broker_order_id,
                client_order_id=o.client_order_id,
                position_id=o.position_id,
                side=o.side,
                order_type=o.order_type,
                lots=o.remaining,
                price=o.price,
                sl=o.sl,
                tp=o.tp,
                state=o.state,
                ts_ns=self.now_ns,
            )
            for _, o in sorted(self._orders.items())
            if o.working
        ]

    def account_view(self) -> AccountState:
        return self._account()

    def drain_events(self) -> list[Event]:
        """Pop every event currently delivered to the client queue (non-blocking)."""
        out: list[Event] = []
        q = self._events.queue
        while not q.empty():
            item = q.get_nowait()
            if item is None:
                self._events.closed = True
                break
            out.append(item)
        return out

    def drain_reports(self) -> list[ExecutionReport]:
        return [e for e in self.drain_events() if isinstance(e, ExecutionReport)]

    def margin_level(self) -> Decimal | None:
        return self._account().margin_level_pct

    # ======================================================================== internals

    def _request(self, name: str) -> None:
        if self.closed or not self.connected:
            raise NotConnectedError(f"{name}: not connected")
        if self._token_requests_left is not None:
            if self._token_requests_left == 0:
                self._token_requests_left = None
                self.token_valid = False
            else:
                self._token_requests_left -= 1
        if not self.token_valid:
            raise TokenExpiredError(name, "access token invalid")
        if self.rate_limit_per_s is not None:
            window_start = self.now_ns - 1_000 * NS_PER_MS
            self._request_times = [t for t in self._request_times if t > window_start]
            if len(self._request_times) >= self.rate_limit_per_s:
                raise RateLimitedError(name, f"more than {self.rate_limit_per_s} requests/s")
            self._request_times.append(self.now_ns)
        self.requests.append((self.now_ns, name))

    def _take_script(self, cid: UUID) -> OrderScript:
        if cid in self._scripts_by_id:
            return self._scripts_by_id.pop(cid)
        if self._scripts_fifo:
            return self._scripts_fifo.pop(0)
        return self.default_script

    def _broker_ts(self) -> int:
        return max(0, self.now_ns + self.clock_skew_ns)

    def _ts_ms(self) -> int:
        return self._broker_ts() // NS_PER_MS

    def _new_position_id(self) -> int:
        pid = self._next_position_id
        self._next_position_id += 1
        return pid

    def _advance_clock(self, ns: int) -> None:
        if ns < 0:
            raise ValueError("time cannot go backwards")
        target = self.now_ns + ns
        # Expire orders in time order, releasing due events as we go.
        while True:
            due = sorted(
                (o.expiry_ns, o.broker_order_id)
                for o in self._orders.values()
                if o.working and o.expiry_ns is not None and o.expiry_ns <= target
            )
            if not due or not self.broker_side_expiry:
                break
            exp_ns, oid = due[0]
            self.now_ns = max(self.now_ns, exp_ns)
            self._flush()
            order = self._orders[oid]
            order.state = OrderState.EXPIRED
            self._emit_batch(
                order, [self._report(order, OrderState.EXPIRED)], order.script.ack_delay_ms
            )
        self.now_ns = target

    # ------------------------------------------------------------------ order handling

    def _volume_ok(self, lots: Decimal) -> bool:
        s = self.spec
        return s.min_lots <= lots <= s.max_lots and lots % s.step_lots == 0

    @staticmethod
    def _stops_ok(side: Side, ref: Decimal, sl: Decimal | None, tp: Decimal | None) -> bool:
        if sl is None or tp is None:
            return False
        if side is Side.BUY:
            return sl < ref < tp
        return tp < ref < sl

    def _validate_locally(self, intent: OrderIntent) -> None:
        """What the real gateway refuses before sending (``TradingNotPermitted``): volume off
        the step or outside min/max, SL/TP on the wrong side of the reference price (limit
        price, or ask/bid for MARKET), and prices with more decimals than the symbol has."""
        why: str | None = None
        ref = intent.limit_price
        if intent.order_type is OrderType.MARKET:
            ref = self.ask if intent.side is Side.BUY else self.bid
        assert ref is not None
        prices = [p for p in (intent.limit_price, intent.sl, intent.tp) if p is not None]
        if not self._volume_ok(intent.lots):
            why = f"volume {intent.lots} off step/min/max"
        elif not self._stops_ok(intent.side, ref, intent.sl, intent.tp):
            why = f"SL/TP on the wrong side of {ref}"
        elif any(-int(p.normalize().as_tuple().exponent) > self.spec.digits for p in prices):
            why = f"price with more than {self.spec.digits} decimals"
        if why is not None:
            raise TradingNotPermittedError(f"place {intent.client_order_id}: {why}")

    def _new_order(self, intent: OrderIntent, script: OrderScript, msg_id: str) -> None:
        cid = intent.client_order_id
        if intent.order_type is OrderType.MARKET:
            ref = self.ask if intent.side is Side.BUY else self.bid
        else:
            assert intent.limit_price is not None
            ref = intent.limit_price
        code: str | None = script.reject
        if code is None and not self.market_open:
            code = "MARKET_CLOSED"
        if code is None and not self._volume_ok(intent.lots):
            code = "TRADING_BAD_VOLUME"
        if code is None and not self._stops_ok(intent.side, ref, intent.sl, intent.tp):
            code = "TRADING_BAD_STOPS"
        if code is None:
            extra = intent.lots * self.spec.contract_size * ref
            needed = self._margin_used(extra_side=intent.side, extra_notional=extra)
            if needed - self._margin_used() > self._free_margin():
                code = "NOT_ENOUGH_MONEY"
        if code is not None:
            self._reject(intent, script, msg_id, code)
            return

        oid = self._next_order_id
        self._next_order_id += 1
        ttl_ns = intent.ttl_ms * NS_PER_MS
        order = _Order(
            broker_order_id=oid,
            client_order_id=cid,
            client_msg_id=msg_id,
            intent=intent,
            side=intent.side,
            order_type=intent.order_type,
            lots=intent.lots,
            price=intent.limit_price,
            sl=intent.sl,
            tp=intent.tp,
            script=script,
            send_ts_ns=self.now_ns,
            expiry_ns=None if intent.order_type is OrderType.MARKET else self.now_ns + ttl_ns,
            chunks=list(script.fills) if script.fills is not None else None,
            sl_distance=abs(ref - intent.sl) if intent.order_type is OrderType.MARKET else None,
            tp_distance=abs(intent.tp - ref) if intent.order_type is OrderType.MARKET else None,
        )
        self._orders[oid] = order
        accepted = self._report(order, OrderState.ACCEPTED).model_copy(
            update={"ack_latency_ms": float(script.ack_delay_ms)}
        )
        if intent.order_type is OrderType.MARKET:
            batch: list[ExecutionReport] = []
            chunks = order.chunks if order.chunks is not None else [order.lots]
            for chunk in chunks:
                lots = min(chunk, order.remaining)
                if lots <= 0:
                    break
                price = self._entry_market_price(order.side, script.slippage)
                batch.append(self._fill(order, lots, price))
            if order.remaining > 0:
                order.state = OrderState.CANCELLED
                batch.append(self._report(order, OrderState.CANCELLED))
            if script.ack_delay_ms == script.fill_delay_ms:
                # One batch, so ``reorder`` can deliver the fill before the ack.
                self._emit_batch(order, [accepted, *batch], script.ack_delay_ms)
            else:
                self._emit_batch(order, [accepted], script.ack_delay_ms)
                self._emit_batch(order, batch, script.fill_delay_ms)
        else:
            self._emit_batch(order, [accepted], script.ack_delay_ms)
            self._try_fill_working(order)

    def _reject(self, intent: OrderIntent, script: OrderScript, msg_id: str, code: str) -> None:
        cid = intent.client_order_id
        if script.reject_via is RejectVia.ORDER_ERROR_UNCORRELATED:
            self.uncorrelated_errors.append((msg_id, code))
            return
        if script.reject_via is RejectVia.ORDER_ERROR:
            exec_id = f"oa:err:{msg_id}:{code}"
        else:
            exec_id = f"oa:ORDER_REJECTED:{cid}:{self._ts_ms()}"
        rep = ExecutionReport(
            client_order_id=cid,
            broker_order_id=None,
            position_id=None,
            state=OrderState.REJECTED,
            filled_lots=Decimal(0),
            fill_price=None,
            ts_ns=self._broker_ts(),
            send_ts_ns=self.now_ns,
            ack_latency_ms=float(script.ack_delay_ms),
            error=f"{code}: rejected by broker",
            exec_id=exec_id,
        )
        self._emit_list([rep], script, script.ack_delay_ms)

    def _entry_market_price(self, side: Side, slippage: Decimal) -> Decimal:
        slip = slippage + self._random_slip()
        return (self.ask + slip if side is Side.BUY else self.bid - slip).quantize(self._point)

    def _exit_price(self, pos_side: Side, slippage: Decimal) -> Decimal:
        # Closing a BUY sells at the bid; closing a SELL buys at the ask.
        return (self.bid - slippage if pos_side is Side.BUY else self.ask + slippage).quantize(
            self._point
        )

    def _random_slip(self) -> Decimal:
        if self.random_slippage_max <= 0:
            return Decimal(0)
        n = int(self.random_slippage_max / self._point)
        return self._rng.randint(0, n) * self._point

    def _try_fill_working(self, order: _Order) -> None:
        if not order.working or order.price is None:
            return
        if order.chunks is not None and not order.chunks:
            return  # scripted liquidity exhausted: keeps working, never fills more
        px = order.price
        if order.order_type is OrderType.LIMIT:
            hit = self.ask <= px if order.side is Side.BUY else self.bid >= px
            price = min(px, self.ask) if order.side is Side.BUY else max(px, self.bid)
        else:  # STOP
            hit = self.ask >= px if order.side is Side.BUY else self.bid <= px
            price = self._entry_market_price(order.side, order.script.slippage)
        if not hit:
            return
        lots = (
            order.remaining if order.chunks is None else min(order.chunks.pop(0), order.remaining)
        )
        self._emit_batch(order, [self._fill(order, lots, price)], order.script.fill_delay_ms)

    def _trigger_orders(self) -> None:
        for _, order in sorted(self._orders.items()):
            if order.order_type is not OrderType.MARKET:
                self._try_fill_working(order)

    def _fill(self, order: _Order, lots: Decimal, price: Decimal) -> ExecutionReport:
        commission = self._commission(lots)
        self.balance -= commission
        if order.position_id is None:
            pid = self._new_position_id()
            sl, tp = order.sl, order.tp
            if order.sl_distance is not None and order.tp_distance is not None:
                # relative SL/TP are anchored to the actual fill (slippage moves them)
                sl = price - order.side.sign * order.sl_distance
                tp = price + order.side.sign * order.tp_distance
            self._positions[pid] = _Position(
                position_id=pid,
                side=order.side,
                lots=lots,
                entry_price=price,
                sl=sl if order.script.attach_sltp else None,
                tp=tp if order.script.attach_sltp else None,
                opened_ts_ns=self.now_ns,
                strategy_id=order.intent.signal.strategy_id if order.intent else None,
                open_client_order_id=order.client_order_id,
                label=order.intent.label if order.intent else None,
                open_commission=commission,
            )
            order.position_id = pid
        else:
            pos = self._positions[order.position_id]
            pos.entry_price = (
                (pos.entry_price * pos.lots + price * lots) / (pos.lots + lots)
            ).quantize(self._point)
            pos.lots += lots
            pos.open_commission += commission
        order.filled += lots
        order.filled_value += lots * price
        order.state = OrderState.FILLED if order.remaining == 0 else OrderState.PARTIALLY_FILLED
        deal_id = self._new_deal(
            order.broker_order_id,
            order.position_id,
            order.side,
            lots,
            price,
            "open",
            "fill",
            commission,
            Decimal(0),
        )
        return self._report(order, order.state, exec_id=f"oa:deal:{deal_id}")

    def _commission(self, lots: Decimal) -> Decimal:
        """Per side: max(rate x lots, min_commission_per_side) (ADR-014)."""
        fee = lots * self.spec.commission_per_lot_side
        if self.spec.min_commission_per_side is not None:
            fee = max(fee, self.spec.min_commission_per_side)
        return fee.quantize(CENT)

    def _new_deal(
        self,
        order_id: int,
        position_id: int,
        side: Side,
        lots: Decimal,
        price: Decimal,
        kind: Literal["open", "close"],
        reason: Literal["fill", "close", "sl", "tp", "stop_out"],
        commission: Decimal,
        pnl: Decimal,
    ) -> int:
        deal_id = self._next_deal_id
        self._next_deal_id += 1
        self.deals.append(
            FakeDeal(
                deal_id,
                order_id,
                position_id,
                side,
                lots,
                price,
                self.now_ns,
                kind,
                reason,
                commission,
                pnl,
                pos.label if (pos := self._positions.get(position_id)) else None,
            )
        )
        return deal_id

    def _report(
        self, order: _Order, state: OrderState, *, exec_id: str | None = None
    ) -> ExecutionReport:
        if exec_id is None:
            kind = {
                OrderState.ACCEPTED: "ORDER_ACCEPTED",
                OrderState.CANCELLED: "ORDER_CANCELLED",
                OrderState.EXPIRED: "ORDER_EXPIRED",
            }[state]
            exec_id = f"oa:{kind}:{order.broker_order_id}:{self._ts_ms()}"
        avg = (order.filled_value / order.filled).quantize(self._point) if order.filled else None
        return ExecutionReport(
            client_order_id=order.client_order_id,
            broker_order_id=order.broker_order_id,
            position_id=order.position_id,
            state=state,
            filled_lots=order.filled,
            fill_price=avg,
            ts_ns=self._broker_ts(),
            send_ts_ns=order.send_ts_ns,
            ack_latency_ms=None,
            error=None,
            exec_id=exec_id,
        )

    # --------------------------------------------------------------- position handling

    def _close(
        self,
        pos: _Position,
        lots: Decimal,
        price: Decimal,
        reason: Literal["close", "sl", "tp", "stop_out"],
    ) -> None:
        cs = self.spec.contract_size
        pnl = ((price - pos.entry_price) * pos.side.sign * lots * cs).quantize(CENT)
        commission = self._commission(lots)
        self.balance += pnl - commission
        oid = self._next_order_id
        self._next_order_id += 1
        deal_id = self._new_deal(
            oid, pos.position_id, pos.side.opposite, lots, price, "close", reason, commission, pnl
        )
        open_comm_share = (pos.open_commission * lots / pos.lots).quantize(CENT)
        pos.closed_lots += lots
        pos.closed_value += lots * price
        pos.closed_pnl += pnl
        pos.closed_costs += commission + open_comm_share
        if lots == pos.lots:  # fully closed: ONE ClosedTrade for the position (ADR-012)
            self.closed_trades.append(
                ClosedTrade(
                    position_id=pos.position_id,
                    strategy_id=pos.strategy_id,
                    side=pos.side,
                    lots=pos.closed_lots,
                    entry=pos.entry_price,
                    exit=(pos.closed_value / pos.closed_lots).quantize(self._point),
                    pnl_gross=pos.closed_pnl,
                    costs=pos.closed_costs,
                    pnl_net=pos.closed_pnl - pos.closed_costs,
                    opened_ts_ns=pos.opened_ts_ns,
                    closed_ts_ns=self.now_ns,
                )
            )
        full = lots == pos.lots
        if full:
            del self._positions[pos.position_id]
            cid = pos.open_client_order_id or uuid.uuid5(
                FAKE_NAMESPACE, f"position:{pos.position_id}"
            )
            state = OrderState.CLOSED
        else:
            pos.open_commission -= open_comm_share
            pos.lots -= lots
            cid = uuid.uuid5(FAKE_NAMESPACE, f"order:{oid}")
            state = OrderState.FILLED
        rep = ExecutionReport(
            client_order_id=cid,
            broker_order_id=oid,
            position_id=pos.position_id,
            state=state,
            filled_lots=lots,
            fill_price=price,
            ts_ns=self._broker_ts(),
            send_ts_ns=None,
            ack_latency_ms=None,
            error="SMART_STOP_OUT" if reason == "stop_out" else None,
            exec_id=f"oa:deal:{deal_id}",
        )
        self._schedule(rep, 0)
        self._emit_account()

    def _trigger_sltp(self) -> None:
        for _, pos in sorted(self._positions.items()):
            if pos.side is Side.BUY:
                sl_hit = pos.sl is not None and self.bid <= pos.sl
                tp_hit = pos.tp is not None and self.bid >= pos.tp
            else:
                sl_hit = pos.sl is not None and self.ask >= pos.sl
                tp_hit = pos.tp is not None and self.ask <= pos.tp
            if sl_hit:
                self._close(pos, pos.lots, self._exit_price(pos.side, self.sl_slippage), "sl")
            elif tp_hit:
                assert pos.tp is not None
                market = self._exit_price(pos.side, Decimal(0))
                price = max(pos.tp, market) if pos.side is Side.BUY else min(pos.tp, market)
                self._close(pos, pos.lots, price, "tp")

    def _smart_stop_out(self) -> None:
        """IC Markets Smart Stop Out: below the stop-out level, partially close the worst
        losing position, one volume step at a time, until the margin level recovers."""
        step = self.spec.step_lots
        while self._positions:
            level = self._margin_level()
            if level is None or level >= self.stop_out_level_pct:
                return
            worst = min(self._positions.values(), key=lambda p: (self._upnl(p), p.position_id))
            before = level
            to_close = Decimal(0)
            while to_close < worst.lots:
                to_close += step
                if self._margin_level_if_reduced(worst, to_close) >= self.stop_out_level_pct:
                    break
            to_close = min(to_close, worst.lots)
            self.stop_outs.append(StopOut(self.now_ns, worst.position_id, to_close, before))
            self._close(worst, to_close, self._exit_price(worst.side, Decimal(0)), "stop_out")

    def _margin_level_if_reduced(self, pos: _Position, lots: Decimal) -> Decimal:
        original = pos.lots
        pos.lots = original - lots
        try:
            if pos.lots == 0:
                saved = self._positions.pop(pos.position_id)
                try:
                    level = self._margin_level()
                finally:
                    self._positions[pos.position_id] = saved
            else:
                level = self._margin_level()
        finally:
            pos.lots = original
        return level if level is not None else Decimal("Infinity")

    def _position_model(self, p: _Position) -> Position:
        return Position(
            position_id=p.position_id,
            side=p.side,
            lots=p.lots,
            entry_price=p.entry_price,
            sl=p.sl,
            tp=p.tp,
            unrealized_pnl=self._upnl(p).quantize(CENT),
            opened_ts_ns=p.opened_ts_ns,
            strategy_id=p.strategy_id,
            label=p.label,
        )

    # -------------------------------------------------------------------- account math

    def _upnl(self, p: _Position) -> Decimal:
        mark = self.bid if p.side is Side.BUY else self.ask
        return (mark - p.entry_price) * p.side.sign * p.lots * self.spec.contract_size

    def _equity(self) -> Decimal:
        return (
            self.balance + sum((self._upnl(p) for p in self._positions.values()), Decimal(0))
        ).quantize(CENT)

    def _margin_for_notional(self, notional: Decimal) -> Decimal:
        tiers = sorted(self.spec.leverage_tiers, key=lambda t: t.notional_upto)
        margin = Decimal(0)
        lower = Decimal(0)
        remaining = notional
        for tier in tiers:
            portion = min(remaining, tier.notional_upto - lower)
            if portion > 0:
                margin += portion / tier.leverage
                remaining -= portion
            lower = tier.notional_upto
            if remaining <= 0:
                break
        if remaining > 0:
            margin += remaining / tiers[-1].leverage
        return margin

    def _margin_used(
        self, *, extra_side: Side | None = None, extra_notional: Decimal = Decimal(0)
    ) -> Decimal:
        cs = self.spec.contract_size
        by_side = {Side.BUY: Decimal(0), Side.SELL: Decimal(0)}
        for p in self._positions.values():
            by_side[p.side] += p.lots * cs * p.entry_price
        if extra_side is not None:
            by_side[extra_side] += extra_notional
        # Hedged accounts margin the larger side only.
        return max(self._margin_for_notional(n) for n in by_side.values()).quantize(CENT)

    def _free_margin(self) -> Decimal:
        return self._equity() - self._margin_used()

    def _margin_level(self) -> Decimal | None:
        used = self._margin_used()
        if not self._positions or used == 0:
            return None
        return (self._equity() / used * 100).quantize(CENT)

    def _account(self) -> AccountState:
        equity = self._equity()
        self.peak_equity = max(self.peak_equity, equity)
        used = self._margin_used()
        return AccountState(
            ts_ns=self.now_ns,
            balance=self.balance,
            equity=equity,
            margin_used=used,
            free_margin=equity - used,
            margin_level_pct=self._margin_level(),
            start_capital=self.start_capital,
            day_start_equity=self.day_start_equity,
            peak_equity=self.peak_equity,
        )

    # ------------------------------------------------------------------ event delivery

    def _emit_account(self) -> None:
        self._schedule(self._account(), 0)

    def _emit_batch(self, order: _Order, batch: list[ExecutionReport], delay_ms: int) -> None:
        self._emit_list(batch, order.script, delay_ms)
        if any(r.state in (OrderState.FILLED, OrderState.PARTIALLY_FILLED) for r in batch):
            self._schedule(self._account(), delay_ms)

    def _emit_list(self, batch: list[ExecutionReport], script: OrderScript, delay_ms: int) -> None:
        items = list(batch)
        if script.reorder == "reverse":
            items.reverse()
        elif script.reorder == "shuffle":
            self._rng.shuffle(items)
        if script.duplicate:
            items = items + list(items)
        for ev in items:
            self._schedule(ev, delay_ms)

    def _schedule(self, event: Event, delay_ms: int) -> None:
        self._seq += 1
        heapq.heappush(
            self._pending, _Pending(self.now_ns + delay_ms * NS_PER_MS, self._seq, event)
        )

    def _flush(self) -> None:
        while self._pending and self._pending[0].due_ns <= self.now_ns:
            ev = heapq.heappop(self._pending).event
            if self.connected:
                self._events.queue.put_nowait(ev)
                self.delivered.append(ev)
            else:
                self.lost_events.append(ev)

    def _after_change(self) -> None:
        self._smart_stop_out()
        self._flush()
