"""Asyncio-native cTrader Open API client (BRIEF §4.2, ADR-002/007/009).

Responsibilities (transport only; auth and the BrokerGateway live above it):

- One persistent TLS connection, TCP_NODELAY, length-prefixed ``ProtoMessage`` frames.
- ``request()``: ``clientMsgId`` correlation with a per-request timeout. Error responses
  (``ProtoOAErrorRes`` / ``ProtoErrorRes``) raise :class:`OpenApiError`.
- ``send()``: fire-and-forget with a ``clientMsgId`` (order requests: results arrive as
  events). Never retried here: BRIEF §12 forbids resending without reconciling first.
- Every inbound message, including correlated responses, is also delivered to listeners,
  so no execution event can be swallowed by a request future.
- Heartbeat: ``ProtoHeartbeatEvent`` whenever nothing was sent for ``heartbeat_s`` (10 s;
  the docs require at least one message every 10 s).
- Liveness: after ``2 x heartbeat_s`` of inbound silence a ``ProtoOAVersionReq`` probe is sent
  (it is answered even before auth); no answer within the request timeout = dead link.
- Reconnect supervisor with exponential backoff + jitter. On every (re)connect the
  ``session_init`` hook runs (application + account auth, then reconciliation by the
  layer above) before the client reports CONNECTED. A ``FatalSessionError`` from the hook
  stops reconnecting (e.g. revoked credentials) and leaves the client DOWN.
- Sliding-window rate limiting: at most 50/s general, 5/s historical (per connection).

Requests made while not connected fail fast with :class:`NotConnected`; callers decide
(the order manager must reconcile, never blindly retry).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import ssl
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any, Final, TypeVar

from google.protobuf.message import Message

from engine.contracts import ConnectionState
from engine.transport import framing
from engine.transport.backoff import Backoff
from engine.transport.errors import (
    ConnectionLost,
    FatalSessionError,
    NotConnected,
    OpenApiError,
    RequestTimeout,
)
from engine.transport.proto import OpenApiCommonMessages_pb2 as common
from engine.transport.proto import OpenApiMessages_pb2 as oa
from engine.transport.ratelimit import RateLimiter

log = logging.getLogger(__name__)

M = TypeVar("M", bound=Message)

# Requests that count against the 5 req/s historical-data limit (docs: "historical data").
HISTORICAL_PAYLOADS: Final = frozenset(
    framing.payload_type_of(cls())
    for cls in (
        oa.ProtoOAGetTrendbarsReq,
        oa.ProtoOAGetTickDataReq,
        oa.ProtoOADealListReq,
        oa.ProtoOADealListByPositionIdReq,
        oa.ProtoOAOrderListReq,
        oa.ProtoOAOrderListByPositionIdReq,
        oa.ProtoOACashFlowHistoryListReq,
    )
)
_ERROR_TYPES: Final = (oa.ProtoOAErrorRes, common.ProtoErrorRes)

__all__ = [
    "ClientSettings",
    "ConnectionLost",
    "FatalSessionError",
    "NotConnected",
    "OpenApiClient",
    "OpenApiError",
    "RequestTimeout",
]


Listener = Callable[[Message, str | None, int], None]
SessionInit = Callable[["OpenApiClient"], Coroutine[Any, Any, None]]
StateListener = Callable[[ConnectionState], None]
Connector = Callable[[], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


@dataclass(frozen=True, slots=True)
class ClientSettings:
    host: str
    port: int
    heartbeat_s: float = 10.0
    request_timeout_s: float = 5.0
    rate_limit_per_s: int = 50
    historical_rate_limit_per_s: int = 5
    initial_backoff_s: float = 0.5
    max_backoff_s: float = 30.0
    jitter: float = 0.2
    connect_timeout_s: float = 15.0
    use_tls: bool = True


def new_client_msg_id() -> str:
    return uuid.uuid4().hex


class OpenApiClient:
    def __init__(
        self,
        settings: ClientSettings,
        *,
        session_init: SessionInit | None = None,
        ssl_context: ssl.SSLContext | None = None,
        connector: Connector | None = None,
        backoff: Backoff | None = None,
        limiter: RateLimiter | None = None,
    ) -> None:
        self.settings = settings
        self._session_init = session_init
        self._ssl = ssl_context
        self._connector = connector or self._open_connection
        self._backoff = backoff or Backoff(
            settings.initial_backoff_s, settings.max_backoff_s, settings.jitter
        )
        self._limiter = limiter or RateLimiter(
            settings.rate_limit_per_s, settings.historical_rate_limit_per_s
        )
        self._listeners: list[Listener] = []
        self._state_listeners: list[StateListener] = []
        self._pending: dict[str, asyncio.Future[Message]] = {}
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ready = asyncio.Event()  # authorised session established
        self._stopped = False
        self._supervisor: asyncio.Task[None] | None = None
        self._last_sent = time.monotonic()
        self._last_recv = time.monotonic()
        self.state = ConnectionState.DOWN
        self.connects = 0  # successful session establishments (metrics/tests)
        self.fatal_error: BaseException | None = None

    # ------------------------------------------------------------------ public API
    def add_listener(self, fn: Listener) -> None:
        """``fn(message, client_msg_id, recv_ts_ns)``; must not block (runs in the reader)."""
        self._listeners.append(fn)

    def remove_listener(self, fn: Listener) -> None:
        with contextlib.suppress(ValueError):
            self._listeners.remove(fn)

    def add_state_listener(self, fn: StateListener) -> None:
        self._state_listeners.append(fn)

    @property
    def connected(self) -> bool:
        return self._ready.is_set()

    async def start(self) -> None:
        if self._supervisor is None:
            self._stopped = False
            self._supervisor = asyncio.create_task(self._supervise(), name="openapi-supervisor")

    async def wait_connected(self, timeout_s: float | None = None) -> None:
        if self.fatal_error is not None:
            raise self.fatal_error
        async with asyncio.timeout(timeout_s):
            await self._ready.wait()
        if self.fatal_error is not None:
            raise self.fatal_error

    async def stop(self) -> None:
        self._stopped = True
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor
            self._supervisor = None
        await self._teardown(ConnectionLost("client stopped"))
        self._set_state(ConnectionState.DOWN)

    def force_reconnect(self, reason: str) -> None:
        """Drop the current socket; the supervisor reconnects and re-runs ``session_init``
        (used when the server invalidates the token or de-authorises the account)."""
        writer = self._writer
        if writer is not None and not writer.is_closing():
            log.warning("openapi forced reconnect: %s", reason)
            writer.close()

    async def request(self, msg: Message, *, timeout_s: float | None = None) -> Message:
        """Send ``msg`` and return the correlated response. Raises OpenApiError on an error
        response, RequestTimeout / ConnectionLost when the outcome is unknown."""
        if not self._ready.is_set():
            raise NotConnected("Open API session is not established")
        return await self._request(msg, timeout_s)

    async def send(self, msg: Message, client_msg_id: str | None = None) -> str:
        """Fire-and-forget with a clientMsgId; responses/events reach the listeners."""
        if not self._ready.is_set():
            raise NotConnected("Open API session is not established")
        cid = client_msg_id or new_client_msg_id()
        await self._limiter.acquire(historical=self._is_historical(msg))
        await self._write(msg, cid)
        return cid

    async def request_during_init(self, msg: Message, *, timeout_s: float | None = None) -> Message:
        """For ``session_init`` hooks only: request before the session is marked ready."""
        if self._writer is None:
            raise NotConnected("no socket")
        return await self._request(msg, timeout_s)

    # ------------------------------------------------------------------ internals
    async def _request(self, msg: Message, timeout_s: float | None) -> Message:
        cid = new_client_msg_id()
        fut: asyncio.Future[Message] = asyncio.get_running_loop().create_future()
        self._pending[cid] = fut
        try:
            await self._limiter.acquire(historical=self._is_historical(msg))
            await self._write(msg, cid)
            try:
                async with asyncio.timeout(timeout_s or self.settings.request_timeout_s):
                    resp = await fut
            except TimeoutError:
                raise RequestTimeout(f"{type(msg).__name__} timed out (cid={cid})") from None
        finally:
            self._pending.pop(cid, None)
        if isinstance(resp, _ERROR_TYPES):
            raise OpenApiError(type(msg).__name__, resp.errorCode, resp.description)
        return resp

    @staticmethod
    def _is_historical(msg: Message) -> bool:
        return framing.payload_type_of(msg) in HISTORICAL_PAYLOADS

    async def _write(self, msg: Message, cid: str | None) -> None:
        writer = self._writer
        if writer is None or writer.is_closing():
            raise ConnectionLost("socket closed")
        writer.write(framing.encode(msg, cid))
        self._last_sent = time.monotonic()
        try:
            await writer.drain()
        except (ConnectionError, OSError) as e:
            raise ConnectionLost(f"write failed: {e!r}") from None

    async def _open_connection(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        s = self.settings
        ctx: ssl.SSLContext | None = None
        if s.use_tls:
            ctx = self._ssl or ssl.create_default_context()
        return await asyncio.open_connection(
            s.host, s.port, ssl=ctx, server_hostname=s.host if ctx else None
        )

    def _set_state(self, state: ConnectionState) -> None:
        if state is self.state:
            return
        self.state = state
        log.info("openapi link %s", state.value)
        for fn in list(self._state_listeners):
            try:
                fn(state)
            except Exception:
                log.exception("state listener failed")

    async def _supervise(self) -> None:
        first = True
        while not self._stopped:
            if not first:
                delay = self._backoff.next_delay()
                log.warning("openapi reconnecting in %.2f s", delay)
                self._set_state(ConnectionState.RECONNECTING)
                await asyncio.sleep(delay)
            first = False
            try:
                await self._run_once()
            except FatalSessionError as e:
                log.error("openapi session init failed fatally: %s", e)
                self.fatal_error = e
                self._ready.set()  # wake waiters so they see the fatal error
                await self._teardown(ConnectionLost(str(e)))
                self._ready.clear()
                self._set_state(ConnectionState.DOWN)
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("openapi connection ended: %r", e)
            await self._teardown(ConnectionLost("connection lost"))

    async def _run_once(self) -> None:
        async with asyncio.timeout(self.settings.connect_timeout_s):
            self._reader, self._writer = await self._connector()
        sock = self._writer.get_extra_info("socket")
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._last_recv = self._last_sent = time.monotonic()
        reader_task = asyncio.create_task(self._read_loop(self._reader), name="openapi-reader")
        keepalive = asyncio.create_task(self._keepalive(), name="openapi-keepalive")
        try:
            if self._session_init is not None:
                init = asyncio.create_task(self._session_init(self))
                done, _ = await asyncio.wait(
                    {init, reader_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if init not in done:
                    init.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await init
                    reader_task.result()  # surfaces the read error
                    raise ConnectionLost("connection closed during session init")
                init.result()  # FatalSessionError / other errors propagate
            self.connects += 1
            self._backoff.reset()
            self._ready.set()
            self._set_state(ConnectionState.CONNECTED)
            done, _ = await asyncio.wait(
                {reader_task, keepalive}, return_when=asyncio.FIRST_COMPLETED
            )
            for t in done:
                t.result()
        finally:
            self._ready.clear()
            for t in (reader_task, keepalive):
                t.cancel()
            for t in (reader_task, keepalive):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        while True:
            try:
                frame = await framing.read_frame(reader)
            except asyncio.IncompleteReadError:
                raise ConnectionLost("server closed the connection") from None
            recv_ns = time.time_ns()
            self._last_recv = time.monotonic()
            msg = frame.message
            if msg is None:
                log.warning("unknown payloadType %s ignored", frame.payload_type)
                continue
            cid = frame.client_msg_id
            if cid is not None:
                fut = self._pending.get(cid)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
            for fn in list(self._listeners):
                try:
                    fn(msg, cid, recv_ns)
                except Exception:
                    log.exception("listener failed for %s", type(msg).__name__)
            if isinstance(msg, oa.ProtoOAClientDisconnectEvent):
                raise ConnectionLost(f"server disconnected the client: {msg.reason}")

    async def _keepalive(self) -> None:
        hb = self.settings.heartbeat_s
        tick = min(1.0, hb / 4)
        while True:
            await asyncio.sleep(tick)
            now = time.monotonic()
            if now - self._last_sent >= hb:
                await self._write(common.ProtoHeartbeatEvent(), None)
            if now - self._last_recv >= 2 * hb:
                try:
                    await self._request(oa.ProtoOAVersionReq(), self.settings.request_timeout_s)
                except RequestTimeout:
                    raise ConnectionLost("liveness probe unanswered: link is dead") from None

    async def _teardown(self, exc: BaseException) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(exc)
        writer, self._writer, self._reader = self._writer, None, None
        if writer is not None:
            writer.close()
            with contextlib.suppress(Exception):
                async with asyncio.timeout(2):
                    await writer.wait_closed()
