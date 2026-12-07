"""Open API ``BrokerGateway`` (ADR-009: data AND orders over the Open API, SL+TP attached).

Behaviour the order manager can rely on (same as the QA fake broker):
- ``place()`` is fire-and-forget: business rejections arrive as REJECTED reports. It raises
  only for local refusals (``TradingNotPermitted``: nothing sent) and transport problems
  (``NotConnected``: nothing sent; ``ConnectionLost``: outcome unknown -> reconcile).
- ``cancel`` / ``close_position`` / ``amend_sltp`` wait for the broker and raise
  ``OpenApiError`` on refusal; their effects also arrive as reports on ``events()``.
- ``events()`` is lossless and de-duplicated by ``exec_id``; ``AccountState`` is emitted
  after every account-affecting event; the periodic refresh (also while flat) belongs to
  ``engine.portfolio.session.BrokerSession``.
- ``AccountState`` baseline fields (start capital, day start, peak) are PLACEHOLDERS equal
  to equity: ``engine.portfolio.Portfolio`` applies the persisted baselines. Never feed raw
  gateway account states to risk.
- ``reconcile()`` is the broker's truth and must be called after every (re)connect before
  any new order (BRIEF §12). ``add_state_listener`` exposes link state for the bus.

Every entry carries SL and TP: LIMIT/STOP orders send absolute prices; MARKET orders send
relative distances (absolute SL/TP are unsupported for MARKET, docs) computed from the
current quote on the order's side. Intents with SL/TP on the wrong side are refused.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from decimal import Decimal
from typing import Final

from google.protobuf.message import Message

from engine.auth.credentials import OpenApiCredentials
from engine.auth.session import OpenApiSession
from engine.auth.tokens import TokenManager
from engine.contracts import (
    AccountState,
    ConnectionState,
    Deal,
    ExecutionReport,
    OrderIntent,
    OrderType,
    Position,
    Side,
    SymbolSpec,
    Tick,
    WorkingOrder,
)
from engine.transport.client import ClientSettings, Connector, OpenApiClient, new_client_msg_id
from engine.transport.convert import (
    EncodingError,
    distance_to_points,
    money,
    ns_to_ms,
    price_from_points,
    price_to_double,
    volume_from_lots,
)
from engine.transport.errors import NotConnected, OpenApiError, TradingNotPermitted
from engine.transport.execution import (
    ExecutionMapper,
    deal_to_contract,
    unrealized_by_position,
)
from engine.transport.history import HistoryDownloader
from engine.transport.proto import OpenApiCommonMessages_pb2 as common
from engine.transport.proto import OpenApiMessages_pb2 as oa
from engine.transport.proto import OpenApiModelMessages_pb2 as model
from engine.transport.spec import SymbolExtras, build_symbol_spec

log = logging.getLogger(__name__)

TICK_QUEUE_SIZE: Final = 4096
MAX_LABEL_LEN: Final = 100  # ProtoOANewOrderReq.label MaxLength
_DEAL_WINDOW_MS: Final = 7 * 86_400_000  # ProtoOADealListReq: to - from <= 1 week
_MAX_DEAL_PAGES: Final = 1000
_FIRST_TICK_WAIT_S: Final = 5.0
_ACCOUNT_EVENT_TYPES: Final = frozenset(
    {
        model.ORDER_FILLED,
        model.ORDER_PARTIAL_FILL,
        model.SWAP,
        model.DEPOSIT_WITHDRAW,
        model.BONUS_DEPOSIT_WITHDRAW,
    }
)


class _TickStream:
    """Bounded per-subscriber queue; drops the OLDEST tick when full (ticks are lossy)."""

    def __init__(self, maxsize: int) -> None:
        self.queue: asyncio.Queue[Tick | None] = asyncio.Queue(maxsize=maxsize)
        self.dropped = 0

    def offer(self, tick: Tick | None) -> None:
        if self.queue.full():
            self.queue.get_nowait()
            self.dropped += 1
        self.queue.put_nowait(tick)


class OpenApiGateway:
    def __init__(
        self,
        settings: ClientSettings,
        creds: OpenApiCredentials,
        tokens: TokenManager,
        *,
        symbol: str,
        allow_live: bool = False,
        connect_timeout_s: float = 30.0,
        clock_ns: Callable[[], int] = time.time_ns,
        connector: Connector | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        if not creds.is_demo and not allow_live:
            raise TradingNotPermitted("live endpoint refused without explicit approval")
        self._symbol = symbol
        self._connect_timeout_s = connect_timeout_s
        self._clock_ns = clock_ns
        self._session = OpenApiSession(creds, tokens, allow_live=allow_live)
        self._client = OpenApiClient(
            settings,
            session_init=self._session_init,
            connector=connector,
            ssl_context=ssl_context,
        )
        self._session.attach(self._client)
        self._client.add_listener(self._on_message)
        self._spec: SymbolSpec | None = None
        self._spec_lock = asyncio.Lock()
        self._extras: SymbolExtras | None = None
        self._mapper: ExecutionMapper | None = None
        self._money_digits = 2
        self._bid: int | None = None
        self._ask: int | None = None
        self._last_tick: Tick | None = None
        self._first_tick = asyncio.Event()
        self._tick_subs: list[_TickStream] = []
        self._events: asyncio.Queue[ExecutionReport | AccountState | None] = asyncio.Queue()
        self._refresh_task: asyncio.Task[None] | None = None
        self._closed = False
        self.crossed_quotes = 0  # quotes with ask < bid, skipped (metrics)

    # ------------------------------------------------------------------ lifecycle
    def add_state_listener(self, fn: Callable[[ConnectionState], None]) -> None:
        self._client.add_state_listener(fn)

    @property
    def connected(self) -> bool:
        return self._client.connected

    @property
    def can_trade(self) -> bool:
        return self._session.can_trade

    @property
    def account_id(self) -> int | None:
        return self._session.account_id

    @property
    def last_tick(self) -> Tick | None:
        return self._last_tick

    async def connect(self) -> None:
        await self._client.start()
        await self._client.wait_connected(self._connect_timeout_s)

    async def close(self) -> None:
        self._closed = True
        for t in (self._refresh_task,):
            if t is not None:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
        await self._client.stop()
        for s in self._tick_subs:
            s.offer(None)
        self._events.put_nowait(None)

    async def _session_init(self, client: OpenApiClient) -> None:
        await self._session(client)
        await self._load_spec(client)
        await self._subscribe_spots(client)

    # ------------------------------------------------------------------ symbol spec
    async def symbol_spec(self, name: str) -> SymbolSpec:
        """Re-fetched from the server on EVERY call while connected (symbol, dynamic
        leverage, commission, schedule, holidays), so a periodic caller sees broker changes.
        While disconnected the last loaded spec is returned (NotConnected if none yet)."""
        if name.upper() != self._symbol.upper():
            raise ValueError(f"gateway is configured for {self._symbol}, not {name}")
        if self._client.connected:
            async with self._spec_lock:
                await self._load_spec(self._client)
        elif self._spec is None:
            raise NotConnected("not connected")
        assert self._spec is not None
        return self._spec

    async def _load_spec(self, client: OpenApiClient) -> None:
        req = client.request_during_init
        acc = self._require_account()
        symbols = await req(oa.ProtoOASymbolsListReq(ctidTraderAccountId=acc))
        assert isinstance(symbols, oa.ProtoOASymbolsListRes)
        light = [s for s in symbols.symbol if s.symbolName.upper() == self._symbol.upper()]
        if not light:
            raise OpenApiError("ProtoOASymbolsListReq", "SYMBOL_NOT_FOUND", self._symbol)
        sym_id = int(light[0].symbolId)
        by_id = await req(oa.ProtoOASymbolByIdReq(ctidTraderAccountId=acc, symbolId=[sym_id]))
        assert isinstance(by_id, oa.ProtoOASymbolByIdRes)
        sym = by_id.symbol[0]
        assets = await req(oa.ProtoOAAssetListReq(ctidTraderAccountId=acc))
        assert isinstance(assets, oa.ProtoOAAssetListRes)
        names = {int(a.assetId): a.name for a in assets.asset}
        trader = await self._trader(req)
        leverage = None
        if sym.HasField("leverageId"):
            lev = await req(
                oa.ProtoOAGetDynamicLeverageByIDReq(
                    ctidTraderAccountId=acc, leverageId=sym.leverageId
                )
            )
            assert isinstance(lev, oa.ProtoOAGetDynamicLeverageByIDRes)
            leverage = lev.leverage
        ref_price: Decimal | None = None
        if sym.commissionType in (model.USD_PER_MILLION_USD, model.PERCENTAGE_OF_VALUE):
            ref_price = await self._reference_mid(client, sym_id, int(sym.digits))
        spec, extras = build_symbol_spec(
            name=light[0].symbolName,
            sym=sym,
            leverage=leverage,
            account_leverage_in_cents=int(trader.leverageInCents)
            if trader.HasField("leverageInCents")
            else None,
            quote_asset=names.get(int(light[0].quoteAssetId), "?"),
            ref_price=ref_price,
            now=dt.datetime.fromtimestamp(self._clock_ns() / 1e9, dt.UTC),
        )
        if self._extras is not None and self._extras.lot_size != extras.lot_size:
            raise OpenApiError("ProtoOASymbolByIdReq", "LOT_SIZE_CHANGED", "restart required")
        self._spec, self._extras = spec, extras
        if self._mapper is None:
            self._mapper = ExecutionMapper(digits=spec.digits, lot_size=extras.lot_size)
        log.info("symbol spec loaded: %s id=%s digits=%s", spec.name, spec.symbol_id, spec.digits)

    async def _reference_mid(self, client: OpenApiClient, sym_id: int, digits: int) -> Decimal:
        if self._bid is None or self._ask is None:
            await self._subscribe_spots(client, sym_id)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_FIRST_TICK_WAIT_S):
                    await self._first_tick.wait()
        if self._bid is None or self._ask is None:
            raise OpenApiError("ProtoOASubscribeSpotsReq", "NO_QUOTE", "no price for spec")
        return (price_from_points(self._bid, digits) + price_from_points(self._ask, digits)) / 2

    async def _subscribe_spots(self, client: OpenApiClient, sym_id: int | None = None) -> None:
        sid = sym_id if sym_id is not None else self._spec_or_raise().symbol_id
        try:
            await client.request_during_init(
                oa.ProtoOASubscribeSpotsReq(
                    ctidTraderAccountId=self._require_account(),
                    symbolId=[sid],
                    subscribeToSpotTimestamp=True,
                )
            )
        except OpenApiError as e:
            if e.error_code != "ALREADY_SUBSCRIBED":
                raise

    # ------------------------------------------------------------------ market data
    def subscribe_ticks(self, symbol_id: int) -> AsyncIterator[Tick]:
        if self._spec is not None and symbol_id != self._spec.symbol_id:
            raise ValueError(f"unknown symbol_id {symbol_id}")
        stream = _TickStream(TICK_QUEUE_SIZE)
        self._tick_subs.append(stream)
        return self._iter_ticks(stream)

    async def _iter_ticks(self, stream: _TickStream) -> AsyncIterator[Tick]:
        try:
            while True:
                tick = await stream.queue.get()
                if tick is None:
                    return
                yield tick
        finally:
            with contextlib.suppress(ValueError):
                self._tick_subs.remove(stream)

    def _on_spot(self, ev: oa.ProtoOASpotEvent, recv_ns: int) -> None:
        spec = self._spec
        if spec is None or ev.symbolId != spec.symbol_id:
            return
        if ev.HasField("bid"):
            self._bid = int(ev.bid)
        if ev.HasField("ask"):
            self._ask = int(ev.ask)
        if not (ev.HasField("bid") or ev.HasField("ask")):
            return  # trendbar-only / session-close-only update
        if self._bid is None or self._ask is None or self._bid <= 0 or self._ask <= 0:
            return
        if self._ask < self._bid:
            self.crossed_quotes += 1
            return
        ts_ns = ev.timestamp * 1_000_000 if ev.HasField("timestamp") else recv_ns
        tick = Tick(
            ts_ns=ts_ns,
            recv_ts_ns=recv_ns,
            bid=price_from_points(self._bid, spec.digits),
            ask=price_from_points(self._ask, spec.digits),
        )
        self._last_tick = tick
        self._first_tick.set()
        for s in self._tick_subs:
            s.offer(tick)

    # ------------------------------------------------------------------ account
    async def _trader(self, req: Callable[[Message], Awaitable[Message]]) -> model.ProtoOATrader:
        res = await req(oa.ProtoOATraderReq(ctidTraderAccountId=self._require_account()))
        assert isinstance(res, oa.ProtoOATraderRes)
        self._money_digits = (
            int(res.trader.moneyDigits) if res.trader.HasField("moneyDigits") else 2
        )
        return res.trader

    async def account_state(self) -> AccountState:
        acc = self._require_account()
        trader = await self._trader(self._client.request)
        rec = await self._client.request(oa.ProtoOAReconcileReq(ctidTraderAccountId=acc))
        assert isinstance(rec, oa.ProtoOAReconcileRes)
        upnl = await self._unrealized()
        balance = money(trader.balance, self._money_digits)
        margin_used = sum(
            (
                money(
                    p.usedMargin, p.moneyDigits if p.HasField("moneyDigits") else self._money_digits
                )
                for p in rec.position
                if p.HasField("usedMargin")
            ),
            Decimal(0),
        )
        equity = balance + sum(upnl.values(), Decimal(0))
        now = self._clock_ns()
        # Baselines (start capital, day start, peak) are owned by the portfolio, which
        # overwrites these placeholders before anything is published (Wave 2 design).
        return AccountState(
            ts_ns=now,
            balance=balance,
            equity=equity,
            margin_used=margin_used,
            free_margin=equity - margin_used,
            margin_level_pct=(equity / margin_used * 100) if margin_used > 0 else None,
            start_capital=equity,
            day_start_equity=equity,
            peak_equity=equity,
        )

    async def _unrealized(self) -> dict[int, Decimal]:
        res = await self._client.request(
            oa.ProtoOAGetPositionUnrealizedPnLReq(ctidTraderAccountId=self._require_account())
        )
        assert isinstance(res, oa.ProtoOAGetPositionUnrealizedPnLRes)
        return unrealized_by_position(res)

    async def expected_margin(self, symbol_id: int, lots: Decimal) -> Decimal:
        spec, extras = self._spec_or_raise(), self._extras_or_raise()
        if symbol_id != spec.symbol_id:
            raise ValueError(f"unknown symbol_id {symbol_id}")
        volume = volume_from_lots(lots, extras.lot_size, extras.step_volume)
        res = await self._client.request(
            oa.ProtoOAExpectedMarginReq(
                ctidTraderAccountId=self._require_account(), symbolId=symbol_id, volume=[volume]
            )
        )
        assert isinstance(res, oa.ProtoOAExpectedMarginRes)
        if not res.margin:
            raise OpenApiError("ProtoOAExpectedMarginReq", "NO_MARGIN", "empty response")
        m = res.margin[0]
        digits = int(res.moneyDigits) if res.HasField("moneyDigits") else self._money_digits
        return max(money(m.buyMargin, digits), money(m.sellMargin, digits))

    def _schedule_account_refresh(self) -> None:
        if self._closed or (self._refresh_task is not None and not self._refresh_task.done()):
            return
        self._refresh_task = asyncio.create_task(self._emit_account())

    async def _emit_account(self) -> None:
        await asyncio.sleep(0.05)  # coalesce bursts (fill + position + deal events)
        try:
            state = await self.account_state()
        except (ConnectionError, TimeoutError, OpenApiError) as e:
            log.warning("account refresh failed: %r", e)
            return
        self._events.put_nowait(state)

    # ------------------------------------------------------------------ orders
    def _validate(self, intent: OrderIntent) -> Decimal:
        """Return the reference price (limit/stop price, or the current quote on the order's
        side for MARKET). Raise TradingNotPermitted when the order must not be sent."""
        if not self._session.can_trade:
            raise TradingNotPermitted("token has no trading scope (SCOPE_VIEW)")
        if intent.sl is None or intent.tp is None or intent.sl <= 0 or intent.tp <= 0:
            raise TradingNotPermitted("every entry needs SL and TP (BRIEF §12)")
        tick = self._last_tick
        if intent.order_type is OrderType.MARKET:
            if tick is None:
                raise TradingNotPermitted("no quote: cannot derive relative SL/TP for MARKET")
            ref = tick.ask if intent.side is Side.BUY else tick.bid
        else:
            assert intent.limit_price is not None
            ref = intent.limit_price
        if intent.side is Side.BUY and not intent.sl < ref < intent.tp:
            raise TradingNotPermitted(f"BUY needs sl < {ref} < tp (sl={intent.sl}, tp={intent.tp})")
        if intent.side is Side.SELL and not intent.tp < ref < intent.sl:
            raise TradingNotPermitted(
                f"SELL needs tp < {ref} < sl (sl={intent.sl}, tp={intent.tp})"
            )
        return ref

    def build_order(self, intent: OrderIntent, now_ms: int) -> oa.ProtoOANewOrderReq:
        """The exact wire request for ``intent`` (public for tests and dry runs)."""
        spec, extras = self._spec_or_raise(), self._extras_or_raise()
        ref = self._validate(intent)
        try:
            volume = volume_from_lots(intent.lots, extras.lot_size, extras.step_volume)
        except EncodingError as e:
            raise TradingNotPermitted(str(e)) from None
        if len(intent.label) > MAX_LABEL_LEN:
            # never truncate: reconciliation attributes positions by exact label (ADR-014)
            raise TradingNotPermitted(f"label longer than {MAX_LABEL_LEN} characters")
        if not spec.min_lots <= intent.lots <= spec.max_lots:
            raise TradingNotPermitted(
                f"{intent.lots} lots outside [{spec.min_lots}, {spec.max_lots}]"
            )
        req = oa.ProtoOANewOrderReq(
            ctidTraderAccountId=self._require_account(),
            symbolId=spec.symbol_id,
            tradeSide=model.BUY if intent.side is Side.BUY else model.SELL,
            volume=volume,
            clientOrderId=str(intent.client_order_id),
            label=intent.label,
            comment=intent.signal.strategy_id[:512],
        )
        try:
            if intent.order_type is OrderType.MARKET:
                req.orderType = model.MARKET
                req.relativeStopLoss = distance_to_points(abs(ref - intent.sl))
                req.relativeTakeProfit = distance_to_points(abs(intent.tp - ref))
            else:
                assert intent.limit_price is not None
                px = price_to_double(intent.limit_price, spec.digits)
                if intent.order_type is OrderType.LIMIT:
                    req.orderType = model.LIMIT
                    req.limitPrice = px
                else:
                    req.orderType = model.STOP
                    req.stopPrice = px
                req.stopLoss = price_to_double(intent.sl, spec.digits)
                req.takeProfit = price_to_double(intent.tp, spec.digits)
                req.timeInForce = model.GOOD_TILL_DATE
                req.expirationTimestamp = now_ms + intent.ttl_ms
        except EncodingError as e:
            raise TradingNotPermitted(str(e)) from None
        return req

    async def place(self, intent: OrderIntent) -> None:
        if not self._client.connected:
            raise NotConnected("not connected")
        now_ns = self._clock_ns()
        req = self.build_order(intent, ns_to_ms(now_ns))
        mapper = self._mapper_or_raise()
        cid = new_client_msg_id()
        mapper.record_send(intent.client_order_id, cid, now_ns)
        await self._client.send(req, cid)

    async def _order_request(self, msg: Message) -> None:
        res = await self._client.request(msg)
        if isinstance(res, oa.ProtoOAOrderErrorEvent):
            raise OpenApiError(type(msg).__name__, res.errorCode, res.description)
        if isinstance(res, oa.ProtoOAExecutionEvent) and res.executionType in (
            model.ORDER_REJECTED,
            model.ORDER_CANCEL_REJECTED,
        ):
            raise OpenApiError(type(msg).__name__, res.errorCode or "REJECTED", "")

    async def cancel(self, broker_order_id: int) -> None:
        await self._order_request(
            oa.ProtoOACancelOrderReq(
                ctidTraderAccountId=self._require_account(), orderId=broker_order_id
            )
        )

    async def close_position(self, position_id: int, lots: Decimal | None = None) -> None:
        extras = self._extras_or_raise()
        if lots is None:
            positions, _ = await self.reconcile()
            match = [p for p in positions if p.position_id == position_id]
            if not match:
                raise OpenApiError(
                    "ProtoOAClosePositionReq", "POSITION_NOT_FOUND", str(position_id)
                )
            lots = match[0].lots
        try:
            volume = volume_from_lots(lots, extras.lot_size, extras.step_volume)
        except EncodingError as e:
            raise TradingNotPermitted(str(e)) from None
        await self._order_request(
            oa.ProtoOAClosePositionReq(
                ctidTraderAccountId=self._require_account(), positionId=position_id, volume=volume
            )
        )

    async def amend_sltp(self, position_id: int, sl: Decimal, tp: Decimal) -> None:
        if sl <= 0 or tp <= 0 or sl == tp:
            raise TradingNotPermitted("amend needs distinct positive SL and TP")
        spec = self._spec_or_raise()
        try:
            req = oa.ProtoOAAmendPositionSLTPReq(
                ctidTraderAccountId=self._require_account(),
                positionId=position_id,
                stopLoss=price_to_double(sl, spec.digits),
                takeProfit=price_to_double(tp, spec.digits),
            )
        except EncodingError as e:
            raise TradingNotPermitted(str(e)) from None
        await self._order_request(req)

    async def reconcile(self) -> tuple[list[Position], list[WorkingOrder]]:
        mapper = self._mapper_or_raise()
        rec = await self._client.request(
            oa.ProtoOAReconcileReq(ctidTraderAccountId=self._require_account())
        )
        assert isinstance(rec, oa.ProtoOAReconcileRes)
        spec = self._spec_or_raise()
        upnl = await self._unrealized() if len(rec.position) else {}
        positions = [
            mapper.position(p, upnl.get(int(p.positionId), Decimal(0)))
            for p in rec.position
            if p.tradeData.symbolId == spec.symbol_id
            and p.positionStatus == model.POSITION_STATUS_OPEN
        ]
        orders = [
            wo
            for o in rec.order
            if o.tradeData.symbolId == spec.symbol_id
            and (wo := mapper.working_order(o)) is not None
        ]
        return positions, orders

    async def deals_since(self, ts_ns: int) -> list[Deal]:
        """Filled deals of the configured symbol executed at or after ``ts_ns``, chronological
        (ADR-017). ``ProtoOADealListReq`` is a historical request (5 req/s limiter): queried
        in 1-week windows (server limit), paged on ``hasMore``, de-duplicated by deal id."""
        spec, extras = self._spec_or_raise(), self._extras_or_raise()
        acc = self._require_account()
        now_ms = ns_to_ms(self._clock_ns())
        found: dict[int, model.ProtoOADeal] = {}
        lo_w = max(0, ns_to_ms(ts_ns))
        windows: list[tuple[int, int]] = []
        while lo_w <= now_ms:
            hi_w = min(now_ms, lo_w + _DEAL_WINDOW_MS)
            windows.append((lo_w, hi_w))
            lo_w = hi_w + 1
        pages = 0
        while windows and pages < _MAX_DEAL_PAGES:
            lo, hi = windows.pop()
            pages += 1
            res = await self._client.request(
                oa.ProtoOADealListReq(ctidTraderAccountId=acc, fromTimestamp=lo, toTimestamp=hi)
            )
            assert isinstance(res, oa.ProtoOADealListRes)
            new = [d for d in res.deal if int(d.dealId) not in found]
            for d in res.deal:
                found[int(d.dealId)] = d
            if res.hasMore and new:
                # Which end a truncated page returns is not documented: explore both sides
                # of it (inclusive, de-duplicated by deal id). A side that brings nothing new
                # stops, so this terminates.
                stamps = [int(d.executionTimestamp) for d in res.deal]
                windows.append((lo, min(stamps)))
                windows.append((max(stamps), hi))
        if windows:
            log.error("deal history truncated after %d pages", pages)
        deals = [
            deal_to_contract(d, digits=spec.digits, lot_size=extras.lot_size)
            for d in found.values()
            if int(d.symbolId) == spec.symbol_id
            and d.dealStatus in (model.FILLED, model.PARTIALLY_FILLED)
            and int(d.executionTimestamp) >= ns_to_ms(ts_ns)
        ]
        return sorted(deals, key=lambda d: (d.ts_ns, d.deal_id))

    def history(self) -> HistoryDownloader:
        """Historical ticks/trendbars for the configured symbol (5 req/s limiter applies)."""
        spec = self._spec_or_raise()
        return HistoryDownloader(
            self._client.request, self._require_account(), spec.symbol_id, spec.digits
        )

    # ------------------------------------------------------------------ events
    def events(self) -> AsyncIterator[ExecutionReport | AccountState]:
        return self._iter_events()

    async def _iter_events(self) -> AsyncIterator[ExecutionReport | AccountState]:
        while True:
            item = await self._events.get()
            if item is None:
                return
            yield item

    def _emit(self, report: ExecutionReport | None) -> None:
        if report is None or self._mapper is None:
            return
        if report.exec_id is not None and self._mapper.is_duplicate(report.exec_id):
            return
        self._events.put_nowait(report)

    def _on_message(self, msg: Message, cid: str | None, recv_ns: int) -> None:
        if isinstance(msg, oa.ProtoOASpotEvent):
            self._on_spot(msg, recv_ns)
            return
        mapper = self._mapper
        if mapper is None:
            return
        if isinstance(msg, oa.ProtoOAExecutionEvent):
            self._emit(mapper.on_execution(msg, recv_ns))
            if msg.executionType in _ACCOUNT_EVENT_TYPES:
                self._schedule_account_refresh()
        elif isinstance(msg, oa.ProtoOAOrderErrorEvent):
            self._emit(
                mapper.placement_rejected(
                    cid,
                    msg.errorCode,
                    msg.description,
                    recv_ns,
                    order_id=int(msg.orderId) if msg.HasField("orderId") else None,
                    position_id=int(msg.positionId) if msg.HasField("positionId") else None,
                )
            )
        elif isinstance(msg, oa.ProtoOAErrorRes | common.ProtoErrorRes):
            self._emit(mapper.placement_rejected(cid, msg.errorCode, msg.description, recv_ns))
        elif isinstance(msg, oa.ProtoOATraderUpdatedEvent | oa.ProtoOAMarginChangedEvent):
            self._schedule_account_refresh()

    # ------------------------------------------------------------------ helpers
    def _require_account(self) -> int:
        acc = self._session.account_id
        if acc is None:
            raise NotConnected("no authorised account yet")
        return acc

    def _spec_or_raise(self) -> SymbolSpec:
        if self._spec is None:
            raise NotConnected("symbol spec not loaded yet")
        return self._spec

    def _extras_or_raise(self) -> SymbolExtras:
        if self._extras is None:
            raise NotConnected("symbol spec not loaded yet")
        return self._extras

    def _mapper_or_raise(self) -> ExecutionMapper:
        if self._mapper is None:
            raise NotConnected("symbol spec not loaded yet")
        return self._mapper
