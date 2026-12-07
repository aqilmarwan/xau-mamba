from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from engine.transport import convert as cv
from engine.transport.proto import OpenApiModelMessages_pb2 as model
from engine.transport.spec import (
    WEEK_S,
    SpecError,
    build_symbol_spec,
    commission_per_lot_side,
    holiday_windows,
    leverage_tiers,
    min_commission_per_side,
    weekly_schedule_utc,
)
from tests.unit.transport.fake_broker_wire import xau_symbol

WED = dt.datetime(2026, 12, 9, 12, 0, tzinfo=dt.UTC)  # winter: London = UTC
JUL = dt.datetime(2026, 7, 8, 12, 0, tzinfo=dt.UTC)  # summer: London = UTC+1


# ---------------------------------------------------------------------- convert


def test_price_points_roundtrip() -> None:
    assert cv.price_from_points(265012345, 2) == Decimal("2650.12")
    assert cv.price_from_points(265012500, 2) == Decimal("2650.12")  # half-even
    assert cv.price_from_points(123000, 5) == Decimal("1.23000")


def test_price_double() -> None:
    assert cv.price_from_double(2650.1, 2) == Decimal("2650.10")
    assert cv.price_to_double(Decimal("2650.10"), 2) == 2650.1
    with pytest.raises(cv.EncodingError):
        cv.price_to_double(Decimal("2650.105"), 2)


def test_volume_lots_exact() -> None:
    assert cv.volume_from_lots(Decimal("0.01"), 10_000, 100) == 100
    assert cv.volume_from_lots(Decimal("1.5"), 10_000, 100) == 15_000
    assert cv.lots_from_volume(100, 10_000) == Decimal("0.01")
    with pytest.raises(cv.EncodingError, match="step"):
        cv.volume_from_lots(Decimal("0.015"), 10_000, 100)
    with pytest.raises(cv.EncodingError, match="whole"):
        cv.volume_from_lots(Decimal("0.00001"), 10_000)
    with pytest.raises(cv.EncodingError, match="positive"):
        cv.volume_from_lots(Decimal(0), 10_000)


def test_distance_points() -> None:
    assert cv.distance_to_points(Decimal("10.00")) == 1_000_000
    with pytest.raises(cv.EncodingError):
        cv.distance_to_points(Decimal("-1"))
    with pytest.raises(cv.EncodingError):
        cv.distance_to_points(Decimal("0.000001"))


def test_money_and_time() -> None:
    assert cv.money(10053099944, 8) == Decimal("100.53099944")
    assert cv.money(12500, 2) == Decimal("125.00")
    assert cv.ms_to_ns(5) == 5_000_000
    assert cv.ns_to_ms(5_999_999) == 5


# ---------------------------------------------------------------------- commission


def sym_with(ctype: int, rate: int) -> model.ProtoOASymbol:
    return xau_symbol(commissionType=ctype, preciseTradingCommissionRate=rate)


def test_commission_usd_per_lot() -> None:
    assert commission_per_lot_side(
        sym_with(model.USD_PER_LOT, 350_000_000), Decimal(100), None, "USD"
    ) == Decimal("3.5")


def test_commission_usd_per_million_needs_price() -> None:
    sym = sym_with(model.USD_PER_MILLION_USD, 3_500_000_000)  # 35 USD per 1M notional
    # 1 lot = 100 oz * 2650 = 265,000 USD -> 35 * 0.265 = 9.275
    assert commission_per_lot_side(sym, Decimal(100), Decimal(2650), "USD") == Decimal("9.275")
    with pytest.raises(SpecError, match="reference price"):
        commission_per_lot_side(sym, Decimal(100), None, "USD")


def test_commission_percentage() -> None:
    sym = sym_with(model.PERCENTAGE_OF_VALUE, 500)  # 0.005 %
    assert commission_per_lot_side(sym, Decimal(100), Decimal(2000), "USD") == Decimal("10")


def test_commission_rejects_non_usd_and_missing_rate() -> None:
    with pytest.raises(SpecError, match="EUR"):
        commission_per_lot_side(sym_with(model.QUOTE_CCY_PER_LOT, 1), Decimal(1), None, "EUR")
    sym = xau_symbol()
    sym.ClearField("preciseTradingCommissionRate")
    with pytest.raises(SpecError, match="precise"):
        commission_per_lot_side(sym, Decimal(1), None, "USD")


# ---------------------------------------------------------------------- leverage


def test_leverage_tiers_sorted_and_last_unlimited() -> None:
    lev = model.ProtoOADynamicLeverage(leverageId=1)
    lev.tiers.add(volume=500_000_000, leverage=100)
    lev.tiers.add(volume=100_000_000, leverage=500)
    tiers = leverage_tiers(lev, None)
    assert [(t.notional_upto, t.leverage) for t in tiers] == [
        (Decimal(1_000_000), 500),
        (Decimal(10) ** 15, 100),
    ]


def test_leverage_falls_back_to_account() -> None:
    tiers = leverage_tiers(None, 50_000)
    assert [t.leverage for t in tiers] == [500]
    with pytest.raises(SpecError):
        leverage_tiers(None, None)


# ---------------------------------------------------------------------- schedule


def test_schedule_utc_passthrough() -> None:
    out = weekly_schedule_utc([(3600, 7200)], "UTC", WED)
    assert [(i.start_s, i.end_s) for i in out] == [(3600, 7200)]


def test_schedule_converts_timezone_with_dst() -> None:
    # Monday 09:00-10:00 London
    iv = [(86_400 + 9 * 3600, 86_400 + 10 * 3600)]
    winter = weekly_schedule_utc(iv, "Europe/London", WED)
    summer = weekly_schedule_utc(iv, "Europe/London", JUL)
    assert (winter[0].start_s, winter[0].end_s) == (86_400 + 9 * 3600, 86_400 + 10 * 3600)
    assert (summer[0].start_s, summer[0].end_s) == (86_400 + 8 * 3600, 86_400 + 9 * 3600)


def test_schedule_splits_across_week_boundary() -> None:
    # Sunday 00:00-05:00 Moscow (UTC+3) = Saturday 21:00 -> Sunday 02:00 UTC: wraps the week
    out = weekly_schedule_utc([(0, 5 * 3600)], "Europe/Moscow", WED)
    assert [(i.start_s, i.end_s) for i in out] == [(0, 2 * 3600), (WEEK_S - 3 * 3600, WEEK_S)]


def test_schedule_shift_without_wrap() -> None:
    # Sunday 00:00-02:00 Moscow = Saturday 21:00-23:00 UTC
    out = weekly_schedule_utc([(0, 2 * 3600)], "Europe/Moscow", WED)
    assert [(i.start_s, i.end_s) for i in out] == [(WEEK_S - 3 * 3600, WEEK_S - 3600)]


def test_schedule_merges_adjacent_pieces() -> None:
    out = weekly_schedule_utc([(0, 100), (100, 200)], "UTC", WED)
    assert [(i.start_s, i.end_s) for i in out] == [(0, 200)]


def test_schedule_rejects_bad_input() -> None:
    with pytest.raises(SpecError, match="time zone"):
        weekly_schedule_utc([(0, 1)], "Mars/Olympus", WED)
    with pytest.raises(SpecError, match="interval"):
        weekly_schedule_utc([(10, 5)], "UTC", WED)


# ---------------------------------------------------------------------- full spec


def test_build_spec_and_extras() -> None:
    spec, extras = build_symbol_spec(
        name="XAUUSD",
        sym=xau_symbol(),
        leverage=None,
        account_leverage_in_cents=50_000,
        quote_asset="USD",
        ref_price=None,
        now=WED,
    )
    assert (spec.contract_size, spec.min_lots, spec.max_lots) == (
        Decimal(100),
        Decimal("0.01"),
        Decimal(50),
    )
    assert extras.lot_size == 10_000
    assert extras.min_commission == Decimal("0.1")
    assert extras.commission_type == "USD_PER_LOT"


@pytest.mark.parametrize("field", ["lotSize", "minVolume", "stepVolume", "maxVolume"])
def test_build_spec_requires_volume_fields(field: str) -> None:
    sym = xau_symbol()
    sym.ClearField(field)
    with pytest.raises(SpecError):
        build_symbol_spec(
            name="XAUUSD",
            sym=sym,
            leverage=None,
            account_leverage_in_cents=50_000,
            quote_asset="USD",
            ref_price=None,
            now=WED,
        )


def test_min_commission_in_usd() -> None:
    sym = xau_symbol(preciseMinCommission=25_000_000)  # 0.25, default asset USD
    assert min_commission_per_side(sym, "USD") == Decimal("0.25")
    quote = xau_symbol(preciseMinCommission=25_000_000, minCommissionType=model.QUOTE_CURRENCY)
    assert min_commission_per_side(quote, "USD") == Decimal("0.25")
    with pytest.raises(SpecError, match="EUR"):
        min_commission_per_side(quote, "EUR")
    eur = xau_symbol(preciseMinCommission=1, minCommissionAsset="EUR")
    with pytest.raises(SpecError, match="EUR"):
        min_commission_per_side(eur, "USD")


def test_no_min_commission() -> None:
    sym = xau_symbol()
    sym.ClearField("preciseMinCommission")
    assert min_commission_per_side(sym, "USD") is None
    assert min_commission_per_side(xau_symbol(preciseMinCommission=0), "USD") is None


# ---------------------------------------------------------------------- holidays (ADR-016)


def holiday(
    name: str,
    day: dt.date,
    *,
    tz: str = "UTC",
    recurring: bool = False,
    start_s: int | None = None,
    end_s: int | None = None,
) -> model.ProtoOAHoliday:
    h = model.ProtoOAHoliday(
        holidayId=1,
        name=name,
        scheduleTimeZone=tz,
        holidayDate=(day - dt.date(1970, 1, 1)).days,
        isRecurring=recurring,
    )
    if start_s is not None:
        h.startSecond = start_s
    if end_s is not None:
        h.endSecond = end_s
    return h


def utc_ns(*args: int) -> int:
    return int(dt.datetime(*args, tzinfo=dt.UTC).timestamp()) * 10**9


def test_recurring_holiday_covers_the_next_twelve_months() -> None:
    xmas = holiday("Christmas", dt.date(2019, 12, 25), recurring=True)
    ws = holiday_windows([xmas], WED)  # now = 2026-12-09, horizon to 2027-12-10
    assert [(w.start_ns, w.end_ns) for w in ws] == [(utc_ns(2026, 12, 25), utc_ns(2026, 12, 26))]
    longer = holiday_windows([xmas], WED, horizon_days=400)  # repeats every year
    assert [w.start_ns for w in longer] == [utc_ns(2026, 12, 25), utc_ns(2027, 12, 25)]


def test_dst_timezone_holiday_uses_local_wall_clock() -> None:
    july4 = holiday("Independence Day", dt.date(2027, 7, 4), tz="America/New_York")
    thanks = holiday("Thanksgiving", dt.date(2027, 11, 25), tz="America/New_York")
    (w1,) = holiday_windows([july4], WED)
    (w2,) = holiday_windows([thanks], WED)
    assert (w1.start_ns, w1.end_ns) == (utc_ns(2027, 7, 4, 4), utc_ns(2027, 7, 5, 4))  # EDT
    assert (w2.start_ns, w2.end_ns) == (utc_ns(2027, 11, 25, 5), utc_ns(2027, 11, 26, 5))  # EST


def test_early_close() -> None:
    eve = holiday(
        "Christmas Eve early close",
        dt.date(2026, 12, 24),
        tz="America/New_York",
        start_s=13 * 3600,
        end_s=86_400,
    )
    (w,) = holiday_windows([eve], WED)
    assert (w.start_ns, w.end_ns) == (utc_ns(2026, 12, 24, 18), utc_ns(2026, 12, 25, 5))
    assert w.name == "Christmas Eve early close"


def test_past_and_far_holidays_excluded_and_leap_day() -> None:
    past = holiday("old", dt.date(2025, 1, 1))
    far = holiday("far", dt.date(2028, 6, 1))
    leap = holiday("leap", dt.date(2024, 2, 29), recurring=True)
    ws = holiday_windows([past, far, leap], WED)
    assert ws == []  # 2027 has no 29 February; 2028 is beyond the horizon


def test_ongoing_holiday_is_kept_and_bad_input_refused() -> None:
    today = holiday("today", dt.date(2026, 12, 9))
    assert [w.name for w in holiday_windows([today], WED)] == ["today"]
    with pytest.raises(SpecError, match="ends before"):
        holiday_windows([holiday("x", dt.date(2027, 1, 1), start_s=10, end_s=5)], WED)
    with pytest.raises(SpecError, match="time zone"):
        holiday_windows([holiday("x", dt.date(2027, 1, 1), tz="Nowhere/City")], WED)


def test_spec_carries_holidays() -> None:
    sym = xau_symbol()
    sym.holiday.append(holiday("New Year", dt.date(2027, 1, 1), recurring=True))
    spec, _ = build_symbol_spec(
        name="XAUUSD",
        sym=sym,
        leverage=None,
        account_leverage_in_cents=50_000,
        quote_asset="USD",
        ref_price=None,
        now=WED,
    )
    assert [w.start_ns for w in spec.holidays] == [utc_ns(2027, 1, 1)]
