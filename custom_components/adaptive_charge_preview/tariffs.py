"""Normalize explicitly configured contract components without double taxation."""

from dataclasses import replace
from datetime import datetime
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
ZONNEPLAN_2027 = datetime(2027, 1, 1, tzinfo=ZONNEPLAN_ZONE).timestamp()
ZONNEPLAN_FLOOR_END = datetime(2030, 1, 1, tzinfo=ZONNEPLAN_ZONE).timestamp()
# Zonneplan defines bonus daylight by De Bilt, irrespective of the HA location.
DE_BILT = Observer(latitude=52.10, longitude=5.18)
UNKNOWN_EXPORT_WARNINGS = frozenset({
    "export_price_unknown_cost_estimate_incomplete",
    "export_contract_tax_unconfirmed",
    "export_contract_tax_expired",
    "zonneplan_market_price_unknown",
    "zonneplan_quarter_floor_unconfirmed",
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
                    result.append(row)
                    continue
                quarter = int(row.start // ZONNEPLAN_QUARTER_SECONDS) * ZONNEPLAN_QUARTER_SECONDS
                if row.end > quarter + ZONNEPLAN_QUARTER_SECONDS:
                    warnings.append("zonneplan_export_requires_quarter_prices")
                    result.append(row)
                    continue
                quote = market.get(quarter)
                if quote is None:
                    warnings.append("zonneplan_market_price_unknown")
                    result.append(row)
                    continue
                base = quote * ZONNEPLAN_VAT_FACTOR
                rebate = ZONNEPLAN_FEE_EX_VAT * ZONNEPLAN_VAT_FACTOR
                if row.start < ZONNEPLAN_FLOOR_END and quote < ZONNEPLAN_MINIMUM_SHARE * (quote + ZONNEPLAN_FEE_EX_VAT):
                    # The quarterly minimum can bind here. Its interaction with
                    # the bonus is not specified in the published examples.
                    warnings.append("zonneplan_quarter_floor_unconfirmed")
            elif not legacy_confirmed or expires < datetime.fromtimestamp(row.end - .001, ZONNEPLAN_ZONE).date():
                if row.end > now:
                    warnings.append("export_contract_tax_expired" if legacy_confirmed else "export_contract_tax_unconfirmed")
                result.append(row)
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
            cuts = sorted({row.start, row.end, *(value for value in (daylight or ()) if row.start < value < row.end)})
            # Worst-case export since the actual counter sample, not planned
            # export: a plan can never spend or reset the real annual allowance.
            sample = counter.last_reported.timestamp() if confirmed_counter else now
            for start, end in zip(cuts, cuts[1:]):
                in_day = bool(daylight and daylight[0] <= start < daylight[1])
                headroom = (day.year == year and allowance is not None and maximum is not None
                            and 0 < maximum <= 100 and allowance >= maximum * max(0, end - sample) / 3600)
                bonus = 0.0
                if entitled and in_day and (rebate or base > 0):
                    if headroom:
                        bonus = rebate + ZONNEPLAN_BONUS * max(0, base + rebate)
                    elif allowance != 0:
                        warnings.append("zonnebonus_counter_unknown_using_base_export" if allowance is None
                                        else "zonnebonus_headroom_unconfirmed_using_base_export")
                result.append(replace(row, start=start, end=end, sell=base + bonus))
    return result, list(dict.fromkeys(warnings))


def export_is_known(warnings: list[str]) -> bool:
    """A conservative, disclosed bonus base still has a valid export value."""
    return UNKNOWN_EXPORT_WARNINGS.isdisjoint(warnings)
