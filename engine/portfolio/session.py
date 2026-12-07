"""Broker session: connect, reconcile, pump events, reconnect (T2.2).

``ready`` (= connected AND reconciled, ADR-011) gates every new order. It becomes True only
after a successful reconcile following each (re)connect, and False as soon as a connection
problem is seen anywhere (a gateway request raising ``NotConnected`` / ``ConnectionLost`` /
``RequestTimeout``, or the real gateway's link-state listener).

Works with both gateways: the QA fake needs an explicit ``connect()`` after a drop; the real
``OpenApiGateway`` reconnects by itself (``connect()`` then just waits for the session) and
reports link changes through ``add_state_listener``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections.abc import Callable
from typing import Final

from engine.bus import Bus
from engine.config import ReconnectConfig
from engine.contracts import (
    AccountState,
    BrokerGateway,
    ConnectionState,
    ConnectionStatus,
    ExecutionReport,
    Topic,
)
from engine.orders.manager import OrderManager
from engine.portfolio.portfolio import Portfolio
from engine.transport.errors import BrokerError, ConnectionLost, FatalSessionError, OpenApiError

log = logging.getLogger(__name__)

_RECONCILE_DEBOUNCE_S: Final = 0.05
_REFRESH_AFTER_REPORT_S: Final = 0.1
_RESTREAM_S: Final = 0.1


class BrokerSession:
    def __init__(
        self,
        gateway: BrokerGateway,
        order_manager: OrderManager,
        portfolio: Portfolio,
        bus: Bus,
        *,
        reconnect: ReconnectConfig | None = None,
        clock_ns: Callable[[], int] = time.time_ns,
        rng: random.Random | None = None,
        account_refresh_s: float = 1.0,
    ) -> None:
        self._gw = gateway
        self._om = order_manager
        self._pf = portfolio
        self._bus = bus
        self._clock = clock_ns
        self._rc = reconnect or ReconnectConfig(initial_backoff_s=0.5, max_backoff_s=30, jitter=0.2)
        self._rng = rng or random.Random()
        self._account_refresh_s = account_refresh_s
        self._tasks: list[asyncio.Task[None]] = []
        self._reconcile_wanted = asyncio.Event()
        self._reconnect_wanted = asyncio.Event()
        self._stopped = False
        self.ready = False
        self.reconciles = 0
        self.reconnects = 0
        self.last_error: BaseException | None = None
        # wiring
        order_manager.set_portfolio(portfolio)
        order_manager.request_reconcile = self.request_reconcile
        order_manager.on_connection_error = self.connection_error
        portfolio.expected_labels = order_manager.expected_labels
        portfolio.is_own_order = order_manager.orders.__contains__
        portfolio.intent_for = order_manager.intent_for
        portfolio.deal_source = gateway.deals_since
        portfolio.on_unprotected = self._schedule_protect
        add_listener = getattr(gateway, "add_state_listener", None)
        if callable(add_listener):
            add_listener(self._on_link_state)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        """Connect and reconcile (raises on failure), then start the background loops."""
        await self._gw.connect()
        await self._reconcile_now("startup")
        self._tasks = [
            asyncio.create_task(self._pump(), name="session-pump"),
            asyncio.create_task(self._reconcile_loop(), name="session-reconcile"),
            asyncio.create_task(self._reconnect_loop(), name="session-reconnect"),
            asyncio.create_task(self._om.run(), name="orders-timers"),
            asyncio.create_task(self._account_loop(), name="session-account"),
        ]

    async def stop(self) -> None:
        self._stopped = True
        self._set_ready(False, ConnectionState.DOWN)
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks = []
        await self._om.tasks.cancel_all()
        await self._pf.tasks.cancel_all()
        with contextlib.suppress(Exception):
            await self._gw.close()

    # ------------------------------------------------------------------ requests
    def request_reconcile(self, reason: str) -> None:
        log.info("reconcile requested: %s", reason)
        self._reconcile_wanted.set()

    def connection_error(self, exc: BaseException) -> None:
        """Called by anything that saw the link fail. Blocks orders until reconciled."""
        if self._stopped:
            return
        self.last_error = exc
        if self.ready:
            log.warning("connection problem: %r", exc)
        self._set_ready(False, ConnectionState.RECONNECTING)
        self._reconnect_wanted.set()

    def _on_link_state(self, state: ConnectionState) -> None:
        if self._stopped:
            return
        if state is ConnectionState.CONNECTED:
            # the real gateway reconnected by itself: reconcile before trading again
            self._reconnect_wanted.set()
        else:
            self._set_ready(False, state)

    def _set_ready(self, ready: bool, state: ConnectionState) -> None:
        changed = ready != self.ready
        self.ready = ready
        self._om.ready = ready
        if not ready:
            self._pf.mark_disconnected()
        if changed or not ready:
            self._bus.publish(Topic.CONNECTION, ConnectionStatus(state=state, ts_ns=self._clock()))

    # ------------------------------------------------------------------ reconcile
    async def _reconcile_now(self, reason: str) -> None:
        positions, working = await self._gw.reconcile()
        self._pf.apply_snapshot(positions, working)
        self._om.on_reconciled(positions, working)
        for rep in await self._om.resolve_from_deals():  # ADR-017: outage-only trades
            if self._om.on_report(rep):
                self._pf.on_report(rep)
        self._pf.on_account(await self._gw.account_state())
        self.reconciles += 1
        log.info(
            "reconciled (%s): %d positions, %d working orders", reason, len(positions), len(working)
        )
        if not self.ready:
            self._set_ready(True, ConnectionState.CONNECTED)

    async def _reconcile_loop(self) -> None:
        while True:
            await self._reconcile_wanted.wait()
            await asyncio.sleep(_RECONCILE_DEBOUNCE_S)
            self._reconcile_wanted.clear()
            if not self.ready and self._reconnect_wanted.is_set():
                continue  # the reconnect loop reconciles itself
            try:
                await self._reconcile_now("requested")
            except OpenApiError as e:  # refused (e.g. rate limit): retry shortly, link is fine
                log.warning("reconcile refused (%s); retrying", e.error_code)
                asyncio.get_running_loop().call_later(1.0, self.request_reconcile, "retry")
            except (BrokerError, ConnectionError, TimeoutError) as e:
                self.connection_error(e)

    async def _reconnect_loop(self) -> None:
        attempt = 0
        while True:
            await self._reconnect_wanted.wait()
            self._reconnect_wanted.clear()
            while not self._stopped:
                try:
                    await self._gw.connect()
                    await self._reconcile_now("reconnect")
                    self.reconnects += 1
                    attempt = 0
                    break
                except FatalSessionError as e:
                    log.critical("broker session cannot be re-established: %s", e)
                    self._set_ready(False, ConnectionState.DOWN)
                    self.last_error = e
                    return
                except (BrokerError, ConnectionError, TimeoutError) as e:
                    self.last_error = e
                    self._set_ready(False, ConnectionState.RECONNECTING)
                    base = min(
                        self._rc.max_backoff_s, self._rc.initial_backoff_s * 2 ** min(attempt, 16)
                    )
                    delay = base * (1 + self._rng.uniform(-self._rc.jitter, self._rc.jitter))
                    attempt += 1
                    log.warning("reconnect failed (%r); retrying in %.2f s", e, delay)
                    await asyncio.sleep(delay)

    async def _account_loop(self) -> None:
        """Keep ``account`` fresh even while flat (the risk engine refuses entries on a stale
        account): one refresh per ``account_refresh_s`` (3 requests, well inside 50 req/s)."""
        while True:
            await asyncio.sleep(self._account_refresh_s)
            if not self.ready:
                continue
            try:
                self._pf.on_account(await self._gw.account_state())
            except OpenApiError as e:  # the broker answered: the link is fine
                log.warning("account refresh refused: %s", e)
            except (BrokerError, ConnectionError, TimeoutError) as e:
                self.connection_error(e)

    # ------------------------------------------------------------------ events
    async def _pump(self) -> None:
        """Consume the gateway's event stream; if it ends while the session is running (the
        gateway closed or replaced its session), treat it as a lost link: the reconnect loop
        re-establishes and reconciles, and the new stream is read."""
        while not self._stopped:
            await self._pump_once()
            if self._stopped:
                return
            log.warning("broker event stream ended; reconnecting")
            self.connection_error(ConnectionLost("event stream ended"))
            await asyncio.sleep(_RESTREAM_S)

    async def _pump_once(self) -> None:
        refresh: asyncio.TimerHandle | None = None
        loop = asyncio.get_running_loop()
        async for ev in self._gw.events():
            try:
                if isinstance(ev, ExecutionReport):
                    if self._om.on_report(ev):
                        self._pf.on_report(ev)
                        if ev.position_id is not None and (refresh is None or refresh.cancelled()):
                            refresh = loop.call_later(
                                _REFRESH_AFTER_REPORT_S, self.request_reconcile, "position change"
                            )
                elif isinstance(ev, AccountState):
                    self._pf.on_account(ev)
            except Exception:
                log.exception("failed to process broker event %r", ev)

    def _schedule_protect(self, position: object) -> None:
        from engine.contracts import Position

        if isinstance(position, Position):
            self._om.tasks.spawn(self._om.protect(position), name=f"protect-{position.position_id}")
