from __future__ import annotations

import json
import logging
import stat
from pathlib import Path

import pytest
from google.protobuf.message import Message
from pydantic import SecretStr

from engine.auth.credentials import OpenApiCredentials
from engine.auth.tokens import TokenError, TokenManager, TokenSet, TokenStore, seed_fingerprint
from engine.transport.client import ConnectionLost, OpenApiError
from engine.transport.proto import OpenApiMessages_pb2 as oa

ACCESS, REFRESH = "seed-access-SECRET", "seed-refresh-SECRET"
NEW_ACCESS, NEW_REFRESH = "new-access-SECRET", "new-refresh-SECRET"


def creds(access: str = ACCESS, refresh: str | None = REFRESH) -> OpenApiCredentials:
    return OpenApiCredentials(
        host="demo.ctraderapi.com",
        port=5035,
        client_id="cid",
        client_secret=SecretStr("client-SECRET"),
        access_token=SecretStr(access),
        refresh_token=SecretStr(refresh) if refresh else None,
        account_id=None,
    )


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def ok_refresher(calls: list[Message], expires_in: int = 2_592_000):  # type: ignore[no-untyped-def]
    async def request(msg: Message) -> Message:
        calls.append(msg)
        return oa.ProtoOARefreshTokenRes(
            accessToken=NEW_ACCESS,
            tokenType="bearer",
            expiresIn=expires_in,
            refreshToken=NEW_REFRESH,
        )

    return request


def test_seed_from_env_and_persist_0600(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "state" / "tokens.json")
    tm = TokenManager(creds(), store)
    assert tm.access_token == ACCESS
    assert tm.tokens.expires_at is None
    assert not tm.needs_refresh()
    mode = stat.S_IMODE(store.path.stat().st_mode)
    assert mode == 0o600


async def test_refresh_rotates_and_persists(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "tokens.json")
    clk = Clock()
    tm = TokenManager(creds(), store, clock=clk)
    calls: list[Message] = []
    fresh = await tm.refresh(ok_refresher(calls))
    assert len(calls) == 1
    assert calls[0].refreshToken == REFRESH  # type: ignore[attr-defined]
    assert tm.access_token == NEW_ACCESS
    assert fresh.expires_at == clk.t + 2_592_000
    # a new manager (restart) picks the rotated pair from the store, not the dead env seed
    tm2 = TokenManager(creds(), store, clock=clk)
    assert tm2.access_token == NEW_ACCESS
    assert tm2.tokens.refresh_token is not None
    assert tm2.tokens.refresh_token.get_secret_value() == NEW_REFRESH


async def test_new_env_seed_overrides_store(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "tokens.json")
    tm = TokenManager(creds(), store)
    await tm.refresh(ok_refresher([]))
    # human re-authorised and put a new pair in the env file
    tm2 = TokenManager(creds("human-new-access", "human-new-refresh"), store)
    assert tm2.access_token == "human-new-access"


async def test_needs_refresh_near_expiry(tmp_path: Path) -> None:
    clk = Clock()
    tm = TokenManager(creds(), TokenStore(tmp_path / "t.json"), refresh_margin_s=3600, clock=clk)
    await tm.refresh(ok_refresher([], expires_in=7200))
    assert not tm.needs_refresh()
    clk.t += 3601
    assert tm.needs_refresh()


async def test_concurrent_refresh_sends_once(tmp_path: Path) -> None:
    import asyncio

    tm = TokenManager(creds(), TokenStore(tmp_path / "t.json"))
    calls: list[Message] = []
    stale = tm.tokens
    req = ok_refresher(calls)
    await asyncio.gather(tm.refresh(req, stale=stale), tm.refresh(req, stale=stale))
    assert len(calls) == 1


async def test_refresh_without_refresh_token_fails(tmp_path: Path) -> None:
    tm = TokenManager(creds(refresh=None), TokenStore(tmp_path / "t.json"))
    with pytest.raises(TokenError, match="no refresh token"):
        await tm.refresh(ok_refresher([]))


async def test_rejected_refresh_is_not_retryable_and_hides_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    tm = TokenManager(creds(), TokenStore(tmp_path / "t.json"))

    async def reject(_m: Message) -> Message:
        raise OpenApiError("ProtoOARefreshTokenReq", "CH_ACCESS_TOKEN_INVALID", "bad")

    with pytest.raises(TokenError) as ei:
        await tm.refresh(reject)
    assert not ei.value.retryable
    assert ei.value.__cause__ is None
    assert "SECRET" not in str(ei.value)
    assert tm.access_token == ACCESS  # unchanged
    assert all("SECRET" not in r.getMessage() for r in caplog.records)


async def test_transport_failure_during_refresh_is_retryable(tmp_path: Path) -> None:
    tm = TokenManager(creds(), TokenStore(tmp_path / "t.json"))

    async def drop(_m: Message) -> Message:
        raise ConnectionLost("gone")

    with pytest.raises(TokenError) as ei:
        await tm.refresh(drop)
    assert ei.value.retryable


async def test_unexpected_response_type(tmp_path: Path) -> None:
    tm = TokenManager(creds(), TokenStore(tmp_path / "t.json"))

    async def wrong(_m: Message) -> Message:
        return oa.ProtoOAVersionRes(version="1")

    with pytest.raises(TokenError, match="unexpected"):
        await tm.refresh(wrong)


def test_corrupt_store_is_reported(tmp_path: Path) -> None:
    p = tmp_path / "t.json"
    p.write_text("{not json")
    with pytest.raises(TokenError, match="corrupt"):
        TokenStore(p).load()


def test_store_roundtrip_and_no_secret_in_repr(tmp_path: Path) -> None:
    store = TokenStore(tmp_path / "t.json")
    ts = TokenSet(SecretStr("a-SECRET"), None, None, 1.0, seed_fingerprint(SecretStr("a"), None))
    store.save(ts)
    assert store.load() == ts
    assert "SECRET" not in repr(ts)
    assert json.loads(store.path.read_text())["refresh_token"] is None
