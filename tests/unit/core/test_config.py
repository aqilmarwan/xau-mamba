from __future__ import annotations

import shutil
from decimal import Decimal as D
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from engine.config import CONFIG_DIR, LiveNotApproved, load_config, load_risk
from engine.contracts import ExecutionRoute


def test_repo_config_loads_as_demo_with_openapi_route() -> None:
    cfg = load_config()
    assert cfg.engine.env == "demo"
    assert cfg.engine.execution.route is ExecutionRoute.OPENAPI
    assert cfg.engine.symbol == "XAUUSD"


def test_risk_values_are_exact_decimals_matching_brief_5() -> None:
    r = load_risk()
    assert r.sizing.margin_usage == D("0.90")
    assert r.sizing.tranches == [D("0.60"), D("0.25"), D("0.15")]
    assert r.per_trade.max_loss_per_trade_pct == D("0.20")
    assert r.limits.daily_loss_pct == D("0.25")
    assert r.limits.trailing_dd_kill_pct == D("0.40")
    assert r.limits.hard_loss_kill_pct == D("0.50")
    assert r.margin_guard.block_entries_below_pct == D("100")
    assert r.margin_guard.close_worst_below_pct == D("70")


def test_config_is_frozen() -> None:
    r = load_risk()
    with pytest.raises(ValidationError):
        r.limits.daily_loss_pct = D("0.99")  # type: ignore[misc]


def test_loading_does_not_modify_risk_yaml() -> None:
    p = CONFIG_DIR / "risk.yaml"
    before = p.read_bytes()
    load_config()
    assert p.read_bytes() == before


@pytest.fixture
def cfg_dir(tmp_path: Path) -> Path:
    for name in ("default.yaml", "risk.yaml", "news_calendar.yaml"):
        shutil.copy(CONFIG_DIR / name, tmp_path / name)
    return tmp_path


def _edit(path: Path, fn: object) -> None:
    data = yaml.safe_load(path.read_text())
    fn(data)  # type: ignore[operator]
    path.write_text(yaml.safe_dump(data))


def test_live_requires_explicit_approval(cfg_dir: Path) -> None:
    _edit(cfg_dir / "default.yaml", lambda d: d.update(env="live"))
    with pytest.raises(LiveNotApproved):
        load_config(cfg_dir)
    assert load_config(cfg_dir, i_approve_live=True).engine.env == "live"


def test_env_override_reaches_engine_config(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XAU_API__PORT", "9999")
    assert load_config(cfg_dir).engine.api.port == 9999


def test_fix_execution_route_refused(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # ADR-009: cTrader FIX cannot attach SL/TP at placement (BRIEF §5.1, §12).
    monkeypatch.setenv("XAU_EXECUTION__ROUTE", "fix")
    with pytest.raises(ValidationError, match="cannot attach SL/TP"):
        load_config(cfg_dir)


def test_sl_tp_requirement_cannot_be_disabled(cfg_dir: Path) -> None:
    _edit(cfg_dir / "risk.yaml", lambda d: d["per_trade"].update(require_sl_and_tp=False))
    with pytest.raises(ValidationError, match="require_sl_and_tp"):
        load_config(cfg_dir)


def test_tranches_cannot_exceed_budget(cfg_dir: Path) -> None:
    _edit(cfg_dir / "risk.yaml", lambda d: d["sizing"].update(tranches=[0.7, 0.4]))
    with pytest.raises(ValidationError, match="sum"):
        load_config(cfg_dir)


def test_margin_guard_order(cfg_dir: Path) -> None:
    _edit(cfg_dir / "risk.yaml", lambda d: d["margin_guard"].update(close_worst_below_pct=120))
    with pytest.raises(ValidationError):
        load_config(cfg_dir)


def test_unknown_key_rejected(cfg_dir: Path) -> None:
    _edit(cfg_dir / "risk.yaml", lambda d: d["limits"].update(daily_loss_pctt=0.5))
    with pytest.raises(ValidationError):
        load_config(cfg_dir)


def test_news_events_parse(cfg_dir: Path) -> None:
    (cfg_dir / "news_calendar.yaml").write_text(
        'events:\n  - {name: "US NFP", time_utc: "2027-01-08T13:30:00Z", impact: high}\n'
    )
    ev = load_config(cfg_dir).news.events
    assert ev[0].name == "US NFP"
    assert ev[0].time_utc.utcoffset() is not None


def test_naive_news_time_rejected(cfg_dir: Path) -> None:
    (cfg_dir / "news_calendar.yaml").write_text(
        'events:\n  - {name: "X", time_utc: "2027-01-08T13:30:00", impact: high}\n'
    )
    with pytest.raises(ValidationError):
        load_config(cfg_dir)
