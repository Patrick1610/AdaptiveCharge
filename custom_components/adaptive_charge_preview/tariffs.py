"""Normalize explicitly configured contract components without double taxation."""

from dataclasses import replace
from datetime import datetime
from math import fsum
from typing import Any
from zoneinfo import ZoneInfo

from astral import Observer
from astral.sun import sunrise, sunset
from homeassistant.helpers.sun import get_astral_event_date

from .core.models import Tariff, finite
from .sources import local_time, state

ZONNEPLAN_BONUS = .10
ZONNEPLAN_BONUS_CAP_KWH = 7500
ZONNEPLAN_VAT_FACTOR = 1.21
ZONNEPLAN_FEE_EX_VAT = .0165
ZONNEPLAN_QUARTER_SECONDS = 900
ZONNEPLAN_MINIMUM_SHARE = .50
ZONNEPLAN_ZONE = ZoneInfo("Europe/Amsterdam")
ZONNEPLAN_CONTRACT_YEAR = 2027
ZONNEPLAN_2027 = datetime(ZONNEPLAN_CONTRACT_YEAR, 1, 1, tzinfo=ZONNEPLAN_ZONE).timestamp()
ZONNEPLAN_FLOOR_END = datetime(2030, 1, 1, tzinfo=ZONNEPLAN_ZONE).timestamp()
# Zonneplan defines bonus daylight by De Bilt, irrespective of the HA location.
DE_BILT = Observer(latitude=52.10, longitude=5.18)
UNKNOWN_EXPORT_WARNINGS = frozenset({
    "export_price_unknown_cost_estimate_incomplete",
    "export_contract_tax_unconfirmed",
    "export_contract_tax_expired",
    "zonneplan_market_price_unknown",
    "zonneplan_negative_export_rule_conflict",
    "zonneplan_export_requires_quarter_prices",
})


def _market_quarters(hass: Any, entity_id: str | None) -> dict[float, float]:
    """Read Enever's signed day-ahead prices in €/kWh excluding VAT."""
    source = state(hass, entity_id)
    if source is None or source.state in {"unknown", "unavailable"} or source.attributes.get("unit_of_measurement") != "EUR/kWh":
        return {}
    quotes: dict[float, float | None] = {}
    for attribute in ("prices_today", "prices_tomorrow"):
        entries = source.attributes.get(attribute)
        if not isinstance(entries, (list, tuple)):
            continue
        for item in entries:
            if not isinstance(item, dict):
                continue
            start = local_time(item.get("time"), hass.config.time_zone)
            if start is None or start % ZONNEPLAN_QUARTER_SECONDS:
                continue
            price = finite(item.get("price"))
            quotes[start] = price if quotes.get(start, price) == price else None
    step = ZONNEPLAN_QUARTER_SECONDS
    return {start: price for start, price in quotes.items()
            if price is not None and (quotes.get(start - step) is not None or quotes.get(start + step) is not None)}


def _quarter_export(quote: float, bonus: float, start: float) -> tuple[float, bool]:
    """Apply the floor to total compensation on a common ex-VAT basis.

    The contract also says a negative market quarter has negative compensation.
    A zero or positive result at a negative quote needs supplier confirmation.
    """
    total = quote + bonus
    if start < ZONNEPLAN_FLOOR_END:
        total = max(total, ZONNEPLAN_MINIMUM_SHARE * (quote + ZONNEPLAN_FEE_EX_VAT))
    if quote < 0 <= total:
        return quote * ZONNEPLAN_VAT_FACTOR, False
    return total * ZONNEPLAN_VAT_FACTOR, True


def export_tariffs(hass: Any, rows: list[Tariff], config: dict[str, Any], now: float) -> tuple[list[Tariff], list[str]]:
    """Normalize each interval under the Zonneplan contract in force then."""
    if config.get("export_contract", "unknown") != "zonneplan":
        return rows, []
    tax = finite(config.get("zonneplan_tax_eur_kwh"))
    import_fee = finite(config.get("zonneplan_import_fee_eur_kwh", .02))
    export_fee = finite(config.get("zonneplan_export_fee_eur_kwh", .02))
    try:
        expires = datetime.fromisoformat(str(config.get("zonneplan_tax_valid_until", ""))).date()
    except ValueError:
        expires = None
    legacy_confirmed = (
        expires is not None and tax is not None and 0 <= tax <= 1
        and import_fee is not None and 0 <= import_fee <= 1
        and export_fee is not None and -1 <= export_fee <= 1
    )
    market = _market_quarters(hass, config.get("zonneplan_market_price_entity")) if any(
        row.end > max(now, ZONNEPLAN_2027) for row in rows
    ) else {}
    warnings: list[str] = []
    counter = hass.states.get(config.get("bonus_export_ytd_entity", ""))
    used = finite(counter.state) if counter else None
    year = datetime.fromtimestamp(now, ZONNEPLAN_ZONE).year
    confirmed_counter = bool(counter and counter.attributes.get("unit_of_measurement") == "kWh" and used is not None and used >= 0 and
                             counter.attributes.get("year") in (None,year) and (counter.attributes.get("year") == year or config.get("bonus_export_year") == year) and
                             -60 <= now-counter.last_reported.timestamp() <= 36*3600)
    maximum = finite(config.get("maximum_export_kw", 22))
    allowance = max(0, ZONNEPLAN_BONUS_CAP_KWH-used) if confirmed_counter else None
    sample = counter.last_reported.timestamp() if confirmed_counter else now
    guaranteed_until = sample + allowance / maximum * 3600 if allowance is not None and maximum is not None and 0 < maximum <= 100 else None
    entitled = config.get("zonneplan_bonus_eligible") is True
    days = {}
    result = []
    for original in rows:
        intervals = (replace(original, end=ZONNEPLAN_2027), replace(original, start=ZONNEPLAN_2027)) if (
            original.start < ZONNEPLAN_2027 < original.end
        ) else (original,)
        for row in intervals:
            day = datetime.fromtimestamp(row.start, ZONNEPLAN_ZONE).date()
            new_contract = row.start >= ZONNEPLAN_2027
            if new_contract:
                # Export planning only needs live and forward market intervals.
                if row.end <= now:
                    result.append(replace(row, sell_known=False))
                    continue
                quarter = int(row.start // ZONNEPLAN_QUARTER_SECONDS) * ZONNEPLAN_QUARTER_SECONDS
                if row.end > quarter + ZONNEPLAN_QUARTER_SECONDS:
                    warnings.append("zonneplan_export_requires_quarter_prices")
                    result.append(replace(row, sell_known=False))
                    continue
                quote = market.get(quarter)
                if quote is None:
                    warnings.append("zonneplan_market_price_unknown")
                    result.append(replace(row, sell_known=False))
                    continue
                base, rebate = quote, ZONNEPLAN_FEE_EX_VAT
            elif not legacy_confirmed or expires < datetime.fromtimestamp(row.end - .001, ZONNEPLAN_ZONE).date():
                if row.end > now:
                    warnings.append("export_contract_tax_expired" if legacy_confirmed else "export_contract_tax_unconfirmed")
                result.append(replace(row, sell_known=False))
                continue
            else:
                base = row.buy - tax - import_fee + export_fee
                rebate = 0.0  # Under the old contract the rebate is in the base.
            if day not in days:
                if new_contract:
                    rise = sunrise(DE_BILT, day, ZONNEPLAN_ZONE)
                    setting = sunset(DE_BILT, day, ZONNEPLAN_ZONE)
                else:
                    rise = get_astral_event_date(hass, "sunrise", day)
                    setting = get_astral_event_date(hass, "sunset", day)
                days[day] = (rise.timestamp(), setting.timestamp()) if rise and setting else None
            daylight = days[day]
            cuts = {row.start, row.end, *(value for value in (daylight or ()) if row.start < value < row.end)}
            # The physical export ceiling gives a guaranteed part of an interval.
            # An estimate cannot spend the real counter or assume next year's balance.
            if new_contract and entitled and day.year == year and guaranteed_until is not None and daylight:
                if max(row.start, daylight[0]) < guaranteed_until < min(row.end, daylight[1]):
                    cuts.add(guaranteed_until)
            cuts = sorted(cuts)
            for start, end in zip(cuts, cuts[1:]):
                in_day = bool(daylight and daylight[0] <= start < daylight[1])
                headroom = day.year == year and bool(allowance) and guaranteed_until is not None and end <= guaranteed_until
                bonus = 0.0
                if entitled and in_day and (rebate or base > 0):
                    if headroom:
                        bonus = rebate + ZONNEPLAN_BONUS * max(0, base + rebate)
                    elif allowance != 0:
                        warnings.append("zonnebonus_counter_unknown_using_base_export" if allowance is None
                                        else "zonnebonus_headroom_unconfirmed_using_base_export")
                sell, known = _quarter_export(base, bonus, start) if new_contract else (base + bonus, True)
                if not known:
                    warnings.append("zonneplan_negative_export_rule_conflict")
                elif new_contract and sell < 0:
                    warnings.append("zonneplan_negative_export_before_monthly_settlement")
                result.append(replace(row, start=start, end=end, sell=sell, sell_known=known))
    return result, list(dict.fromkeys(warnings))


def export_is_known(warnings: list[str]) -> bool:
    """A conservative, disclosed bonus base still has a valid export value."""
    return UNKNOWN_EXPORT_WARNINGS.isdisjoint(warnings)


def estimate_zonneplan_month(month: str, quarters: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply the monthly zero floor to complete, measured and pre-priced export."""
    try:
        start = datetime.fromisoformat(f"{month}-01").replace(tzinfo=ZONNEPLAN_ZONE)
    except ValueError as exc:
        raise ValueError("Use a calendar month in YYYY-MM format") from exc
    if start.year < ZONNEPLAN_CONTRACT_YEAR or start.strftime("%Y-%m") != month:
        raise ValueError("Use a calendar month from January 2027 in YYYY-MM format")
    stop = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    expected = set(range(int(start.timestamp()), int(stop.timestamp()), ZONNEPLAN_QUARTER_SECONDS))
    measured = []
    signed_amounts = []
    for row in quarters:
        try:
            time = datetime.fromisoformat(row["start"])
        except ValueError as exc:
            raise ValueError("Quarter start must be an ISO timestamp with an offset") from exc
        if time.utcoffset() is None:
            raise ValueError("Quarter start must be an ISO timestamp with an offset")
        quarter = time.timestamp()
        if quarter not in expected:
            raise ValueError("Each quarter of the selected month must appear exactly once")
        expected.remove(quarter)
        kwh = finite(row["export_kwh"])
        rate = finite(row.get("rate_eur_kwh"))
        if kwh is None or kwh < 0 or kwh > 0 and rate is None:
            raise ValueError("Use non-negative measured export and a signed rate for each exported quarter")
        measured.append(kwh)
        signed_amounts.append(kwh * rate if kwh else 0.0)
    if expected:
        raise ValueError("The monthly calculation needs every quarter, including zero export")
    volume = fsum(measured)
    raw = fsum(signed_amounts)
    if finite(raw) is None or finite(volume) is None:
        raise ValueError("Invalid monthly export amount")
    total = max(0.0, raw)
    return {
        "month": month,
        "export_kwh": volume,
        "before_adjustment_eur": raw,
        "adjustment_eur": total - raw,
        "estimated_total_eur": total,
        "average_eur_kwh": total / volume if volume else None,
    }
