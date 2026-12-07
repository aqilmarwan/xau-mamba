from __future__ import annotations

from pathlib import Path

import pytest

from engine.auth import credentials as cr

SECRET = "s3cr3t-value-never-logged"

FIX_ENV = {
    cr.FIX_HOST: "demo-uk-eqx-01.p.c-trader.com",
    cr.FIX_QUOTE_PORT: "5211",
    cr.FIX_TRADE_PORT: "5212",
    cr.FIX_SENDER_COMP_ID: "demo.broker.1234567",
    cr.FIX_USERNAME: "1234567",
    cr.FIX_PASSWORD: SECRET,
}

OA_ENV = {
    cr.CTRADER_ENV: "demo",
    cr.CTRADER_CLIENT_ID: "123_abc",
    cr.CTRADER_CLIENT_SECRET: SECRET,
    cr.CTRADER_ACCESS_TOKEN: SECRET,
}


def test_fix_happy_path_defaults() -> None:
    c = cr.load_fix_credentials(FIX_ENV)
    assert c.is_demo
    assert c.quote.port == 5211
    assert c.trade.port == 5212
    assert c.quote.target_sub_id == "QUOTE"
    assert c.trade.target_sub_id == "TRADE"
    assert c.trade.sender_sub_id == "TRADE"
    assert c.trade.target_comp_id == "CSERVER"
    assert c.trade.password.get_secret_value() == SECRET


def test_fix_secret_never_in_repr() -> None:
    c = cr.load_fix_credentials(FIX_ENV)
    assert SECRET not in repr(c)
    assert SECRET not in str(c)


@pytest.mark.parametrize(
    "missing",
    [cr.FIX_HOST, cr.FIX_QUOTE_PORT, cr.FIX_TRADE_PORT, cr.FIX_SENDER_COMP_ID, cr.FIX_PASSWORD],
)
def test_fix_missing_key_names_key_only(missing: str) -> None:
    env = {k: v for k, v in FIX_ENV.items() if k != missing}
    with pytest.raises(cr.CredentialError) as ei:
        cr.load_fix_credentials(env)
    assert missing in str(ei.value)
    assert SECRET not in str(ei.value)


def test_fix_bad_port() -> None:
    with pytest.raises(cr.CredentialError, match=cr.FIX_TRADE_PORT):
        cr.load_fix_credentials({**FIX_ENV, cr.FIX_TRADE_PORT: "abc"})
    with pytest.raises(cr.CredentialError, match=cr.FIX_TRADE_PORT):
        cr.load_fix_credentials({**FIX_ENV, cr.FIX_TRADE_PORT: "70000"})


def test_fix_non_numeric_username() -> None:
    with pytest.raises(cr.CredentialError, match=cr.FIX_USERNAME):
        cr.load_fix_credentials({**FIX_ENV, cr.FIX_USERNAME: "abc"})


@pytest.mark.parametrize(
    "override",
    [
        {cr.FIX_SENDER_COMP_ID: "live.broker.1234567"},
        {cr.FIX_HOST: "live-uk-eqx-01.p.c-trader.com"},
    ],
)
def test_fix_refuses_live_without_approval(override: dict[str, str]) -> None:
    env = {**FIX_ENV, **override}
    with pytest.raises(cr.LiveEnvironmentRefused):
        cr.load_fix_credentials(env)
    assert not cr.load_fix_credentials(env, allow_live=True).is_demo


def test_openapi_happy_path() -> None:
    c = cr.load_openapi_credentials({**OA_ENV, cr.CTRADER_ACCOUNT_ID: "42"})
    assert c.is_demo
    assert c.host == cr.OPENAPI_DEMO_HOST
    assert c.port == cr.OPENAPI_PORT
    assert c.account_id == 42
    assert c.refresh_token is None
    assert SECRET not in repr(c)


def test_openapi_account_id_optional_and_validated() -> None:
    assert cr.load_openapi_credentials(OA_ENV).account_id is None
    with pytest.raises(cr.CredentialError, match=cr.CTRADER_ACCOUNT_ID):
        cr.load_openapi_credentials({**OA_ENV, cr.CTRADER_ACCOUNT_ID: "x1"})


def test_openapi_refuses_live() -> None:
    env = {**OA_ENV, cr.CTRADER_ENV: "live"}
    with pytest.raises(cr.LiveEnvironmentRefused):
        cr.load_openapi_credentials(env)
    assert cr.load_openapi_credentials(env, allow_live=True).host == cr.OPENAPI_LIVE_HOST
    with pytest.raises(cr.CredentialError, match=cr.CTRADER_ENV):
        cr.load_openapi_credentials({**OA_ENV, cr.CTRADER_ENV: "prod"})


@pytest.mark.parametrize("missing", [cr.CTRADER_ENV, cr.CTRADER_CLIENT_ID, cr.CTRADER_ACCESS_TOKEN])
def test_openapi_missing_key(missing: str) -> None:
    env = {k: v for k, v in OA_ENV.items() if k != missing}
    with pytest.raises(cr.CredentialError, match=missing):
        cr.load_openapi_credentials(env)


def test_load_env_file_then_environment_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / ".env.test"
    f.write_text("FIX_HOST=from-file\nFIX_USERNAME=1\n")
    monkeypatch.setenv("FIX_HOST", "from-env")
    env = cr.load_env(f)
    assert env["FIX_HOST"] == "from-env"
    assert env["FIX_USERNAME"] == "1"


def test_load_env_missing_file_is_ok(tmp_path: Path) -> None:
    env = cr.load_env(tmp_path / "nope")
    assert isinstance(env, dict)


def test_require_demo_env() -> None:
    cr.require_demo_env({cr.CTRADER_ENV: "demo"})
    cr.require_demo_env({cr.CTRADER_ENV: "DEMO"})
    with pytest.raises(cr.LiveEnvironmentRefused, match=cr.CTRADER_ENV):
        cr.require_demo_env({cr.CTRADER_ENV: "live"})
    with pytest.raises(cr.CredentialError, match=cr.CTRADER_ENV):
        cr.require_demo_env({})
