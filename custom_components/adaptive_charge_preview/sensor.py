"""Read-only explanation and plans. Predictions are never physical proof."""

from typing import Any
from homeassistant.components.sensor import SensorEntity, SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.const import UnitOfTime
from .coordinator import PreviewCoordinator
from .entity import PreviewEntity
from .core.models import timestamp
from .core.schedule import planning_attributes


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    async_add_entities([PreviewSensor(coordinator), PricePlanSensor(coordinator)])
    for vehicle_id in coordinator.profiles:
        async_add_entities([PreviewSensor(coordinator, vehicle_id), PlanningSensor(coordinator, vehicle_id)], config_subentry_id=vehicle_id)


class PreviewSensor(PreviewEntity, SensorEntity):
    """Expose the complete current calculation as attributes."""

    _attr_icon = "mdi:calendar-search"
    _unrecorded_attributes = frozenset({"observations", "plan", "session", "demand", "comparison", "rolling_price_policy"})

    def __init__(self, coordinator: PreviewCoordinator, vehicle_id: str | None = None) -> None:
        super().__init__(coordinator, "preview", vehicle_id)
        self._attr_device_class = SensorDeviceClass.ENUM
        self._attr_options = ["idle", "waiting_data", "watching", "charging", "paused", "scheduled", "would_boost", "verifying", "within_tolerance", "blocked", "fault", "cancelled", "disconnected"] if vehicle_id else ["read_only", "control_enabled", "stopping"]

    @property
    def native_value(self) -> str | None:
        if not self.vehicle_id:
            return "control_enabled" if self.row.get("control_enabled") else "read_only" if self.row.get("read_only", True) else "stopping"
        return self.row.get("phase", "waiting_data")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.vehicle_id:
            return self.row
        return {key: self.row.get(key) for key in ("control_enabled", "read_only", "control_status", "control_fault", "price_control_fault", "control_pending", "active_vehicle", "physical", "meter_kwh", "native_token", "limit_audit", "economic_policy", "economic_pause", "economic_pause_audit", "idle_green_blocked", "command_generation", "integration_version", "unmetered_exposure_upper_kwh", "owned_manual", "limit_cleanup_pending", "enphase_profile", "observed_enphase_profile", "ai_stop_latched", "rolling_price_policy", "rolling_price_charge_phase", "rolling_price_charge_audit", "rolling_price_amps_audit")}


PRICE_STATES = ("disabled", "request", "stopped", "master_off", "waiting_data",
                "disconnected", "no_slots", "scheduled", "selected", "charging", "check_charger")


def price_plan_state(row: dict[str, Any]) -> str:
    """Separate an indicative price list from authority and physical charging."""
    policy = row.get("rolling_price_policy", {})
    if row.get("active_vehicle"):
        return "request"
    if not policy.get("enabled"):
        return "disabled"
    if not row.get("control_enabled"):
        return "master_off"
    if row.get("idle_green_blocked") or row.get("ai_stop_latched"):
        return "stopped"
    if (row.get("price_control_fault", row.get("control_fault"))
            or row.get("control_status") == "control_bindings_incomplete"):
        return "check_charger"
    if (policy.get("current_eur_kwh") is None or row.get("charger_connected") is None
            or policy.get("mean_eur_kwh") is None and not policy.get("negative_quarters")):
        return "waiting_data"
    if not row["charger_connected"]:
        return "disconnected"
    if not policy["eligible"]:
        return "scheduled" if policy["quarters"] else "no_slots"
    if (row.get("rolling_price_charge_phase") in ("manual", "charging")
            and row["physical"]["fresh"] and row["physical"]["positive"]):
        return "charging"
    return "selected"


class PricePlanSensor(PreviewEntity, SensorEntity):
    """Price opportunities are advisory and never create vehicle commands."""

    _attr_icon = "mdi:calendar-clock"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(PRICE_STATES)
    _unrecorded_attributes = frozenset({"quarters"})

    def __init__(self, coordinator: PreviewCoordinator) -> None:
        super().__init__(coordinator, "price_plan")

    @property
    def native_value(self) -> str:
        return price_plan_state(self.row)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        policy = self.row.get("rolling_price_policy", {})
        slots = policy.get("quarters", [])
        return {**policy, "quarter_count": len(slots),
                "next_start": slots[0]["start"] if slots else None,
                "charger_connected": self.row.get("charger_connected"),
                "request_has_priority": True,
                "resume_available": self.row.get("price_resume_available", False),
                "resume_blocker": self.row.get("price_resume_blocker"),
                "control_status": self.row.get("control_status")}


class PlanningSensor(PreviewEntity, SensorEntity):
    """One duration sensor per vehicle, with the full future quarter schedule."""

    _attr_icon = "mdi:calendar-clock"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_suggested_display_precision = 1
    _unrecorded_attributes = frozenset({"quarters", "windows"})

    def __init__(self, coordinator: PreviewCoordinator, vehicle_id: str) -> None:
        super().__init__(coordinator, "planning", vehicle_id)
        self._planning_input = None
        self._planning_data: dict[str, Any] = {}

    @property
    def planning_data(self) -> dict[str, Any]:
        if self._planning_input is not self.coordinator.data:
            self._planning_input = self.coordinator.data
            now = timestamp((self.coordinator.data or {}).get("updated_at"))
            self._planning_data = planning_attributes(self.row, now)
        return self._planning_data

    @property
    def native_value(self) -> float | None:
        return self.planning_data.get("remaining_minutes")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {**{key:value for key,value in self.planning_data.items() if key != "remaining_minutes"},
                "updated_at": (self.coordinator.data or {}).get("updated_at")}
