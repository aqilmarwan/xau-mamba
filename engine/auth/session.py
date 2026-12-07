"""Open API session establishment, run on every (re)connect as the client's ``session_init``.

Order: application auth -> (refresh if the access token is near expiry or was invalidated)
-> resolve the trading account (refuse live) -> account auth (on a token error: refresh once
and retry). Errors that retrying cannot fix raise ``FatalSessionError`` so the client stops
reconnecting and reports DOWN instead of hammering the server.

The session also watches server events: ``ProtoOAAccountsTokenInvalidatedEvent`` (forces a
refresh on the next connect) and ``ProtoOAAccountDisconnectEvent`` (re-authorise) for our
account both trigger a reconnect, which re-runs this initialiser.
"""

from __future__ import annotations

import logging
from typing import Final

from google.protobuf.message import Message

from engine.auth.credentials import OpenApiCredentials
from engine.auth.tokens import TokenError, TokenManager
from engine.transport.client import FatalSessionError, OpenApiClient, OpenApiError
from engine.transport.proto import OpenApiMessages_pb2 as oa
from engine.transport.proto import OpenApiModelMessages_pb2 as model

log = logging.getLogger(__name__)

# Server error codes (ProtoOAErrorCode) meaning "the access token is not usable".
TOKEN_ERRORS: Final = frozenset({"OA_AUTH_TOKEN_EXPIRED", "CH_ACCESS_TOKEN_INVALID"})
# Codes where reconnecting cannot help without human action.
FATAL_APP_ERRORS: Final = frozenset({"CH_CLIENT_AUTH_FAILURE"})


class OpenApiSession:
    def __init__(
        self, creds: OpenApiCredentials, tokens: TokenManager, *, allow_live: bool = False
    ) -> None:
        self._creds = creds
        self._tokens = tokens
        self._allow_live = allow_live
        self._force_refresh = False
        self._client: OpenApiClient | None = None
        self.account_id: int | None = creds.account_id
        self.can_trade = False  # token scope is SCOPE_TRADE
        self.trader_login: int | None = None

    def attach(self, client: OpenApiClient) -> None:
        """Register the event watcher on ``client`` (call once, before ``client.start()``)."""
        self._client = client
        client.add_listener(self._on_message)

    async def __call__(self, client: OpenApiClient) -> None:
        req = client.request_during_init
        try:
            await req(
                oa.ProtoOAApplicationAuthReq(
                    clientId=self._creds.client_id,
                    clientSecret=self._creds.client_secret.get_secret_value(),
                )
            )
        except OpenApiError as e:
            if e.error_code in FATAL_APP_ERRORS:
                raise FatalSessionError(
                    f"application auth refused ({e.error_code}): app inactive or wrong "
                    "client credentials"
                ) from None
            raise
        if self._force_refresh or self._tokens.needs_refresh():
            await self._refresh(client)
        await self._resolve_account(client)
        await self._account_auth(client)
        log.info(
            "openapi session ready: account=%s scope=%s",
            self.account_id,
            "TRADE" if self.can_trade else "VIEW",
        )

    async def _refresh(self, client: OpenApiClient) -> None:
        try:
            await self._tokens.refresh(client.request_during_init)
        except TokenError as e:
            if e.retryable:
                raise
            raise FatalSessionError(f"{e}; re-authorise the application") from None
        self._force_refresh = False

    async def _resolve_account(self, client: OpenApiClient) -> None:
        res = await client.request_during_init(
            oa.ProtoOAGetAccountListByAccessTokenReq(accessToken=self._tokens.access_token)
        )
        assert isinstance(res, oa.ProtoOAGetAccountListByAccessTokenRes)
        self.can_trade = res.permissionScope == model.SCOPE_TRADE
        accounts = list(res.ctidTraderAccount)
        if self._creds.account_id is not None:
            chosen = [a for a in accounts if a.ctidTraderAccountId == self._creds.account_id]
            if not chosen:
                raise FatalSessionError("configured account is not granted to this token")
        else:
            env_live = not self._creds.is_demo
            chosen = [a for a in accounts if a.isLive == env_live]
            if len(chosen) != 1:
                raise FatalSessionError(
                    f"{len(chosen)} matching accounts on the token; set CTRADER_ACCOUNT_ID"
                )
        account = chosen[0]
        if account.isLive and not self._allow_live:
            raise FatalSessionError("refusing to authorise a LIVE account without approval")
        if account.isLive != (not self._creds.is_demo):
            raise FatalSessionError("account environment does not match the endpoint")
        self.account_id = int(account.ctidTraderAccountId)
        self.trader_login = int(account.traderLogin) if account.HasField("traderLogin") else None

    async def _account_auth(self, client: OpenApiClient) -> None:
        assert self.account_id is not None
        for attempt in (1, 2):
            try:
                await client.request_during_init(
                    oa.ProtoOAAccountAuthReq(
                        ctidTraderAccountId=self.account_id,
                        accessToken=self._tokens.access_token,
                    )
                )
                return
            except OpenApiError as e:
                if e.error_code == "ALREADY_LOGGED_IN":
                    return
                if e.error_code in TOKEN_ERRORS and attempt == 1:
                    log.warning("account auth rejected (%s); refreshing token", e.error_code)
                    await self._refresh(client)
                    continue
                if e.error_code in TOKEN_ERRORS:
                    raise FatalSessionError(
                        f"account auth still rejected after refresh ({e.error_code})"
                    ) from None
                raise

    def _on_message(self, msg: Message, _cid: str | None, _ts: int) -> None:
        if self._client is None or self.account_id is None:
            return
        if (
            isinstance(msg, oa.ProtoOAAccountsTokenInvalidatedEvent)
            and self.account_id in msg.ctidTraderAccountIds
        ):
            self._force_refresh = True
            self._client.force_reconnect(f"token invalidated: {msg.reason}")
        elif (
            isinstance(msg, oa.ProtoOAAccountDisconnectEvent)
            and msg.ctidTraderAccountId == self.account_id
        ):
            self._client.force_reconnect("account de-authorised by server")
