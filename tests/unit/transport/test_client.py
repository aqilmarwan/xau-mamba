from __future__ import annotations

import asyncio
import shutil
import ssl
import subprocess
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from google.protobuf.message import Message

from engine.contracts import ConnectionState
from engine.transport.backoff import Backoff
from engine.transport.client import (
    ClientSettings,
    ConnectionLost,
    FatalSessionError,
    NotConnected,
    OpenApiClient,
    OpenApiError,
    RequestTimeout,
)
from engine.transport.proto import OpenApiCommonMessages_pb2 as common
from engine.transport.proto import OpenApiMessages_pb2 as oa
from tests.unit.transport.fake_server import FakeOpenApiServer


def settings(port: int, **kw: float | bool) -> ClientSettings:
    base: dict[str, float | bool] = {
        "heartbeat_s": 10.0,
        "request_timeout_s": 1.0,
        "initial_backoff_s": 0.01,
        "max_backoff_s": 0.05,
        "jitter": 0.0,
        "use_tls": False,
    }
    base.update(kw)
    return ClientSettings(host="127.0.0.1", port=port, **base)  # type: ignore[arg-type]


async def wait_until(pred: Callable[[], bool], timeout_s: float = 10.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not pred():  # noqa: ASYNC110 - polls arbitrary test predicates
            await asyncio.sleep(0.005)


@pytest.fixture
async def server() -> AsyncIterator[FakeOpenApiServer]:
    s = FakeOpenApiServer()
    await s.start()
    yield s
    await s.close()


async def app_auth(client: OpenApiClient) -> None:
    await client.request_during_init(oa.ProtoOAApplicationAuthReq(clientId="id", clientSecret="s"))


@pytest.fixture
async def client(server: FakeOpenApiServer) -> AsyncIterator[OpenApiClient]:
    c = OpenApiClient(settings(server.port), session_init=app_auth)
    await c.start()
    await c.wait_connected(10)
    yield c
    await c.stop()


async def test_request_response_correlation(client: OpenApiClient) -> None:
    res = await client.request(oa.ProtoOAVersionReq())
    assert isinstance(res, oa.ProtoOAVersionRes)
    assert res.version == "102"


async def test_out_of_order_responses_are_matched_by_client_msg_id(
    server: FakeOpenApiServer, client: OpenApiClient
) -> None:
    held: list[tuple[int, str | None]] = []
    both_in = asyncio.Event()

    def symbols(m: Message, cid: str | None) -> list[tuple[Message, str | None]] | None:
        held.append((m.ctidTraderAccountId, cid))  # type: ignore[attr-defined]
        if len(held) < 2:
            return None
        both_in.set()
        # answer in reverse order
        return [(oa.ProtoOASymbolsListRes(ctidTraderAccountId=acc), c) for acc, c in reversed(held)]

    server.handlers[oa.ProtoOASymbolsListReq] = symbols
    r1, r2 = await asyncio.gather(
        client.request(oa.ProtoOASymbolsListReq(ctidTraderAccountId=1)),
        client.request(oa.ProtoOASymbolsListReq(ctidTraderAccountId=2)),
    )
    assert r1.ctidTraderAccountId == 1  # type: ignore[attr-defined]
    assert r2.ctidTraderAccountId == 2  # type: ignore[attr-defined]


async def test_error_response_raises_open_api_error(
    server: FakeOpenApiServer, client: OpenApiClient
) -> None:
    server.handlers[oa.ProtoOATraderReq] = lambda _m, cid: [
        (oa.ProtoOAErrorRes(errorCode="CH_ACCESS_TOKEN_INVALID", description="bad"), cid)
    ]
    with pytest.raises(OpenApiError) as ei:
        await client.request(oa.ProtoOATraderReq(ctidTraderAccountId=1))
    assert ei.value.error_code == "CH_ACCESS_TOKEN_INVALID"


async def test_timeout_then_late_response_reaches_listeners(
    server: FakeOpenApiServer, client: OpenApiClient
) -> None:
    seen: list[tuple[Message, str | None]] = []
    client.add_listener(lambda m, cid, _t: seen.append((m, cid)))
    cids: list[str | None] = []
    server.handlers[oa.ProtoOASymbolsListReq] = lambda _m, cid: (cids.append(cid), None)[1]
    with pytest.raises(RequestTimeout):
        await client.request(oa.ProtoOASymbolsListReq(ctidTraderAccountId=1), timeout_s=0.1)
    # The server answers late: the client must not crash and listeners still see it.
    await server.push(oa.ProtoOASymbolsListRes(ctidTraderAccountId=1), cids[0])
    await wait_until(
        lambda: any(isinstance(m, oa.ProtoOASymbolsListRes) and c == cids[0] for m, c in seen)
    )
    assert client.connected


async def test_responses_are_also_delivered_to_listeners(client: OpenApiClient) -> None:
    seen: list[Message] = []
    client.add_listener(lambda m, _cid, _t: seen.append(m))
    await client.request(oa.ProtoOAVersionReq())
    await wait_until(lambda: any(isinstance(m, oa.ProtoOAVersionRes) for m in seen))


async def test_duplicate_response_does_not_break_correlation(
    server: FakeOpenApiServer, client: OpenApiClient
) -> None:
    seen: list[Message] = []
    client.add_listener(lambda m, _cid, _t: seen.append(m))
    server.handlers[oa.ProtoOAVersionReq] = lambda _m, cid: [
        (oa.ProtoOAVersionRes(version="102"), cid),
        (oa.ProtoOAVersionRes(version="102"), cid),
    ]
    res = await client.request(oa.ProtoOAVersionReq())
    assert isinstance(res, oa.ProtoOAVersionRes)
    await wait_until(lambda: sum(isinstance(m, oa.ProtoOAVersionRes) for m in seen) == 2)
    assert (await client.request(oa.ProtoOAVersionReq())).version == "102"  # type: ignore[attr-defined]


async def test_send_is_fire_and_forget_with_client_msg_id(
    server: FakeOpenApiServer, client: OpenApiClient
) -> None:
    cid = await client.send(oa.ProtoOAVersionReq(), "order-123")
    assert cid == "order-123"
    await wait_until(lambda: any(c == "order-123" for _, c in server.received))


async def test_disconnect_mid_request_fails_pending_and_reconnects(
    server: FakeOpenApiServer, client: OpenApiClient
) -> None:
    states: list[ConnectionState] = []
    client.add_state_listener(states.append)
    server.handlers[oa.ProtoOATraderReq] = lambda _m, _cid: None  # never answers
    task = asyncio.create_task(client.request(oa.ProtoOATraderReq(ctidTraderAccountId=1)))
    await wait_until(lambda: server.count(oa.ProtoOATraderReq) == 1)
    await server.drop_all()
    with pytest.raises(ConnectionLost):
        await task
    await wait_until(lambda: client.connects == 2)
    assert ConnectionState.RECONNECTING in states
    assert states[-1] is ConnectionState.CONNECTED
    # session_init ran again on the new connection
    assert server.count(oa.ProtoOAApplicationAuthReq) == 2
    assert (await client.request(oa.ProtoOAVersionReq())).version == "102"  # type: ignore[attr-defined]


async def test_request_while_disconnected_fails_fast(server: FakeOpenApiServer) -> None:
    c = OpenApiClient(settings(server.port))
    with pytest.raises(NotConnected):
        await c.request(oa.ProtoOAVersionReq())
    with pytest.raises(NotConnected):
        await c.send(oa.ProtoOAVersionReq())
    assert server.received == []


async def test_server_client_disconnect_event_triggers_reconnect(
    server: FakeOpenApiServer, client: OpenApiClient
) -> None:
    await server.push(oa.ProtoOAClientDisconnectEvent(reason="maintenance"))
    await wait_until(lambda: client.connects == 2)


async def test_heartbeat_sent_when_idle(server: FakeOpenApiServer) -> None:
    c = OpenApiClient(settings(server.port, heartbeat_s=0.2))
    await c.start()
    await c.wait_connected(10)
    try:
        await wait_until(lambda: server.count(common.ProtoHeartbeatEvent) >= 2, 10)
    finally:
        await c.stop()


async def test_dead_link_detected_by_liveness_probe(server: FakeOpenApiServer) -> None:
    c = OpenApiClient(settings(server.port, heartbeat_s=0.1, request_timeout_s=0.2))
    await c.start()
    await c.wait_connected(10)
    try:
        await wait_until(lambda: len(server.conns) == 1)  # server side has accepted
        server.freeze_all()  # socket stays open, nothing is answered
        await wait_until(lambda: c.connects == 2, 10)
    finally:
        await c.stop()


async def test_session_init_failure_retries_with_backoff(server: FakeOpenApiServer) -> None:
    attempts = 0

    async def flaky(client: OpenApiClient) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OpenApiError("ProtoOAApplicationAuthReq", "CH_SERVER_NOT_REACHABLE", "")
        await app_auth(client)

    c = OpenApiClient(settings(server.port), session_init=flaky)
    await c.start()
    try:
        await c.wait_connected(10)
        assert attempts == 3
        assert server.accepted == 3
    finally:
        await c.stop()


async def test_fatal_session_error_stops_reconnecting(server: FakeOpenApiServer) -> None:
    async def fatal(_c: OpenApiClient) -> None:
        raise FatalSessionError("client not active")

    c = OpenApiClient(settings(server.port), session_init=fatal)
    await c.start()
    with pytest.raises(FatalSessionError):
        await c.wait_connected(10)
    await asyncio.sleep(0.1)
    assert server.accepted == 1
    assert c.state is ConnectionState.DOWN
    await c.stop()


async def test_reconnect_when_server_unreachable_then_back(tmp_path: Path) -> None:
    probe = FakeOpenApiServer()
    await probe.start()
    port = probe.port
    await probe.close()  # nothing listens on `port` now
    c = OpenApiClient(settings(port), backoff=Backoff(0.01, 0.02, 0.0))
    await c.start()
    await asyncio.sleep(0.1)
    assert not c.connected
    srv = FakeOpenApiServer()
    srv.port = port
    srv._server = await asyncio.start_server(srv._handle, "127.0.0.1", port)
    try:
        await c.wait_connected(10)
    finally:
        await c.stop()
        await srv.close()


async def test_listener_exception_does_not_kill_reader(client: OpenApiClient) -> None:
    def boom(_m: Message, _c: str | None, _t: int) -> None:
        raise RuntimeError("listener bug")

    client.add_listener(boom)
    assert (await client.request(oa.ProtoOAVersionReq())).version == "102"  # type: ignore[attr-defined]
    assert (await client.request(oa.ProtoOAVersionReq())).version == "102"  # type: ignore[attr-defined]


async def test_historical_requests_are_rate_limited(server: FakeOpenApiServer) -> None:
    from engine.transport.ratelimit import RateLimiter

    server.handlers[oa.ProtoOAGetTrendbarsReq] = lambda m, cid: [
        (oa.ProtoOAGetTrendbarsRes(ctidTraderAccountId=1, period=1), cid)  # type: ignore[call-arg]
    ]
    c = OpenApiClient(settings(server.port), limiter=RateLimiter(1000, 20))
    await c.start()
    await c.wait_connected(10)
    try:
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        req = oa.ProtoOAGetTrendbarsReq(ctidTraderAccountId=1, symbolId=1, period=1)
        await asyncio.gather(*(c.request(req) for _ in range(30)))
        # 20 admitted at once; the 21st must wait until the first leaves the 1 s window
        assert loop.time() - t0 >= 0.95
    finally:
        await c.stop()


def _make_cert(tmp_path: Path, *, with_san: bool) -> tuple[Path, Path]:
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    cmd = [
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(cert),
    ]  # fmt: skip
    if with_san:
        cmd[-4:-4] = ["-addext", "subjectAltName=DNS:localhost"]
    subprocess.run(cmd, check=True, capture_output=True)
    return key, cert


@pytest.fixture
def trusted_cert(tmp_path: Path) -> tuple[Path, Path]:
    if shutil.which("openssl") is None:
        pytest.skip("openssl CLI not available")
    return _make_cert(tmp_path, with_san=True)


async def test_tls_connection(trusted_cert: tuple[Path, Path]) -> None:
    key, cert = trusted_cert
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_ctx.load_cert_chain(cert, key)
    srv = FakeOpenApiServer(ssl_context=server_ctx)
    await srv.start()
    client_ctx = ssl.create_default_context(cafile=str(cert))
    s = ClientSettings(host="localhost", port=srv.port, initial_backoff_s=0.01, max_backoff_s=0.05)
    c = OpenApiClient(s, ssl_context=client_ctx)
    await c.start()
    try:
        await c.wait_connected(10)
        assert (await c.request(oa.ProtoOAVersionReq())).version == "102"  # type: ignore[attr-defined]
    finally:
        await c.stop()
        await srv.close()


async def test_tls_rejects_untrusted_certificate(trusted_cert: tuple[Path, Path]) -> None:
    key, cert = trusted_cert
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_ctx.load_cert_chain(cert, key)
    srv = FakeOpenApiServer(ssl_context=server_ctx)
    await srv.start()
    s = ClientSettings(host="localhost", port=srv.port, initial_backoff_s=0.01, max_backoff_s=0.05)
    c = OpenApiClient(s)  # default context: system trust store, self-signed must fail
    await c.start()
    try:
        await asyncio.sleep(0.3)
        assert not c.connected
        assert srv.accepted == 0  # handshake never completes
    finally:
        await c.stop()
        await srv.close()
