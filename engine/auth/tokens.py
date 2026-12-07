"""OAuth token storage and refresh for the Open API (T1.2).

- Seed tokens come from the env file (``CTRADER_ACCESS_TOKEN`` / ``CTRADER_REFRESH_TOKEN``).
- Refreshing (``ProtoOARefreshTokenReq``) ROTATES the refresh token: the old one stops
  working. The new pair is persisted atomically (``0600``) to a git-ignored store
  (default ``state/openapi_tokens.json``), never back into ``.env.demo``.
- Which pair is current: the store, unless the human has put a *different* seed pair into
  the env file since the store was created (detected by a one-way fingerprint of the seed),
  in which case the env pair wins and the store is re-seeded.
- Secrets are ``SecretStr``; no log line or exception message ever contains a token.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from google.protobuf.message import Message
from pydantic import SecretStr

from engine.auth.credentials import OpenApiCredentials
from engine.transport.client import OpenApiError
from engine.transport.proto import OpenApiMessages_pb2 as oa

log = logging.getLogger(__name__)

DEFAULT_TOKEN_STORE: Final = Path("state/openapi_tokens.json")
# Refresh when less than this remains (access tokens live ~30 days per the docs).
DEFAULT_REFRESH_MARGIN_S: Final = 24 * 3600.0

Requester = Callable[[Message], Awaitable[Message]]


class TokenError(RuntimeError):
    """Token refresh/storage failed. The message never contains a token.

    ``retryable`` is True for transport failures (try again on the next connection) and
    False when the server rejected the refresh token (a human must re-authorise)."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True, slots=True)
class TokenSet:
    access_token: SecretStr
    refresh_token: SecretStr | None
    expires_at: float | None  # epoch seconds; None = unknown (seeded from env)
    obtained_at: float
    seed_fingerprint: str  # identifies the env seed this lineage started from

    def expires_within(self, seconds: float, now: float) -> bool:
        return self.expires_at is not None and self.expires_at - now <= seconds


def seed_fingerprint(access: SecretStr, refresh: SecretStr | None) -> str:
    """One-way, truncated: lets us notice a new env seed without storing it twice."""
    h = hashlib.sha256()
    h.update(access.get_secret_value().encode())
    h.update(b"\0")
    if refresh is not None:
        h.update(refresh.get_secret_value().encode())
    return h.hexdigest()[:16]


class TokenStore:
    """Atomic JSON file with owner-only permissions."""

    def __init__(self, path: Path = DEFAULT_TOKEN_STORE) -> None:
        self.path = path

    def load(self) -> TokenSet | None:
        if not self.path.is_file():
            return None
        try:
            raw: dict[str, Any] = json.loads(self.path.read_text())
            refresh = raw.get("refresh_token")
            return TokenSet(
                access_token=SecretStr(str(raw["access_token"])),
                refresh_token=SecretStr(str(refresh)) if refresh else None,
                expires_at=float(raw["expires_at"]) if raw.get("expires_at") else None,
                obtained_at=float(raw["obtained_at"]),
                seed_fingerprint=str(raw["seed_fingerprint"]),
            )
        except (ValueError, KeyError, TypeError):
            raise TokenError(f"token store {self.path} is corrupt; re-authorise") from None

    def save(self, tokens: TokenSet) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = {
            "access_token": tokens.access_token.get_secret_value(),
            "refresh_token": tokens.refresh_token.get_secret_value()
            if tokens.refresh_token
            else None,
            "expires_at": tokens.expires_at,
            "obtained_at": tokens.obtained_at,
            "seed_fingerprint": tokens.seed_fingerprint,
        }
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".tokens-", suffix=".tmp")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(data, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise


class TokenManager:
    def __init__(
        self,
        creds: OpenApiCredentials,
        store: TokenStore,
        *,
        refresh_margin_s: float = DEFAULT_REFRESH_MARGIN_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._creds = creds
        self._store = store
        self._margin = refresh_margin_s
        self._clock = clock
        self._lock = asyncio.Lock()
        self._tokens = self._initial()

    def _initial(self) -> TokenSet:
        seed_fp = seed_fingerprint(self._creds.access_token, self._creds.refresh_token)
        stored = self._store.load()
        if stored is not None and stored.seed_fingerprint == seed_fp:
            return stored
        if stored is not None:
            log.info("env tokens changed since the store was seeded; re-seeding from env")
        seeded = TokenSet(
            access_token=self._creds.access_token,
            refresh_token=self._creds.refresh_token,
            expires_at=None,
            obtained_at=self._clock(),
            seed_fingerprint=seed_fp,
        )
        self._store.save(seeded)
        return seeded

    @property
    def tokens(self) -> TokenSet:
        return self._tokens

    @property
    def access_token(self) -> str:
        return self._tokens.access_token.get_secret_value()

    def needs_refresh(self) -> bool:
        return self._tokens.expires_within(self._margin, self._clock())

    async def refresh(self, request: Requester, *, stale: TokenSet | None = None) -> TokenSet:
        """Refresh via ``ProtoOARefreshTokenReq`` and persist. Concurrent callers share one
        refresh: if ``stale`` is given and the tokens already changed, nothing is sent."""
        async with self._lock:
            if stale is not None and self._tokens is not stale:
                return self._tokens
            current = self._tokens
            if current.refresh_token is None:
                raise TokenError("no refresh token available; re-authorise the application")
            try:
                res = await request(
                    oa.ProtoOARefreshTokenReq(refreshToken=current.refresh_token.get_secret_value())
                )
            except OpenApiError as e:  # never chain: the request object holds the secret
                raise TokenError(f"token refresh rejected: {e.error_code}") from None
            except (ConnectionError, TimeoutError) as e:
                raise TokenError(
                    f"token refresh interrupted: {type(e).__name__}", retryable=True
                ) from None
            if not isinstance(res, oa.ProtoOARefreshTokenRes):
                raise TokenError(f"unexpected refresh response {type(res).__name__}")
            now = self._clock()
            fresh = TokenSet(
                access_token=SecretStr(res.accessToken),
                refresh_token=SecretStr(res.refreshToken),
                expires_at=now + float(res.expiresIn),
                obtained_at=now,
                seed_fingerprint=current.seed_fingerprint,
            )
            # Persist BEFORE using: the old refresh token is already dead server-side.
            self._store.save(fresh)
            self._tokens = fresh
            log.info("access token refreshed; expires in %.1f h", res.expiresIn / 3600)
            return fresh
