"""Runtime credential loading for the FIX and Open API transports.

Secrets are read from an env file (default ``.env.demo``) and the process environment at
runtime. Values are wrapped in :class:`pydantic.SecretStr` so ``repr``/``str``/logging never
reveal them. Every error names the missing or invalid *key*, never a value.

Process environment variables take precedence over the env file.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from dotenv import dotenv_values
from pydantic import SecretStr

DEFAULT_ENV_FILE: Final = Path(".env.demo")

# Expected key names (values are never logged). Keep in sync with docs/findings/connectivity.md.
FIX_HOST: Final = "FIX_HOST"
FIX_QUOTE_PORT: Final = "FIX_QUOTE_PORT"
FIX_TRADE_PORT: Final = "FIX_TRADE_PORT"
FIX_SENDER_COMP_ID: Final = "FIX_SENDER_COMP_ID"
FIX_TARGET_COMP_ID: Final = "FIX_TARGET_COMP_ID"
FIX_USERNAME: Final = "FIX_USERNAME"
FIX_PASSWORD: Final = "FIX_PASSWORD"
FIX_QUOTE_SENDER_SUB_ID: Final = "FIX_QUOTE_SENDER_SUB_ID"
FIX_TRADE_SENDER_SUB_ID: Final = "FIX_TRADE_SENDER_SUB_ID"

CTRADER_ENV: Final = "CTRADER_ENV"
CTRADER_CLIENT_ID: Final = "CTRADER_CLIENT_ID"
CTRADER_CLIENT_SECRET: Final = "CTRADER_CLIENT_SECRET"
CTRADER_ACCESS_TOKEN: Final = "CTRADER_ACCESS_TOKEN"
CTRADER_REFRESH_TOKEN: Final = "CTRADER_REFRESH_TOKEN"
CTRADER_ACCOUNT_ID: Final = "CTRADER_ACCOUNT_ID"

OPENAPI_DEMO_HOST: Final = "demo.ctraderapi.com"
OPENAPI_LIVE_HOST: Final = "live.ctraderapi.com"
OPENAPI_PORT: Final = 5035


class CredentialError(RuntimeError):
    """A required credential key is missing or malformed. The message names keys only."""


class LiveEnvironmentRefused(CredentialError):
    """Credentials point at a non-demo environment and live was not explicitly approved."""


def load_env(env_file: Path | None = DEFAULT_ENV_FILE) -> dict[str, str]:
    """Merge the env file (if present) with ``os.environ``; the environment wins."""
    merged: dict[str, str] = {}
    if env_file is not None and env_file.is_file():
        for key, value in dotenv_values(env_file).items():
            if value is not None:
                merged[key] = value
    merged.update(os.environ)
    return merged


def _require(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise CredentialError(f"missing key {key}")
    return value


def _optional(env: Mapping[str, str], key: str, default: str | None = None) -> str | None:
    value = env.get(key, "").strip()
    return value or default


def _port(env: Mapping[str, str], key: str) -> int:
    raw = _require(env, key)
    try:
        port = int(raw)
    except ValueError:
        raise CredentialError(f"key {key} is not an integer port") from None
    if not 0 < port < 65536:
        raise CredentialError(f"key {key} is out of the valid port range")
    return port


def require_demo_env(env: Mapping[str, str]) -> None:
    """Refuse to run unless ``CTRADER_ENV`` is explicitly ``demo`` (CLAUDE.md hard rule)."""
    if _require(env, CTRADER_ENV).lower() != "demo":
        raise LiveEnvironmentRefused(f"key {CTRADER_ENV} must be 'demo'; refusing")


@dataclass(frozen=True, slots=True)
class FixSessionCredentials:
    """One FIX session (QUOTE or TRADE). ``password`` is masked in repr."""

    host: str
    port: int
    sender_comp_id: str
    target_comp_id: str
    sender_sub_id: str
    target_sub_id: str  # "QUOTE" or "TRADE"
    username: str
    password: SecretStr

    @property
    def is_demo(self) -> bool:
        return self.sender_comp_id.lower().startswith("demo.") and "demo" in self.host.lower()


@dataclass(frozen=True, slots=True)
class FixCredentials:
    quote: FixSessionCredentials
    trade: FixSessionCredentials

    @property
    def is_demo(self) -> bool:
        return self.quote.is_demo and self.trade.is_demo


def load_fix_credentials(
    env: Mapping[str, str] | None = None, *, allow_live: bool = False
) -> FixCredentials:
    """Build FIX credentials. Refuses non-demo hosts unless ``allow_live`` (human gate)."""
    env = load_env() if env is None else env
    host = _require(env, FIX_HOST)
    sender = _require(env, FIX_SENDER_COMP_ID)
    target = _optional(env, FIX_TARGET_COMP_ID, "CSERVER") or "CSERVER"
    username = _require(env, FIX_USERNAME)
    if not username.isdigit():
        raise CredentialError(f"key {FIX_USERNAME} must be the numeric trader login")
    password = SecretStr(_require(env, FIX_PASSWORD))

    def session(port_key: str, sub_key: str, qualifier: str) -> FixSessionCredentials:
        return FixSessionCredentials(
            host=host,
            port=_port(env, port_key),
            sender_comp_id=sender,
            target_comp_id=target,
            sender_sub_id=_optional(env, sub_key, qualifier) or qualifier,
            target_sub_id=qualifier,
            username=username,
            password=password,
        )

    creds = FixCredentials(
        quote=session(FIX_QUOTE_PORT, FIX_QUOTE_SENDER_SUB_ID, "QUOTE"),
        trade=session(FIX_TRADE_PORT, FIX_TRADE_SENDER_SUB_ID, "TRADE"),
    )
    if not creds.is_demo and not allow_live:
        raise LiveEnvironmentRefused(
            f"{FIX_HOST}/{FIX_SENDER_COMP_ID} do not look like a demo environment; refusing"
        )
    return creds


@dataclass(frozen=True, slots=True)
class OpenApiCredentials:
    """Open API application + account credentials. Secrets are masked in repr."""

    host: str
    port: int
    client_id: str
    client_secret: SecretStr
    access_token: SecretStr
    refresh_token: SecretStr | None
    account_id: int | None  # ctidTraderAccountId; discoverable from the token if absent

    @property
    def is_demo(self) -> bool:
        return self.host == OPENAPI_DEMO_HOST


def load_openapi_credentials(
    env: Mapping[str, str] | None = None, *, allow_live: bool = False
) -> OpenApiCredentials:
    env = load_env() if env is None else env
    ctrader_env = _require(env, CTRADER_ENV).lower()  # must be stated explicitly, no default
    if ctrader_env not in {"demo", "live"}:
        raise CredentialError(f"key {CTRADER_ENV} must be 'demo' or 'live'")
    if ctrader_env == "live" and not allow_live:
        raise LiveEnvironmentRefused(f"{CTRADER_ENV} is live; refusing without approval")
    account_raw = _optional(env, CTRADER_ACCOUNT_ID)
    account_id: int | None = None
    if account_raw is not None:
        if not account_raw.isdigit():
            raise CredentialError(f"key {CTRADER_ACCOUNT_ID} must be an integer")
        account_id = int(account_raw)
    refresh = _optional(env, CTRADER_REFRESH_TOKEN)
    return OpenApiCredentials(
        host=OPENAPI_LIVE_HOST if ctrader_env == "live" else OPENAPI_DEMO_HOST,
        port=OPENAPI_PORT,
        client_id=_require(env, CTRADER_CLIENT_ID),
        client_secret=SecretStr(_require(env, CTRADER_CLIENT_SECRET)),
        access_token=SecretStr(_require(env, CTRADER_ACCESS_TOKEN)),
        refresh_token=SecretStr(refresh) if refresh else None,
        account_id=account_id,
    )
