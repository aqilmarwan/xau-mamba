"""Configuration loader (owner: lead).

``load_config()`` reads ``config/default.yaml`` (with optional ``XAU_*`` env overrides) and
the human-locked ``config/risk.yaml``. ``risk.yaml`` is only ever *read*: the models are
frozen, and nothing in the engine writes config files.

Secrets are NOT handled here: transports load ``CTRADER_*`` / ``FIX_*`` keys from the env
file at runtime and never log them.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar, Literal, Self

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from engine.contracts import ExecutionRoute

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = REPO_ROOT / "config"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ---------------------------------------------------------------- risk.yaml (locked)


class SizingMode(StrEnum):
    FULL_MARGIN_COMPOUND = "full_margin_compound"
    FIXED_FRACTIONAL = "fixed_fractional"


class FixedFractionalConfig(_Frozen):
    risk_per_trade_pct: Decimal = Field(gt=0, le=1)
    max_effective_leverage: int = Field(gt=0)


class SizingConfig(_Frozen):
    mode: SizingMode
    margin_usage: Decimal = Field(gt=0, le=1)
    max_positions: int = Field(ge=1)
    tranches: list[Decimal]
    add_requires_all_in_profit: bool
    add_requires_sl_at_breakeven: bool
    fixed_fractional: FixedFractionalConfig

    @model_validator(mode="after")
    def _tranches(self) -> Self:
        if not self.tranches or any(t <= 0 for t in self.tranches):
            raise ValueError("tranches must be non-empty and positive")
        if sum(self.tranches) > 1:
            raise ValueError("tranches must sum to <= 1")
        if len(self.tranches) > self.max_positions:
            raise ValueError("more tranches than max_positions")
        return self


class PerTradeConfig(_Frozen):
    require_sl_and_tp: bool
    max_loss_per_trade_pct: Decimal = Field(gt=0, le=1)
    slippage_buffer_points: Decimal = Field(ge=0)

    @model_validator(mode="after")
    def _sltp(self) -> Self:
        if not self.require_sl_and_tp:
            raise ValueError("require_sl_and_tp must be true (BRIEF §12)")
        return self


class LimitsConfig(_Frozen):
    daily_loss_pct: Decimal = Field(gt=0, le=1)
    consecutive_losses: int = Field(ge=1)
    cooldown_minutes: int = Field(ge=0)
    trailing_dd_kill_pct: Decimal = Field(gt=0, le=1)
    hard_loss_kill_pct: Decimal = Field(gt=0, le=1)
    max_orders_per_minute: int = Field(ge=1)


class MarginGuardConfig(_Frozen):
    block_entries_below_pct: Decimal = Field(gt=0)
    close_worst_below_pct: Decimal = Field(gt=0)

    @model_validator(mode="after")
    def _order(self) -> Self:
        if self.close_worst_below_pct >= self.block_entries_below_pct:
            raise ValueError("close_worst_below_pct must be below block_entries_below_pct")
        return self


class FiltersConfig(_Frozen):
    max_spread: Decimal = Field(gt=0)
    daily_break_buffer_minutes: int = Field(ge=0)
    flatten_before_daily_break: bool
    news_buffer_minutes: int = Field(ge=0)
    flatten_before_news: bool
    friday_flatten_minutes_before_close: int = Field(ge=0)
    stale_after_seconds: Decimal = Field(gt=0)


class GateConfig(_Frozen):
    sharpe_threshold: Decimal
    min_trades: int = Field(ge=0)
    window_trades: int = Field(ge=1)
    shadow_when_disabled: bool


class KillSwitchConfig(_Frozen):
    manual_reset_only: bool
    flag_file: Path


class RiskConfig(_Frozen):
    sizing: SizingConfig
    per_trade: PerTradeConfig
    limits: LimitsConfig
    margin_guard: MarginGuardConfig
    filters: FiltersConfig
    gate: GateConfig
    kill_switch: KillSwitchConfig


# ---------------------------------------------------------------- news_calendar.yaml


class NewsEvent(_Frozen):
    name: str
    time_utc: AwareDatetime  # must carry a timezone (use Z for UTC)
    impact: Literal["high", "medium"]


class NewsCalendar(_Frozen):
    events: list[NewsEvent] = Field(default_factory=list)

    @field_validator("events", mode="before")
    @classmethod
    def _none_is_empty(cls, v: Any) -> Any:
        # `events:` with only commented-out entries parses as None.
        return [] if v is None else v


# ---------------------------------------------------------------- default.yaml


class ExecutionConfig(_Frozen):
    route: ExecutionRoute = ExecutionRoute.OPENAPI

    @model_validator(mode="after")
    def _route(self) -> Self:
        if self.route is ExecutionRoute.FIX:
            raise ValueError(
                "execution.route=fix is refused: cTrader FIX cannot attach SL/TP at placement "
                "(ADR-009). Use openapi."
            )
        return self


class OpenApiConfig(_Frozen):
    host_demo: str
    host_live: str
    port: int
    heartbeat_s: float = Field(gt=0)
    request_timeout_s: float = Field(gt=0)
    rate_limit_per_s: int = Field(gt=0)
    historical_rate_limit_per_s: int = Field(gt=0)


class FixConfig(_Frozen):
    heartbeat_s: int = Field(gt=0)
    request_timeout_s: float = Field(gt=0)
    rate_limit_per_s: int = Field(gt=0)
    seqnum_store: Path
    use_quote_session: bool


class ReconnectConfig(_Frozen):
    initial_backoff_s: float = Field(gt=0)
    max_backoff_s: float = Field(gt=0)
    jitter: float = Field(ge=0, le=1)


class MarketDataConfig(_Frozen):
    record_ticks: bool
    gap_alert_s: float = Field(gt=0)


class ApiConfig(_Frozen):
    host: str
    port: int
    bind_lan: bool
    ws_tick_hz: float = Field(gt=0)


class StorageConfig(_Frozen):
    sqlite_path: Path
    ticks_dir: Path
    bars_dir: Path
    runs_dir: Path


class BacktestConfig(_Frozen):
    latency_ms: int = Field(ge=0)
    slippage_points: Decimal = Field(ge=0)
    latency_jitter_ms: int = Field(default=0, ge=0)
    limit_through_points: Decimal | None = Field(default=None, gt=0)  # None = one price step
    tp_fill: Literal["worse_of_next_tick", "limit_price"] = "worse_of_next_tick"
    marketable_limit: Literal["reject", "fill_at_market"] = "reject"  # UNVERIFIED on cTrader
    market_sltp: Literal["relative", "absolute"] = "relative"
    broker_stop_out_pct: Decimal = Field(default=Decimal(50), gt=0)


class PreflightConfig(_Frozen):
    """Startup checks (BRIEF §11)."""

    max_clock_skew_s: float = Field(default=2.0, gt=0)  # |broker tick time - local time|
    first_tick_timeout_s: float = Field(default=30.0, gt=0)


class EngineRuntimeConfig(_Frozen):
    loop_timer_s: float = Field(default=1.0, gt=0)  # drives check_limits with no ticks
    margin_refresh_s: float = Field(default=5.0, gt=0)  # ExpectedMargin cache refresh
    margin_max_age_s: float = Field(default=60.0, gt=0)  # older -> fail closed (0)
    spec_refresh_s: float = Field(default=300.0, gt=0)  # DST / holiday / leverage changes


class StrategyConfig(_Frozen):
    enabled: bool
    params: dict[str, Any] = Field(default_factory=dict)


class _YamlSource(PydanticBaseSettingsSource):
    """Lowest-priority source: the parsed default.yaml mapping."""

    def __init__(self, settings_cls: type[BaseSettings], data: dict[str, Any]) -> None:
        super().__init__(settings_cls)
        self._data = data

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self._data.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._data)


class EngineConfig(BaseSettings):
    """config/default.yaml. Env overrides (higher priority) use the ``XAU_`` prefix and
    ``__`` nesting, e.g. ``XAU_EXECUTION__ROUTE=openapi``. Use ``EngineConfig.from_yaml``."""

    model_config = SettingsConfigDict(
        env_prefix="XAU_", env_nested_delimiter="__", extra="forbid", frozen=True
    )

    _yaml_data: ClassVar[dict[str, Any]] = {}

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # No dotenv/secret sources: secrets are loaded by the transports, never here.
        return (init_settings, env_settings, _YamlSource(settings_cls, cls._yaml_data))

    @classmethod
    def from_yaml(cls, path: Path) -> EngineConfig:
        data = _floats_to_str(_read_yaml(path))
        bound = type(cls.__name__, (cls,), {"_yaml_data": data})
        return cls.model_validate(bound().model_dump())

    env: Literal["demo", "live"]
    symbol: str
    timeframes: list[str]
    execution: ExecutionConfig
    openapi: OpenApiConfig
    fix: FixConfig
    reconnect: ReconnectConfig
    market_data: MarketDataConfig
    api: ApiConfig
    storage: StorageConfig
    backtest: BacktestConfig
    strategies: dict[str, StrategyConfig]
    display_tz: str
    preflight: PreflightConfig = PreflightConfig()
    runtime: EngineRuntimeConfig = EngineRuntimeConfig()


class LiveNotApproved(RuntimeError):
    """env=live without explicit human approval (CLAUDE.md hard rule)."""


class AppConfig(_Frozen):
    engine: EngineConfig
    risk: RiskConfig
    news: NewsCalendar


def _read_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping")
    return data


def load_risk(path: Path | None = None) -> RiskConfig:
    """Load the locked risk config. Decimals are parsed from the YAML text, not floats."""
    raw = _read_yaml(path or CONFIG_DIR / "risk.yaml")
    return RiskConfig.model_validate(_floats_to_str(raw))


def _floats_to_str(obj: Any) -> Any:
    # YAML parses 0.20 as float; route it through str so Decimal("0.2") is exact.
    if isinstance(obj, float):
        return repr(obj)
    if isinstance(obj, dict):
        return {k: _floats_to_str(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_floats_to_str(v) for v in obj]
    return obj


def load_config(config_dir: Path | None = None, *, i_approve_live: bool = False) -> AppConfig:
    d = config_dir or CONFIG_DIR
    engine = EngineConfig.from_yaml(d / "default.yaml")
    if engine.env == "live" and not i_approve_live:
        raise LiveNotApproved(
            "env=live requires --i-approve-live and an explicit human decision (CLAUDE.md)"
        )
    news_path = d / "news_calendar.yaml"
    news = (
        NewsCalendar.model_validate(_read_yaml(news_path)) if news_path.exists() else NewsCalendar()
    )
    return AppConfig(engine=engine, risk=load_risk(d / "risk.yaml"), news=news)
