"""A persisted charger master; OFF keeps all ordinary observations read-only."""

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PreviewCoordinator
from .entity import PreviewEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """One master for the shared charger, never one competing master per car."""
    async_add_entities([ControlMaster(entry.runtime_data), AutomaticPrice(entry.runtime_data)])
    for vehicle_id, profile in entry.runtime_data.profiles.items():
        if profile.get("limit_entity", "").startswith("number."):
            async_add_entities([RaiseLimit(entry.runtime_data, vehicle_id)], config_subentry_id=vehicle_id)


class RaiseLimit(PreviewEntity, SwitchEntity):
    """One explicit Start on this attachment. Never restored or inherited."""

    _attr_icon = "mdi:battery-arrow-up"

    def __init__(self, coordinator: PreviewCoordinator, vehicle_id: str) -> None:
        super().__init__(coordinator, "raise_limit", vehicle_id)

    @property
    def is_on(self) -> bool:
        return self.coordinator.limit_armed(self.vehicle_id)

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            self.coordinator.arm_limit(self.vehicle_id)
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.disarm_limit(self.vehicle_id)


class ControlMaster(PreviewEntity, SwitchEntity):
    """Enable authority; actual Start and all safety checks remain separate."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PreviewCoordinator) -> None:
        super().__init__(coordinator, "control_master")

    @property
    def is_on(self) -> bool:
        return self.coordinator.control.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            await self.coordinator.async_set_control_enabled(True)
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_control_enabled(False)


class AutomaticPrice(PreviewEntity, SwitchEntity):
    """Enable cable-only charging independently of the charger master."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:ev-station"

    def __init__(self, coordinator: PreviewCoordinator) -> None:
        super().__init__(coordinator, "automatic_price")

    @property
    def available(self) -> bool:
        return super().available and bool(self.coordinator.rolling_price_hours())

    @property
    def is_on(self) -> bool:
        return self.coordinator.price_enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_price_options(enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_price_options(enabled=False)
