"""One persistent price strategy per charger."""

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import PRICE_STRATEGIES
from .coordinator import PreviewCoordinator
from .entity import PreviewEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """Expose the strategy on the shared charger."""
    async_add_entities([ChargeStrategy(entry.runtime_data)])


class ChargeStrategy(PreviewEntity, SelectEntity):
    """Change selection without reloading or resetting the budget."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(PRICE_STRATEGIES)
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: PreviewCoordinator) -> None:
        super().__init__(coordinator, "price_strategy")

    @property
    def available(self) -> bool:
        return super().available and bool(self.coordinator.rolling_price_hours())

    @property
    def current_option(self) -> str:
        return self.coordinator.price_strategy

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_price_options(strategy=option)
