"""Build the engine ``SymbolSpec`` from Open API symbol data (never hardcoded, BRIEF §12).

Unverified on demo (Open API app not yet active), flagged in findings §5:
- tier ``leverage`` is taken as a plain ratio (``ProtoOATrader`` uses ``leverageInCents``,
  the tier field documents no scaling);
- USD_PER_LOT commission is per side (cTrader charges each deal).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from engine.contracts import ClosedWindow, LeverageTier, SessionInterval, SymbolSpec
from engine.transport.convert import lots_from_volume
from engine.transport.proto import OpenApiModelMessages_pb2 as model

WEEK_S: Final = 7 * 86_400
_PRECISE: Final = Decimal(10) ** 8  # non-percentage commission rates are x10^8
_PRECISE_PCT: Final = Decimal(10) ** 5  # percentage-of-value rates are x10^5
UNLIMITED_NOTIONAL: Final = Decimal(10) ** 15


class SpecError(ValueError):
    """The broker's symbol data cannot be turned into a safe spec."""


@dataclass(frozen=True, slots=True)
class SymbolExtras:
    """Broker facts the frozen SymbolSpec contract has no field for (kept by the gateway)."""

    lot_size: int  # cents of units per lot
    step_volume: int
    min_volume: int
    min_commission: Decimal | None  # per deal, in min_commission_asset
    min_commission_asset: str | None
    commission_type: str
    sl_distance: int | None
    tp_distance: int | None


def commission_per_lot_side(
    sym: model.ProtoOASymbol, contract_size: Decimal, ref_price: Decimal | None, quote_asset: str
) -> Decimal:
    if not sym.HasField("preciseTradingCommissionRate"):
        raise SpecError("symbol has no preciseTradingCommissionRate")
    rate = Decimal(sym.preciseTradingCommissionRate)
    ctype = sym.commissionType
    if ctype == model.USD_PER_LOT:
        return rate / _PRECISE
    if ctype == model.QUOTE_CCY_PER_LOT:
        if quote_asset != "USD":
            raise SpecError(f"QUOTE_CCY_PER_LOT commission in {quote_asset} is not supported")
        return rate / _PRECISE
    if ref_price is None or ref_price <= 0:
        raise SpecError("a reference price is required for notional-based commission")
    if quote_asset != "USD":
        raise SpecError(f"notional commission needs {quote_asset}->USD conversion")
    notional_usd = contract_size * ref_price
    if ctype == model.USD_PER_MILLION_USD:
        return rate / _PRECISE * notional_usd / Decimal(1_000_000)
    if ctype == model.PERCENTAGE_OF_VALUE:
        return rate / _PRECISE_PCT / Decimal(100) * notional_usd
    raise SpecError(f"unknown commission type {ctype}")


def min_commission_per_side(sym: model.ProtoOASymbol, quote_asset: str) -> Decimal | None:
    """Minimum commission per deal (= per side) in USD, or None if the symbol has none.

    ``minCommissionType`` CURRENCY means ``minCommissionAsset`` (default "USD");
    QUOTE_CURRENCY means the symbol's quote asset. Anything other than USD is refused
    rather than converted with a guessed rate (SymbolSpec money is USD)."""
    if not sym.HasField("preciseMinCommission") or sym.preciseMinCommission <= 0:
        return None
    if sym.minCommissionType == model.QUOTE_CURRENCY:
        asset = quote_asset
    else:
        asset = sym.minCommissionAsset or "USD"
    if asset.upper() != "USD":
        raise SpecError(f"minimum commission in {asset} is not supported (needs USD)")
    return Decimal(sym.preciseMinCommission) / _PRECISE


def leverage_tiers(
    lev: model.ProtoOADynamicLeverage | None, account_leverage_in_cents: int | None
) -> list[LeverageTier]:
    if lev is not None and len(lev.tiers) > 0:
        tiers = sorted(lev.tiers, key=lambda t: t.volume)
        out = [
            LeverageTier(notional_upto=Decimal(t.volume) / 100, leverage=int(t.leverage))
            for t in tiers
        ]
        # The last tier also applies above its volume (docs): extend it to "unlimited".
        last = out[-1]
        out[-1] = LeverageTier(notional_upto=UNLIMITED_NOTIONAL, leverage=last.leverage)
        return out
    if account_leverage_in_cents:
        lev_ratio = account_leverage_in_cents // 100
        return [LeverageTier(notional_upto=UNLIMITED_NOTIONAL, leverage=max(1, lev_ratio))]
    raise SpecError("no dynamic leverage and no account leverage")


def weekly_schedule_utc(
    intervals: list[tuple[int, int]], tz_name: str, at: dt.datetime
) -> list[SessionInterval]:
    """Broker intervals (seconds from Sunday 00:00 in ``tz_name``) -> UTC weekly intervals
    (seconds from Sunday 00:00 UTC), using the UTC offsets in force around ``at``. Intervals
    that cross the UTC week boundary are split; adjacent pieces are merged."""
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except ZoneInfoNotFoundError:
        raise SpecError(f"unknown schedule time zone {tz_name!r}") from None
    local_now = at.astimezone(tz)
    days_since_sunday = (local_now.weekday() + 1) % 7
    sunday_local = (local_now - dt.timedelta(days=days_since_sunday)).replace(
        hour=0, minute=0, second=0, microsecond=0, tzinfo=None
    )
    pieces: list[tuple[int, int]] = []
    for start_s, end_s in intervals:
        if not 0 <= start_s < end_s <= WEEK_S:
            raise SpecError(f"bad schedule interval {start_s}-{end_s}")
        s_utc = _local_week_offset_to_utc(sunday_local, start_s, tz)
        e_utc = _local_week_offset_to_utc(sunday_local, end_s, tz)
        s_w = _utc_week_seconds(s_utc)
        length = int((e_utc - s_utc).total_seconds())
        if s_w + length <= WEEK_S:
            pieces.append((s_w, s_w + length))
        else:
            pieces.append((s_w, WEEK_S))
            pieces.append((0, s_w + length - WEEK_S))
    pieces.sort()
    merged: list[tuple[int, int]] = []
    for s, e in pieces:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return [SessionInterval(start_s=s, end_s=e) for s, e in merged]


def _local_week_offset_to_utc(
    sunday_local: dt.datetime, offset_s: int, tz: ZoneInfo
) -> dt.datetime:
    local = (sunday_local + dt.timedelta(seconds=offset_s)).replace(tzinfo=tz)
    return local.astimezone(dt.UTC)


def _utc_week_seconds(t: dt.datetime) -> int:
    days_since_sunday = (t.weekday() + 1) % 7
    return days_since_sunday * 86_400 + t.hour * 3600 + t.minute * 60 + t.second


HOLIDAY_HORIZON_DAYS: Final = 366


def holiday_windows(
    holidays: list[model.ProtoOAHoliday],
    now: dt.datetime,
    horizon_days: int = HOLIDAY_HORIZON_DAYS,
) -> list[ClosedWindow]:
    """Open API holidays -> absolute UTC windows (ADR-016) overlapping [now, now + horizon].

    ``holidayDate`` is days since 1970-01-01 (the holiday's own calendar date).
    ``startSecond``/``endSecond`` are wall-clock seconds from 00:00 of that date in the
    holiday's ``scheduleTimeZone``, so an early close "at 17:00" stays 17:00 local across DST.
    Missing start/end means the whole day. Recurring holidays repeat every year on the same
    month/day (a 29 February holiday only in leap years).
    """
    end_horizon = now + dt.timedelta(days=horizon_days)
    out: dict[tuple[str, int, int], ClosedWindow] = {}
    for h in holidays:
        try:
            tz = ZoneInfo(h.scheduleTimeZone or "UTC")
        except ZoneInfoNotFoundError:
            raise SpecError(f"unknown holiday time zone {h.scheduleTimeZone!r}") from None
        base = dt.date(1970, 1, 1) + dt.timedelta(days=int(h.holidayDate))
        start_s = int(h.startSecond) if h.HasField("startSecond") else 0
        end_s = int(h.endSecond) if h.HasField("endSecond") else 86_400
        if end_s <= start_s:
            raise SpecError(f"holiday {h.name!r} ends before it starts")
        if h.isRecurring:
            dates = []
            for year in range(now.year - 1, end_horizon.year + 1):
                try:
                    dates.append(base.replace(year=year))
                except ValueError:  # 29 February in a non-leap year
                    continue
        else:
            dates = [base]
        for d in dates:
            midnight = dt.datetime.combine(d, dt.time())
            start = (midnight + dt.timedelta(seconds=start_s)).replace(tzinfo=tz).astimezone(dt.UTC)
            end = (midnight + dt.timedelta(seconds=end_s)).replace(tzinfo=tz).astimezone(dt.UTC)
            if end <= now or start >= end_horizon:
                continue
            w = ClosedWindow(
                name=h.name,
                start_ns=int(start.timestamp()) * 1_000_000_000,
                end_ns=int(end.timestamp()) * 1_000_000_000,
            )
            out[(w.name, w.start_ns, w.end_ns)] = w
    return sorted(out.values(), key=lambda w: (w.start_ns, w.end_ns))


def build_symbol_spec(
    *,
    name: str,
    sym: model.ProtoOASymbol,
    leverage: model.ProtoOADynamicLeverage | None,
    account_leverage_in_cents: int | None,
    quote_asset: str,
    ref_price: Decimal | None,
    now: dt.datetime,
    fix_symbol_id: int | None = None,
) -> tuple[SymbolSpec, SymbolExtras]:
    if not sym.HasField("lotSize") or sym.lotSize <= 0:
        raise SpecError("symbol has no lotSize")
    for f in ("minVolume", "stepVolume", "maxVolume"):
        if not sym.HasField(f):
            raise SpecError(f"symbol has no {f}")
    lot_size = int(sym.lotSize)
    contract_size = Decimal(lot_size) / 100  # units (oz) per lot
    spec = SymbolSpec(
        symbol_id=int(sym.symbolId),
        name=name,
        digits=int(sym.digits),
        pip_position=int(sym.pipPosition),
        contract_size=contract_size,
        min_lots=lots_from_volume(sym.minVolume, lot_size),
        step_lots=lots_from_volume(sym.stepVolume, lot_size),
        max_lots=lots_from_volume(sym.maxVolume, lot_size),
        commission_per_lot_side=commission_per_lot_side(sym, contract_size, ref_price, quote_asset),
        leverage_tiers=leverage_tiers(leverage, account_leverage_in_cents),
        schedule=weekly_schedule_utc(
            [(i.startSecond, i.endSecond) for i in sym.schedule], sym.scheduleTimeZone, now
        ),
        fix_symbol_id=fix_symbol_id,
        min_commission_per_side=min_commission_per_side(sym, quote_asset),
        holidays=holiday_windows(list(sym.holiday), now),
    )
    extras = SymbolExtras(
        lot_size=lot_size,
        step_volume=int(sym.stepVolume),
        min_volume=int(sym.minVolume),
        min_commission=Decimal(sym.preciseMinCommission) / _PRECISE
        if sym.HasField("preciseMinCommission")
        else None,
        min_commission_asset=sym.minCommissionAsset if sym.HasField("minCommissionAsset") else None,
        commission_type=model.ProtoOACommissionType.Name(sym.commissionType),
        sl_distance=int(sym.slDistance) if sym.HasField("slDistance") else None,
        tp_distance=int(sym.tpDistance) if sym.HasField("tpDistance") else None,
    )
    return spec, extras
