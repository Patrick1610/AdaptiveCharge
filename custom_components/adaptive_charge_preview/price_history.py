"""Read published import quarters from Home Assistant's optional Recorder."""

from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant

from .core.economics import quarter_imports
from .core.models import Tariff
from .sources import price_publication, published_price_interval


def recorded_import_quarters(
    hass: HomeAssistant, config: dict[str, Any], timezone: str,
    start: datetime, end: datetime, missing: set[int],
) -> dict[int, float]:
    """Run on Recorder's executor and fill only missing, already elapsed quarters."""
    from homeassistant.components.recorder.history import get_significant_states

    entity_id = config["price_entity"]
    states = get_significant_states(
        hass, start, end, [entity_id], significant_changes_only=False,
        minimal_response=False, no_attributes=False,
    )
    attributes = tuple(key.strip() for key in config.get("price_attribute", "data").split(","))
    recovered: dict[int, float] = {}
    previous = None
    for snapshot in reversed(states.get(entity_id, [])):
        raw = price_publication(snapshot, attributes)
        if not raw or raw == previous:
            continue
        previous = raw
        intervals: dict[tuple[float, float], float] = {}
        for row in raw:
            interval = published_price_interval(row, config, timezone)
            if interval is None:
                break
            a, b, price = interval
            if intervals.setdefault((a, b), price) != price:
                break
        else:
            quotes = quarter_imports([Tariff(a, b, price, 0, 0) for (a, b), price in intervals.items()])
            for quarter in missing.intersection(quotes):
                recovered.setdefault(quarter, quotes[quarter])
            if len(recovered) == len(missing):
                break
    return recovered
