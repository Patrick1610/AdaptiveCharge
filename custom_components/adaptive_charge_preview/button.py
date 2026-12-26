"""Vehicle commands and charger-wide automatic price control."""

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PreviewCoordinator
from .entity import PreviewEntity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """Use real entities so dashboard actions need no templated vehicle IDs."""
    async_add_entities([ResumePriceButton(entry.runtime_data)])
    for vehicle_id in entry.runtime_data.profiles:
        async_add_entities([CommandButton(entry.runtime_data, vehicle_id, action) for action in ("start", "stop")], config_subentry_id=vehicle_id)


class ResumePriceButton(PreviewEntity, ButtonEntity):
    """Release a manual pause without creating a vehicle request."""

    _attr_icon = "mdi:calendar-play"

    def __init__(self, coordinator: PreviewCoordinator) -> None:
        super().__init__(coordinator, "resume_price")

    @property
    def available(self) -> bool:
        """Only offer the action for a paused price controller."""
        return super().available and self.row.get("price_resume_available") is True

    async def async_press(self) -> None:
        """Let the normal price controller decide whether and when to charge."""
        try:
            await self.coordinator.async_resume_price()
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc


class CommandButton(PreviewEntity, ButtonEntity):
    """Start/Stop address the selected stable subentry only."""

    def __init__(self, coordinator: PreviewCoordinator, vehicle_id: str, action: str) -> None:
        super().__init__(coordinator, action, vehicle_id)
        self.action = action
        self._attr_icon = {"start": "mdi:play-circle", "stop": "mdi:stop-circle"}[action]

    async def async_press(self) -> None:
        """Persist the command before any positive or negative hardware effect."""
        try:
            await self.coordinator.async_preview_action(self.action, self.vehicle_id, {})
        except ValueError as exc:
            raise ServiceValidationError(str(exc)) from exc
