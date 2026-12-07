from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from google.protobuf.message import Message
from pydantic import SecretStr

from engine.auth.credentials import OpenApiCredentials
from engine.auth.session import OpenApiSession
from engine.auth.tokens import TokenManager, TokenStore
from engine.contracts import ConnectionState
from engine.transport.client import ClientSettings, FatalSessionError, OpenApiClient
from engine.transport.proto import OpenApiMessages_pb2 as oa
from engine.transport.proto import OpenApiModelMessages_pb2 as model
from tests.unit.transport.fake_server import FakeOpenApiServer, Reply

DEMO_ACC, LIVE_ACC = 111, 222


def creds(account_id: int | None = None) -> OpenApiCredentials:
    return OpenApiCredentials(
        host="demo.ctraderapi.com",
        port=5035,
        client_id="cid",
        client_secret=SecretStr("client-secret"),
        access_token=SecretStr("seed-access"),
        refresh_token=SecretStr("seed-refresh"),
        account_id=account_id,
    )


def account_list(*accounts: tuple[int, bool], scope: int = model.SCOPE_TRADE):  # type: ignore[no-untyped-def]
    def handler(_m: Message, cid: str | None) -> Reply:
        res = oa.ProtoOAGetAccountListByAccessTokenRes(accessToken="x", permissionScope=scope)
        for acc, live in accounts:
            res.ctidTraderAccount.add(ctidTraderAccountId=acc, isLive=live, traderLogin=acc + 1)
        return [(res, cid)]

    return handler


def error(code: str) -> Callable[[Message, str | None], Reply]:
    return lambda _m, cid: [(oa.ProtoOAErrorRes(errorCode=code, description="x"), cid)]


def refresh_ok(_m: Message, cid: str | None) -> Reply:
    return [
        (
            oa.ProtoOARefreshTokenRes(
                accessToken="fresh-access",
                tokenType="bearer",
                expiresIn=2_592_000,
                refreshToken="fresh-refresh",
            ),
            cid,
        )
    ]


async def wait_until(pred: Callable[[], bool], timeout_s: float = 10.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not pred():  # noqa: ASYNC110 - polls arbitrary test predicates
            await asyncio.sleep(0.005)


@pytest.fixture
async def server() -> AsyncIterator[FakeOpenApiServer]:
    s = FakeOpenApiServer()
    s.handlers[oa.ProtoOAGetAccountListByAccessTokenReq] = account_list(
        (DEMO_ACC, False), (LIVE_ACC, True)
    )
    s.handlers[oa.ProtoOARefreshTokenReq] = refresh_ok
    await s.start()
    yield s
    await s.close()


def make(
    server: FakeOpenApiServer, tmp_path: Path, account_id: int | None = None
) -> tuple[OpenApiClient, OpenApiSession, TokenManager]:
    c = creds(account_id)
    tokens = TokenManager(c, TokenStore(tmp_path / "tokens.json"))
    session = OpenApiSession(c, tokens)
    settings = ClientSettings(
        "127.0.0.1", server.port, use_tls=False, initial_backoff_s=0.01, max_backoff_s=0.05
    )
    client = OpenApiClient(settings, session_init=session)
    session.attach(client)
    return client, session, tokens


def sent(server: FakeOpenApiServer, cls: type[Message]) -> list[Message]:
    return [m for m, _ in server.received if isinstance(m, cls)]


async def test_happy_path_discovers_demo_account(server: FakeOpenApiServer, tmp_path: Path) -> None:
    client, session, _ = make(server, tmp_path)
    await client.start()
    try:
        await client.wait_connected(10)
        assert session.account_id == DEMO_ACC
        assert session.can_trade
        auth = sent(server, oa.ProtoOAAccountAuthReq)
        assert [a.ctidTraderAccountId for a in auth] == [DEMO_ACC]  # type: ignore[attr-defined]
        assert auth[0].accessToken == "seed-access"  # type: ignore[attr-defined]
        assert sent(server, oa.ProtoOARefreshTokenReq) == []
    finally:
        await client.stop()


async def test_view_scope_cannot_trade(server: FakeOpenApiServer, tmp_path: Path) -> None:
    server.handlers[oa.ProtoOAGetAccountListByAccessTokenReq] = account_list(
        (DEMO_ACC, False), scope=model.SCOPE_VIEW
    )
    client, session, _ = make(server, tmp_path)
    await client.start()
    try:
        await client.wait_connected(10)
        assert not session.can_trade
    finally:
        await client.stop()


async def test_inactive_app_is_fatal_and_stops_reconnecting(
    server: FakeOpenApiServer, tmp_path: Path
) -> None:
    server.handlers[oa.ProtoOAApplicationAuthReq] = error("CH_CLIENT_AUTH_FAILURE")
    client, _, _ = make(server, tmp_path)
    await client.start()
    with pytest.raises(FatalSessionError, match="CH_CLIENT_AUTH_FAILURE"):
        await client.wait_connected(10)
    await asyncio.sleep(0.1)
    assert server.accepted == 1
    assert client.state is ConnectionState.DOWN
    await client.stop()


async def test_refuses_live_account(server: FakeOpenApiServer, tmp_path: Path) -> None:
    client, _, _ = make(server, tmp_path, account_id=LIVE_ACC)
    await client.start()
    with pytest.raises(FatalSessionError, match="LIVE"):
        await client.wait_connected(10)
    assert sent(server, oa.ProtoOAAccountAuthReq) == []
    await client.stop()


async def test_unknown_configured_account_is_fatal(
    server: FakeOpenApiServer, tmp_path: Path
) -> None:
    client, _, _ = make(server, tmp_path, account_id=999)
    await client.start()
    with pytest.raises(FatalSessionError, match="not granted"):
        await client.wait_connected(10)
    await client.stop()


async def test_ambiguous_accounts_is_fatal(server: FakeOpenApiServer, tmp_path: Path) -> None:
    server.handlers[oa.ProtoOAGetAccountListByAccessTokenReq] = account_list((1, False), (2, False))
    client, _, _ = make(server, tmp_path)
    await client.start()
    with pytest.raises(FatalSessionError, match="CTRADER_ACCOUNT_ID"):
        await client.wait_connected(10)
    await client.stop()


async def test_expired_token_refreshes_once_then_authorises(
    server: FakeOpenApiServer, tmp_path: Path
) -> None:
    state = {"n": 0}

    def account_auth(m: Message, cid: str | None) -> Reply:
        state["n"] += 1
        if m.accessToken == "seed-access":  # type: ignore[attr-defined]
            return [(oa.ProtoOAErrorRes(errorCode="OA_AUTH_TOKEN_EXPIRED"), cid)]
        return [(oa.ProtoOAAccountAuthRes(ctidTraderAccountId=DEMO_ACC), cid)]

    server.handlers[oa.ProtoOAAccountAuthReq] = account_auth
    client, _, tokens = make(server, tmp_path)
    await client.start()
    try:
        await client.wait_connected(10)
        assert len(sent(server, oa.ProtoOARefreshTokenReq)) == 1
        assert tokens.access_token == "fresh-access"
        assert state["n"] == 2
        # persisted for the next process
        reloaded = TokenManager(creds(), TokenStore(tmp_path / "tokens.json"))
        assert reloaded.access_token == "fresh-access"
    finally:
        await client.stop()


async def test_token_still_rejected_after_refresh_is_fatal(
    server: FakeOpenApiServer, tmp_path: Path
) -> None:
    server.handlers[oa.ProtoOAAccountAuthReq] = error("CH_ACCESS_TOKEN_INVALID")
    client, _, _ = make(server, tmp_path)
    await client.start()
    with pytest.raises(FatalSessionError, match="after refresh"):
        await client.wait_connected(10)
    assert len(sent(server, oa.ProtoOARefreshTokenReq)) == 1
    await client.stop()


async def test_rejected_refresh_token_is_fatal(server: FakeOpenApiServer, tmp_path: Path) -> None:
    server.handlers[oa.ProtoOAAccountAuthReq] = error("OA_AUTH_TOKEN_EXPIRED")
    server.handlers[oa.ProtoOARefreshTokenReq] = error("CH_ACCESS_TOKEN_INVALID")
    client, _, _ = make(server, tmp_path)
    await client.start()
    with pytest.raises(FatalSessionError, match="re-authorise"):
        await client.wait_connected(10)
    await client.stop()


async def test_token_invalidated_event_reconnects_and_refreshes(
    server: FakeOpenApiServer, tmp_path: Path
) -> None:
    client, _, tokens = make(server, tmp_path)
    await client.start()
    try:
        await client.wait_connected(10)
        await server.push(
            oa.ProtoOAAccountsTokenInvalidatedEvent(ctidTraderAccountIds=[DEMO_ACC], reason="x")
        )
        await wait_until(lambda: client.connects == 2)
        assert len(sent(server, oa.ProtoOARefreshTokenReq)) == 1
        assert tokens.access_token == "fresh-access"
        assert sent(server, oa.ProtoOAAccountAuthReq)[-1].accessToken == "fresh-access"  # type: ignore[attr-defined]
    finally:
        await client.stop()


async def test_event_for_other_account_is_ignored(
    server: FakeOpenApiServer, tmp_path: Path
) -> None:
    client, _, _ = make(server, tmp_path)
    await client.start()
    try:
        await client.wait_connected(10)
        await server.push(oa.ProtoOAAccountsTokenInvalidatedEvent(ctidTraderAccountIds=[999]))
        await server.push(oa.ProtoOAAccountDisconnectEvent(ctidTraderAccountId=999))
        await asyncio.sleep(0.2)
        assert client.connects == 1
    finally:
        await client.stop()


async def test_account_disconnect_event_reauthorises(
    server: FakeOpenApiServer, tmp_path: Path
) -> None:
    client, _, _ = make(server, tmp_path)
    await client.start()
    try:
        await client.wait_connected(10)
        await server.push(oa.ProtoOAAccountDisconnectEvent(ctidTraderAccountId=DEMO_ACC))
        await wait_until(lambda: client.connects == 2)
        assert len(sent(server, oa.ProtoOAAccountAuthReq)) == 2
        assert sent(server, oa.ProtoOARefreshTokenReq) == []
    finally:
        await client.stop()


async def test_secrets_never_logged(
    server: FakeOpenApiServer, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    caplog.set_level(logging.DEBUG)
    server.handlers[oa.ProtoOAAccountAuthReq] = error("CH_ACCESS_TOKEN_INVALID")
    client, _, _ = make(server, tmp_path)
    await client.start()
    with pytest.raises(FatalSessionError):
        await client.wait_connected(10)
    await client.stop()
    text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in ("client-secret", "seed-access", "seed-refresh", "fresh-access", "fresh-refresh"):
        assert secret not in text
