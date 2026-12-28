"""Single charger executor; disabled means no new hardware authority.

Only this module calls actuator services. A preview mirror never grants control.
Physical zero power and anonymous OFF are deliberately not cancellation inputs.
"""

from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from math import floor
from typing import TYPE_CHECKING, Any

from voluptuous import Invalid

from homeassistant.core import Context, Event, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_point_in_utc_time, async_track_time_interval
from homeassistant.helpers import entity_registry as er, device_registry as dr, area_registry as ar
from homeassistant.util import dt as dt_util

from .const import MAX_ROLLING_CHARGE_AMPS, PRICE_QUARTER_SECONDS, MAX_COHERENCE_SPREAD, SURGE_START_SECONDS, SURGE_PERSISTENCE_SECONDS, SURGE_COOLDOWN_SECONDS
from .core.models import demand, finite, timestamp
from .core.planner import deadline_fallback
from .const import AI_OPTIMISATION, DOMAIN, MAX_CHARGER_POWER_KW, MAX_CLOCK_SKEW, MAX_EVSE_AGE, SELF_CONSUMPTION
from .sources import charger_settings, connection_identity, meter_kwh, physical_power, price_feed_live, state, uses_plug_identity, vehicle_snapshot

if TYPE_CHECKING:
    from .coordinator import PreviewCoordinator

FEEDBACK_TIMEOUT = 120
SERVICE_TIMEOUT = 20
CONTROL_INTERVAL = 10
DEFAULT_COMMAND_KWH = 30.0
MAX_MANUAL_SECONDS = 8 * 3600
START_SETTLE_SECONDS = 120
URGENT_START_SETTLE_SECONDS = 30
VEHICLE_START_SETTLE_SECONDS = 20
BINDING_KEYS = ("control_mode_entity", "charger_switch_entity", "control_feedback_entity", "control_report_entity", "meter_entity", "power_entity", "fallback_power_entity", "plug_entity", "connection_entity", "connection_attribute", "legacy_master_entity", "session_entity", "active_entity", "pending_entity", "generation_entity")
VEHICLE_BINDING_KEYS = ("kind", "cable_entity", "vehicle_charge_switch_entity", "limit_writer_entity")
PRICE_CHARGE_BINDING_KEYS = (*BINDING_KEYS, "charger_connectivity_entity", "enphase_profile")
TRANSIENT_INTERLOCKS = {"waiting_legacy_request_state", "waiting_legacy_controller_state", "control_bindings_incomplete", "waiting_actuator_source"}
OWNERSHIP_LOST = {"external_mode_command_requires_new_start", "foreign_controller_requires_new_start"}
UNSOLICITED_RESTART = "price_charge_restarted_after_confirmed_stop"
RELEASED_RESTART = "price_charge_external_session_released"
_LOGGER = logging.getLogger(__name__)


class DispatchRefused(ValueError):
    """A validation refusal before any hardware service was dispatched."""


class ChargerControl:
    """Serialize service intent/readback under the coordinator's existing lock."""

    def __init__(self, coordinator: PreviewCoordinator) -> None:
        self.coordinator = coordinator
        self.hass = coordinator.hass
        self.enabled = False
        self.grant: dict[str, Any] | None = None
        self.owned_manual = False
        self.pending: dict[str, Any] | None = None
        self.limit: dict[str, Any] | None = None
        self.dormant_limits: list[dict[str, Any]] = []
        self.fault: str | None = None
        self.status = "disabled"
        self._timer = None
        self._interval = None
        self._bus = None
        self._contexts: set[str] = set()
        self._closed = False
        self._restored = False
        self._start_restored_at = 0.0
        self._stop_requested = False
        self._cleanup_connection: str | None = None
        self._notified_fault: str | None = None
        self._notified_status: str | None = None
        self._events: list[dict[str, Any]] = []
        self._external_mode = False
        self._cleanup_required = False
        self._interlock_fault: str | None = None
        self.limit_audit: dict[str, Any] | None = None
        self._interlock_since: float | None = None
        self._connection_unknown_since: float | None = None
        self.green_hold: dict[str, Any] | None = None
        self.idle_blocked = False
        self._price_pause_origin: str | None = None
        self._restart_observed_at = 0.0
        self._charger_outage = False
        self.pause_audit: dict[str,Any] | None = None
        self._green_interrupt = False
        self.price_charge: dict[str, Any] | None = None
        self.price_charge_audit: str | None = None
        self.price_amps_audit: dict[str, Any] | None = None
        self._price_stop_requested = False
        self._price_start_retry_at = 0.0

    @property
    def config(self) -> dict[str, Any]:
        """Read configured entities only; no guessed hardware targets."""
        return dict(self.coordinator.entry.data)

    @property
    def _ai_grant(self) -> bool:
        return bool(self.grant and self.grant.get("enphase_profile") == AI_OPTIMISATION)

    @property
    def ai_stop_latched(self) -> bool:
        """Whether a deliberate stop still limits Smart for its attachment."""
        return bool(self._ai_grant and self.grant.get("ai_stop_latched") and self.fault not in OWNERSHIP_LOST)

    def observed_enphase_profile(self) -> str | None:
        """Read a configured site-profile sensor, independent of charger mode."""
        profile = state(self.hass, self.config.get("system_profile_entity"))
        if profile is None:
            return None
        name = profile.state.strip().lower().replace("-", " ").replace("_", " ")
        return {"self consumption": SELF_CONSUMPTION, "eigen verbruik": SELF_CONSUMPTION,
                "ai optimisation": AI_OPTIMISATION, "ai optimization": AI_OPTIMISATION,
                "ai optimalisatie": AI_OPTIMISATION}.get(name)

    def _charger_mode_input(self, selected: Any) -> bool:
        if selected and selected.state not in {"unknown", "unavailable"}:
            return True
        if not selected or selected.state != "unknown" or self.config.get("enphase_profile") != AI_OPTIMISATION:
            return False
        feedback = state(self.hass, self.config.get("control_feedback_entity"))
        return bool("Manual" in (selected.attributes.get("options") or ())
                    and feedback and feedback.state not in {"unknown", "unavailable"}
                    and feedback.attributes.get("preferred_mode") == "SMART_CHARGING"
                    and feedback.attributes.get("requested_mode") is None)

    def restore(self, data: Any) -> None:
        """Restore explicit authority, never infer it from an old preview."""
        if not isinstance(data, dict) or data.get("version") != 1:
            return
        grant = data.get("grant")
        number = lambda value: type(value) in (int, float) and finite(value) is not None
        if grant is not None and (not isinstance(grant, dict) or not isinstance(grant.get("vehicle_id"), str) or type(grant.get("generation")) is not int or grant["generation"] < 1 or not isinstance(grant.get("connection_id"), str) or not grant["connection_id"] or not number(grant.get("manual_seconds")) or grant["manual_seconds"] < 0 or not number(grant.get("max_kwh")) or not 0.1 <= grant["max_kwh"] <= 100 or not isinstance(grant.get("binding"), dict) or grant.get("manual_since") is not None and not number(grant["manual_since"])):
            self.fault = "invalid_stored_control_authority"
            return
        if grant is not None and (grant.get("legacy_generation") is not None and not isinstance(grant["legacy_generation"], str) or type(grant.get("limit_overridden", False)) is not bool):
            self.fault = "invalid_stored_control_authority"
            return
        if grant is not None and (grant.get("enphase_profile", SELF_CONSUMPTION) not in (SELF_CONSUMPTION, AI_OPTIMISATION)
                                  or any(type(grant.get(k, False)) is not bool for k in ("ai_stop_latched", "ai_stop_confirmed", "ai_detached", "manual_mode_owned"))):
            self.fault = "invalid_stored_control_authority"
            return
        if grant is not None and "unplug_restore" in grant:
            cleanup = grant["unplug_restore"]
            latest = dt_util.utcnow().timestamp() + MAX_CLOCK_SKEW
            if (grant.get("enphase_profile") != AI_OPTIMISATION or not grant.get("ai_detached")
                    or not grant.get("manual_mode_owned") or not isinstance(cleanup, dict)
                    or "sent" not in cleanup or not number(cleanup.get("edge")) or not 0 < cleanup["edge"] <= latest
                    or cleanup.get("sent") is not None and (
                        not number(cleanup["sent"]) or not cleanup["edge"] <= cleanup["sent"] <= latest)):
                self.fault = "invalid_stored_unplug_restore"
                return
        if grant is not None and grant.get("start_watch_since") is not None and not number(grant["start_watch_since"]):
            self.fault = "invalid_stored_control_authority"
            return
        invalid_exposure = bool(grant is not None and any(k in grant and (not number(grant[k]) or grant[k] < 0) for k in ("unmetered_exposure_kwh", "cap_checked_at", "last_known_used_kwh", "exposure_fault_report_at")))
        pending, limit = data.get("pending"), data.get("limit")
        if isinstance(pending, dict) and pending.get("kind") == "smart" and (
            grant is None or grant.get("enphase_profile") != AI_OPTIMISATION
        ):
            self.fault = "invalid_stored_control_operation"
            return
        if pending is not None and (not isinstance(pending, dict) or pending.get("kind") not in {"manual", "stop", "green", "smart"} or not number(pending.get("sent")) or pending["sent"] <= 0 or "mode_ack_at" in pending and not number(pending["mode_ack_at"]) or type(pending.get("attempts", 1)) is not int or not 1 <= pending.get("attempts", 1) <= 3 or not number(pending.get("last_attempt", pending["sent"])) or type(pending.get("recovery", False)) is not bool or pending.get("recovery") and pending["kind"] != "manual"):
            self.fault = "invalid_stored_control_operation"
            return
        if pending and any(key in pending and (
                pending["kind"] != "stop" or not grant or type(pending[key]) is not int or pending[key] < 1)
                for key in ("late_stop_generation", "stop_generation")):
            self.fault = "invalid_stored_control_operation"
            return
        if pending and pending["kind"] == "manual":
            baseline = pending.get("start_meter_kwh")
            invalid_start = any(
                key in pending and (not number(pending[key]) or not 0 < pending.get("mode_ack_at", 0) <= pending[key])
                for key in ("charger_start_at", "vehicle_start_at")
            )
            invalid_flags = any(type(pending.get(key, False)) is not bool for key in ("start_retried", "charger_call_completed"))
            if invalid_start or invalid_flags or baseline is not None and (not number(baseline) or baseline < 0):
                self.fault = "invalid_stored_control_operation"
                return
        dormant = data.get("dormant_limits", [])
        def valid_limit(item: Any) -> bool:
            return isinstance(item, dict) and isinstance(item.get("vehicle_id"), str) and isinstance(item.get("entity_id"), str) and item["entity_id"].startswith("number.") and item.get("vehicle_binding") == {"kind": "tesla", "limit_writer_entity": item["entity_id"]} and isinstance(item.get("writer_identity"), list) and all(number(item.get(k)) and 1 <= item[k] <= 100 for k in ("original", "written")) and item["original"] <= item["written"] and number(item.get("sent")) and type(item.get("pending")) is bool and type(item.get("restore_pending", False)) is bool and (not item.get("restore_pending") or number(item.get("restore_sent")))
        if not isinstance(dormant, list) or len(dormant) > 32 or any(not valid_limit(item) for item in dormant) or limit is not None and (not valid_limit(limit) or grant is None or limit["vehicle_id"] != grant["vehicle_id"]):
            self.fault = "invalid_stored_limit_ownership"
            return
        all_limits = [*dormant, *([limit] if limit else [])]
        if len({item["vehicle_id"] for item in all_limits}) != len(all_limits):
            self.fault = "conflicting_stored_limit_ownership"
            return
        hold = data.get("green_hold")
        invalid_hold = False
        if hold is not None:
            if not isinstance(hold,dict) or not isinstance(hold.get("connection_id"),str) or not hold["connection_id"] or not isinstance(hold.get("binding"),dict) or set(hold["binding"]) != set(BINDING_KEYS) or hold.get("stage") not in {"pausing","paused","resume_mode","resume_switch"} or not number(hold.get("sent")) or type(hold.get("attempts",1)) is not int or not 1 <= hold.get("attempts",1) <= 3 or not number(hold.get("last_attempt",hold["sent"])) or pending is not None or data.get("owned_manual") is True or hold.get("pre_pause_on") is not True or type(hold.get("off_confirmed")) is not bool:
                invalid_hold = True
            elif type(hold.get("off_dispatched")) is not bool or hold.get("off_confirmed") and not hold.get("off_dispatched"):
                invalid_hold = True
            else:
                self.green_hold = deepcopy(hold)
        self.enabled = data.get("enabled") is True and not invalid_hold and not invalid_exposure
        self.idle_blocked = data.get("idle_blocked") is True
        self._charger_outage = data.get("charger_outage") is True
        self.grant = deepcopy(grant)
        if self.grant:
            self.grant["binding"].setdefault("fallback_power_entity",None)
            if "cap_checked_at" in self.grant and not self._ai_grant:
                self.grant["cap_checked_at"] = dt_util.utcnow().timestamp()
        for saved in (self.grant, self.green_hold):
            if saved and uses_plug_identity(self.config) and uses_plug_identity(charger_settings(self.hass, saved["binding"])):
                saved["binding"].update(connection_entity=None, connection_attribute=None)
        if self.grant and self.grant.get("unpriced_departure") is not None:
            hint = timestamp(self.grant["unpriced_departure"])
            if hint is None:
                self.grant.pop("unpriced_departure", None)  # Discard the hint, not the valid request.
            else:
                self.grant["unpriced_departure"] = hint
        self.owned_manual = data.get("owned_manual") is True and grant is not None
        self.pending = deepcopy(pending)
        if self.pending and self.pending["kind"] == "manual":
            self._start_restored_at = dt_util.utcnow().timestamp()
            if self.pending.pop("vehicle_start_sent", False):
                # The older sequence could request the car before the outlet.
                self.pending.setdefault("mode_ack_at", self.pending["sent"])
                self.pending.setdefault("vehicle_start_at", self.pending["mode_ack_at"])
        self.limit = deepcopy(limit)
        self.dormant_limits = deepcopy(dormant)
        self._cleanup_connection = data.get("cleanup_connection") if isinstance(data.get("cleanup_connection"), str) else None
        self.fault = data.get("fault") if isinstance(data.get("fault"), str) else None
        if invalid_hold:
            self.fault = "invalid_stored_green_pause"
        elif invalid_exposure:
            self.fault = "invalid_stored_exposure_bound"
        self.pause_audit = deepcopy(data.get("pause_audit")) if isinstance(data.get("pause_audit"),dict) else None
        if invalid_hold:
            self.pause_audit = {"retired_reason":"invalid_stored_green_pause", "rejected_hold":deepcopy(hold),
                                "charger_may_be_off":True,"retired_at":dt_util.utcnow().timestamp()}
        self._green_interrupt = self.idle_blocked or data.get("green_interrupt") is True
        self._restored = grant is not None
        self._cleanup_required = data.get("cleanup_required") is True
        self._interlock_fault = data.get("interlock_fault") if isinstance(data.get("interlock_fault"), str) else None
        self.limit_audit = deepcopy(data["limit_audit"]) if valid_limit(data.get("limit_audit")) else None
        self._interlock_since = finite(data.get("interlock_since"))
        self._connection_unknown_since = finite(data.get("connection_unknown_since"))
        audit = data.get("price_charge_audit")
        self.price_charge_audit = audit if isinstance(audit, str) else None
        amps_audit = data.get("price_amps_audit")
        self.price_amps_audit = deepcopy(amps_audit) if isinstance(amps_audit, dict) else None
        price_charge = data.get("price_charge")
        if (isinstance(price_charge, dict)
                and price_charge.get("phase") in ("setting_amps", "manual", "charging", "stopping", "handoff", "parked")
                and price_charge.get("baseline") in ("Manual", "Smart", "Green")
                and isinstance(price_charge.get("attachment"), str) and price_charge["attachment"]
                and isinstance(price_charge.get("binding"), dict)
                and price_charge["binding"] == self._price_charge_binding(self.config)
                and not (self.pending or self.owned_manual or self.green_hold)
                and type(price_charge.get("keep_stopped", False)) is bool
                and type(price_charge.get("price_pause_seen", False)) is bool
                and type(price_charge.get("yield_amps_override", False)) is bool
                and type(price_charge.get("return_only", False)) is bool
                and type(price_charge.get("retry_used", False)) is bool
                and number(price_charge.get("sent"))
                and all(number(price_charge[key]) for key in ("manual_sent", "started", "cleanup_since", "restore_since", "restore_sent", "retry_after", "surge_at")
                        if key in price_charge)):
            self.price_charge = deepcopy(price_charge)
            self.price_charge.setdefault("started", self.price_charge["sent"])
            amps, original = price_charge.get("amps"), price_charge.get("original_amps")
            if not (type(amps) is int and type(original) is int and 6 <= amps <= min(16, original)
                    and original <= 40 and isinstance(price_charge.get("amps_entity"), str)
                    and price_charge.get("restore_amps", original) == original):
                for key in ("amps", "original_amps", "amps_entity", "restore_amps"):
                    self.price_charge.pop(key, None)  # Legacy authority may stop, but cannot start at an unproven rate.
        elif price_charge is not None:
            self.price_charge_audit = "price_charge_invalid_stored_authority"
            self.block_idle_for_connection()

        self._price_pause_origin = self._restored_pause_origin(data)
        if self._price_pause_origin == "restart":
            # A reload cannot attest to the last power sample before shutdown.
            self._restart_observed_at = dt_util.utcnow().timestamp()

    def _restored_pause_origin(self, data: dict[str, Any]) -> str | None:
        """Recover a pause reason, never permission to start without a button press."""
        # Consume this b2-only marker even when it is rejected. No b3 writer
        # produces it. It can go once upgrades from b2 are no longer supported.
        legacy_release = self.price_charge_audit == "price_charge_mode_cleanup_relinquished"
        if legacy_release:
            self.price_charge_audit = "price_charge_unplug_cleanup_relinquished"
        if not self.idle_blocked or data.get("price_charge") is not None and not self.price_charge:
            return None
        if "price_pause_origin" in data:
            origin = data["price_pause_origin"]
            # b2 discarded the pause reason when Smart returned after an
            # unsolicited restart. Migrate once, never auto-start on restore.
            if (legacy_release and origin is None and data.get("green_interrupt") is True
                    and self.price_charge is None and self._legacy_release_after_vehicle()):
                self.price_charge_audit = RELEASED_RESTART
                return "restart"
            if origin == "restart" and self.price_charge_audit in (UNSOLICITED_RESTART, RELEASED_RESTART):
                return origin
            return origin if origin in ("user", "legacy_handoff") else None
        # b2 recorded explicit Stop even before the first selected quarter.
        if data.get("price_user_stop") is True:
            return "user"
        if "price_user_stop" not in data:
            # b1 only recorded the stop on a held, parked outlet.
            if (self.price_charge and self.price_charge.get("keep_stopped")
                    and self.price_charge["phase"] == "parked"
                    and self.price_charge_audit == "price_charge_off_baseline_deferred"):
                return "user"
        elif (data["price_user_stop"] is False and self.price_charge is None
              and self.price_charge_audit == "price_charge_baseline_restored"
              and (self.price_amps_audit or {}).get("reason") == "price_charge_amps_restore_timeout"):
            # b2 completed the return to Smart after retiring the old current write.
            # A late readback must still be verified when the button is pressed.
            return "legacy_handoff"
        return None

    def _legacy_release_after_vehicle(self) -> bool:
        """A b2 audit can outlive a new vehicle Start and a cable safety pause."""
        now = dt_util.utcnow().timestamp()
        latest = max(self.coordinator._price_grants, default=0)
        if not now - 86400 <= latest <= now or self.fault != "external_mode_command_requires_new_start":
            return False
        if self.grant and not self.owns(self.grant["vehicle_id"], terminal=True):
            return False
        return all(s.terminal and s.started_at < latest and s.reason not in (
            "vehicle_disconnected", "vehicle_departed", "conflicting_stored_requests"
        ) for s in self.coordinator.sessions.values())

    def as_dict(self) -> dict[str, Any]:
        """Return the persisted authority and bounded asynchronous operation."""
        return {"version": 1, "enabled": self.enabled, "grant": deepcopy(self.grant), "owned_manual": self.owned_manual, "pending": deepcopy(self.pending), "limit": deepcopy(self.limit), "dormant_limits": deepcopy(self.dormant_limits), "fault": self.fault, "cleanup_connection": self._cleanup_connection, "cleanup_required": self._cleanup_required, "interlock_fault": self._interlock_fault, "limit_audit": deepcopy(self.limit_audit), "interlock_since": self._interlock_since, "connection_unknown_since": self._connection_unknown_since, "green_hold":deepcopy(self.green_hold), "idle_blocked":self.idle_blocked, "price_pause_origin": self._price_pause_origin, "charger_outage":self._charger_outage,"pause_audit":deepcopy(self.pause_audit),"green_interrupt":self._green_interrupt, "price_charge": deepcopy(self.price_charge), "price_charge_audit": self.price_charge_audit, "price_amps_audit": deepcopy(self.price_amps_audit)}

    def interrupt_idle_start(self, *, stop: bool = False) -> None:
        """Immediately interlock pending automatic positive writes until Stop is saved."""
        self._green_interrupt = True
        if stop:
            self._price_stop_requested = True

    def block_idle_for_connection(self, *, price_stop: bool = False, user_stop: bool = False) -> None:
        """Never convert an existing protection or takeover into a resumable Stop."""
        if not user_stop:
            self._price_pause_origin = None
        elif not self.idle_blocked:
            self._price_pause_origin = "user"
        self.idle_blocked = True
        self._green_interrupt = True
        if self.green_hold:
            self.green_hold["retire_reason"] = "explicit_stop_preserved"
        if (price_stop or user_stop) and self.price_charge:
            self.price_charge["keep_stopped"] = True

    def _clear_idle_pause(self) -> None:
        self.idle_blocked = False
        self._price_pause_origin = None
        self._green_interrupt = False

    def latch_ai_stop(self) -> None:
        """Revoke the Slim handoff for the current command and attachment."""
        if self._ai_grant and not self.grant.get("ai_detached"):
            self.grant["ai_stop_latched"] = True

    def attachment_ended(self, edge: float, *, charger_unplugged: bool) -> None:
        """Retire the request's authority and remember an owned Manual mode."""
        if charger_unplugged or not self._ai_grant:
            if self.green_hold:
                self.green_hold.update(release_required=True,release_reason="physical_unplug")
            self._clear_idle_pause()
            self._price_stop_requested = False
        request = self.coordinator.sessions.get(self.grant["vehicle_id"]) if self._ai_grant else None
        if request and edge >= request.started_at and self.owns(request.vehicle_id, terminal=True):
            if self.owned_manual:
                self.grant["manual_mode_owned"] = True  # Also recognizes ownership saved by older releases.
            if charger_unplugged and self.grant.get("manual_mode_owned"):
                self.grant.setdefault("unplug_restore", {"edge": edge, "sent": None})
            if not charger_unplugged:
                # The shared cable still has to report a physical unplug before
                # idle automation can acquire a different attachment.
                self.block_idle_for_connection()
                self.price_charge_audit = "price_charge_attachment_protection"
            # The cable stop ended authority. Never carry a pending Smart or
            # Manual transition onto a later vehicle, even after a reload.
            if self.grant["manual_since"] is not None:
                self.grant["manual_seconds"] += max(0, dt_util.utcnow().timestamp() - self.grant["manual_since"])
                self.grant["manual_since"] = None
            self.owned_manual, self.pending = False, None
            self.grant["ai_detached"] = True
            self.grant.pop("ai_stop_latched", None)
            self.grant.pop("ai_stop_confirmed", None)

    async def _retire_green_pause(self, reason: str, *, notify: bool = False) -> None:
        if self.green_hold:
            self.pause_audit = {**deepcopy(self.green_hold),"retired_reason":reason,"retired_at":dt_util.utcnow().timestamp()}
            self.green_hold = None
            self.status = reason
            await self.coordinator._save(immediate=True)
            if notify:
                await self._notify_fault(reason)

    def refresh_attachment_token(self, token: str) -> None:
        """The coordinator corroborated continuity; retain generation and budget."""
        if self.grant:
            self.grant["connection_id"] = token
        if self.green_hold:
            self.green_hold["connection_id"] = token

    @property
    def has_limits(self) -> bool:
        return bool(self.limit or self.dormant_limits)

    def start_listeners(self) -> None:
        """Track explicit user commands without mistaking charger telemetry for Stop."""
        self._bus = self.hass.bus.async_listen("call_service", self._service_seen)
        self._interval = async_track_time_interval(self.hass, self._wake, timedelta(seconds=CONTROL_INTERVAL))

    @callback
    def _wake(self, _now: datetime) -> None:
        if not self._closed and (self.enabled or self.owned_manual or self.pending or self.green_hold or self.price_charge
                                 or self._ai_grant and (self.grant.get("ai_stop_latched") or self.grant.get("unplug_restore"))):
            self.hass.async_create_task(self.coordinator.async_request_refresh())

    def _targets(self, service_data: dict[str, Any], entity_id: str | None) -> bool:
        """Resolve configured actuators only, including HA area/device targets."""
        if not entity_id:
            return False
        def values(key: str) -> list[str]:
            value = service_data.get(key)
            return [value] if isinstance(value, str) else value or []

        if entity_id in values("entity_id") or "all" in values("entity_id"):
            return True
        registry = self.hass.data.get(er.DATA_REGISTRY)
        item = registry.async_get(entity_id) if registry and hasattr(registry, "entities") else None
        if item is None:
            return False
        if item.device_id in values("device_id"):
            return True
        devices = self.hass.data.get(dr.DATA_REGISTRY)
        device = devices.async_get(item.device_id) if devices and item.device_id else None
        area_id = item.area_id or (device.area_id if device else None)
        areas = self.hass.data.get(ar.DATA_REGISTRY)
        area = areas.async_get_area(area_id) if areas and area_id else None
        labels = item.labels | (device.labels if device else set()) | (area.labels if area else set())
        return area_id in values("area_id") or bool(labels.intersection(values("label_id")))

    @callback
    def _service_seen(self, event: Event) -> None:
        if event.context.id in self._contexts:
            return
        data = event.data
        service_data = data.get("service_data") or {}
        charger_target = self._targets(service_data,self.config.get("charger_switch_entity"))
        mode_target = self._targets(service_data,self.config.get("control_mode_entity"))
        action = data.get("domain"), data.get("service")
        amps_target = (self.price_charge and action == ("number", "set_value")
                       and self._targets(service_data, self.price_charge.get("amps_entity")))
        price_override = (self.price_charge or self.config.get("rolling_price_hours") and event.context.user_id) and (
            amps_target or mode_target and action == ("select", "select_option")
            or charger_target and action in {
                ("switch", "turn_on"), ("switch", "turn_off"), ("switch", "toggle"),
                ("enphase_ev", "start_charging"), ("enphase_ev", "stop_charging"),
            }
        )
        explicit_stop = False
        if price_override:
            self.coordinator.disarm_limit()
            switch = state(self.hass, self.config.get("charger_switch_entity"))
            stopping = action in {("switch", "turn_off"), ("enphase_ev", "stop_charging")} or (
                action == ("switch", "toggle") and switch and switch.state == "on"
            )
            explicit_stop = bool(stopping and event.context.user_id)
            # A deliberate operator command is stronger evidence than passive cloud feedback.
            user_smart = (mode_target and action == ("select", "select_option")
                          and service_data.get("option") == "Smart" and not self._price_stop_requested)
            takeover = bool(event.context.user_id and not (stopping or amps_target) and self.price_charge
                            and (self.price_charge["phase"] == "parked" or self.price_charge.get("keep_stopped")
                                 or self.price_charge["phase"] == "charging" and user_smart))
            self.interrupt_idle_start(stop=explicit_stop)
            self._events.append({"kind": "price_override", "stop": explicit_stop, "takeover": takeover,
                                 "amps_override": bool(amps_target)})
            self.hass.async_create_task(self._apply_service_events())
        idle_override = self.config.get("economic_enabled") and ((data.get("domain") == "switch" and charger_target and event.context.user_id) or (data.get("domain") == "select" and data.get("service") == "select_option" and mode_target))
        if idle_override and (self.green_hold or not self.grant):
            self._green_interrupt = True  # Interrupt only; mutate authority under the lock.
            self._events.append({"kind": "idle_override", "stop": explicit_stop})
            self.hass.async_create_task(self._apply_service_events())
        affected = [item["entity_id"] for item in [*self.dormant_limits, *([self.limit] if self.limit else [])] if data.get("domain") == "number" and self._targets(service_data, item["entity_id"])]
        if affected:
            self._events.append({"kind": "limit", "entities": affected})
            self.hass.async_create_task(self._apply_service_events())
            return
        if not self.grant:
            return
        binding = self.grant["binding"]
        switches = (binding.get("charger_switch_entity"), binding.get("vehicle", {}).get("vehicle_charge_switch_entity"))
        off = data.get("domain") == "switch" and (data.get("service") == "turn_off" or data.get("service") == "toggle" and any(self._targets(service_data, e) and state(self.hass, e) and state(self.hass, e).state == "on" for e in switches))
        off |= self._ai_grant and (data.get("domain"), data.get("service")) == ("enphase_ev", "stop_charging")
        kind = None
        if off and any(self._targets(service_data, e) for e in switches) and event.context.user_id:
            self.coordinator.disarm_limit()
            self._stop_requested = True  # Immediate interrupt before any await.
            kind = "stop"
        elif (self._ai_grant and charger_target and event.context.user_id
              and (data.get("domain"), data.get("service")) in {
                  ("enphase_ev", "start_charging"), ("switch", "turn_on"), ("switch", "toggle"),
              }):
            self._external_mode = True
            kind = "mode"
        elif data.get("domain") == "select" and data.get("service") == "select_option" and self._targets(service_data, binding.get("control_mode_entity")):
            self._external_mode = True
            kind = "mode"
        if kind:
            self._events.append({"kind": kind, "vehicle_id": self.grant["vehicle_id"], "generation": self.grant["generation"]})
            self.hass.async_create_task(self._apply_service_events())

    async def _apply_service_events(self) -> None:
        async with self.coordinator._lock:
            await self.drain_events()
        self._wake(dt_util.utcnow())

    async def drain_events(self) -> None:
        """Run under the coordinator lock; callbacks never mutate authority."""
        while self._events:
            event = self._events.pop(0)
            if event["kind"] == "price_override":
                self.block_idle_for_connection(user_stop=event["stop"])
                if event["amps_override"] and self.price_charge:
                    self.price_charge.pop("restore_amps", None)
                    self.price_charge["yield_amps_override"] = True
                if event["takeover"]:
                    self._price_stop_requested = False
                    await self._retire_price_charge("price_charge_user_took_over")
                else:
                    await self.coordinator._save(immediate=True)
                continue
            if event["kind"] == "idle_override":
                self.block_idle_for_connection(user_stop=event.get("stop", False))
                await self._retire_green_pause("explicit_foreign_green_control_preserved",notify=True)
                await self.coordinator._save(immediate=True)
                continue
            if event["kind"] == "limit":
                for item in [*self.dormant_limits, *([self.limit] if self.limit else [])]:
                    if item["entity_id"] in event["entities"]:
                        if self.grant and self.grant["vehicle_id"] == item["vehicle_id"]:
                            self.grant["limit_overridden"] = True
                        self._retire_limit("external_limit_command", item)
                await self.coordinator._save(immediate=True)
                continue
            if not self.grant or any(self.grant[k] != event[k] for k in ("vehicle_id", "generation")):
                continue
            if event["kind"] == "stop":
                self.latch_ai_stop()
                request = self.coordinator.sessions.get(event["vehicle_id"])
                if request:
                    request.stop("explicit_user_charger_stop")
            elif event["kind"] == "mode":
                self.fault = "external_mode_command_requires_new_start"
                self.owned_manual, self.pending = False, None
                self.grant.pop("manual_mode_owned", None)
                self.grant.pop("unplug_restore", None)
            await self.coordinator._save(immediate=True)

    def _retire_limit(self, reason: str, obligation: dict[str, Any] | None = None) -> None:
        obligation = self.limit if obligation is None else obligation
        if obligation:
            self.limit_audit = {**obligation, "retired_reason": reason}
            self._forget_limit(obligation)

    def _forget_limit(self, obligation: dict[str, Any]) -> None:
        if obligation is self.limit:
            self.limit = None
        else:
            self.dormant_limits = [item for item in self.dormant_limits if item is not obligation]

    def _binding(self, vehicle_id: str) -> dict[str, Any]:
        """Pin writer identities and the measurements that qualify their use."""
        cfg = self.config
        profile = self.coordinator.profiles.get(vehicle_id, {})
        return {**{k: cfg.get(k) for k in BINDING_KEYS}, "vehicle": {k: profile.get(k) for k in VEHICLE_BINDING_KEYS}}

    def binding_change_blocked(self, data: dict[str, Any], vehicle_id: str | None = None) -> bool:
        if self.price_charge and vehicle_id is None and self._price_charge_binding(data) != self.price_charge["binding"]:
            return True
        if vehicle_id is None and (self.owned_manual or self.pending or self.green_hold
                                   or self.grant and self.owns(self.grant["vehicle_id"])
                                   or self._ai_grant and self.grant.get("ai_stop_latched")):
            if any(data.get(key, default) != self.config.get(key, default) for key, default in (
                ("enphase_profile", SELF_CONSUMPTION), ("system_profile_entity", None),
            )):
                return True
        if self.green_hold and vehicle_id is None and any(data.get(k) != self.green_hold["binding"].get(k) for k in BINDING_KEYS):
            return True
        if not self.grant or not (self.owned_manual or self.pending or self.limit or self._ai_grant and self._same_attachment()):
            return False
        old = self.grant["binding"]
        if vehicle_id is not None:
            return vehicle_id == self.grant["vehicle_id"] and any(data.get(k) != old["vehicle"].get(k) for k in VEHICLE_BINDING_KEYS)
        return any(data.get(k) != old.get(k) for k in BINDING_KEYS)

    def foreign_reason(self) -> str | None:
        """Positive foreign ownership outranks all cleanup, even after drift."""
        for cfg in (self.config, self.grant["binding"] if self.grant else {}):
            master = state(self.hass, cfg.get("legacy_master_entity"))
            if master and master.state == "on":
                return "legacy_controller_not_disabled"
            for key, expected in (("active_entity", "off"), ("session_entity", "{}"), ("pending_entity", "{}")):
                source = state(self.hass, cfg.get(key))
                if source and source.state not in {expected, "unknown", "unavailable"}:
                    return "another_controller_request"
        return None

    def interlock(self, *, check_grant: bool = True) -> str | None:
        """A stable disabled legacy Master has no age limit."""
        cfg = self.config
        observed = self.observed_enphase_profile()
        if observed and observed != cfg.get("enphase_profile", SELF_CONSUMPTION):
            return "enphase_system_profile_mismatch"
        if check_grant and self.grant:
            if self.grant.get("enphase_profile", SELF_CONSUMPTION) != cfg.get("enphase_profile", SELF_CONSUMPTION):
                return "control_binding_changed_requires_new_start"
            current, saved = self._binding(self.grant["vehicle_id"]), self.grant.get("binding", {})
            if self.grant["vehicle_id"] not in self.coordinator.profiles:
                current, saved = {k: v for k,v in current.items() if k != "vehicle"}, {k: v for k,v in saved.items() if k != "vehicle"}
            if saved != current:
                return "control_binding_changed_requires_new_start"
        for key, prefix in (("control_mode_entity", "select."), ("charger_switch_entity", "switch."), ("control_feedback_entity", "sensor."), ("control_report_entity", "sensor."), ("legacy_master_entity", "input_boolean.")):
            entity_id = cfg.get(key)
            source = state(self.hass, entity_id)
            readable = self._charger_mode_input(source) if key == "control_mode_entity" else source and source.state not in {"unknown", "unavailable"}
            if not isinstance(entity_id, str) or not entity_id.startswith(prefix) or not readable:
                return "control_bindings_incomplete"
        if state(self.hass, cfg["legacy_master_entity"]).state not in {"off", "on"}:
            return "waiting_legacy_controller_state"
        if state(self.hass, cfg["legacy_master_entity"]).state == "on":
            return "legacy_controller_not_disabled"
        for key, expected in (("active_entity", "off"), ("session_entity", "{}"), ("pending_entity", "{}")):
            source = state(self.hass, cfg.get(key))
            if source is None or source.state in {"unknown", "unavailable"}:
                return "waiting_legacy_request_state"
            if source.state != expected:
                return "another_controller_request"
        return None

    async def set_enabled(self, enabled: bool) -> None:
        """Changing the Master alone never starts a new request."""
        if enabled and (reason := self.interlock(check_grant=self.owned_manual)):
            raise ValueError(reason)
        self.enabled = enabled
        await self.coordinator._save(immediate=True)

    def validate_start(self, vehicle_id: str) -> Any:
        """Validate synchronously before the coordinator mutates a command."""
        if not self.enabled:
            if self.owned_manual or self.pending:
                raise ValueError("finish_previous_owned_manual_first")
            return None
        if reason := self.interlock(check_grant=self.owned_manual):
            raise ValueError(reason)
        unplug_restore = self.grant and self.grant.get("unplug_restore")
        sent = unplug_restore and unplug_restore["sent"]
        if sent and dt_util.utcnow().timestamp() - sent < FEEDBACK_TIMEOUT and not self._mode_confirmed("Smart", sent):
            raise ValueError("finish_previous_cleanup_first")
        snapshot = vehicle_snapshot(self.hass, self.coordinator.profile(vehicle_id), self.config)
        if snapshot.shared_connected is not True or not snapshot.connection_id:
            raise ValueError("selected_vehicle_not_connected")
        changing_vehicle = bool(self.grant and self.grant["vehicle_id"] != vehicle_id)
        cable_handover = changing_vehicle and uses_plug_identity(self.config)
        if cable_handover:
            previous = self.coordinator.sessions.get(self.grant["vehicle_id"])
            detached = self.grant.get("ai_detached") or previous and previous.terminal and previous.reason in {
                "physical_charger_unplug_edge", "vehicle_disconnected",
            }
            if not detached and (self.ai_stop_latched or snapshot.connected is not True
                    or snapshot.home is False or self.coordinator.other_vehicle_connected(vehicle_id)):
                raise ValueError("confirm_vehicle_change_at_charger")
        if uses_plug_identity(self.config) and self.pending and self.grant and (
            changing_vehicle or self.grant["connection_id"] != snapshot.connection_id
        ):
            raise ValueError("finish_previous_cleanup_first")
        if self.config.get("enphase_profile") == AI_OPTIMISATION:
            if (self._ai_grant and not self.grant.get("ai_detached") and self.grant["connection_id"] == snapshot.connection_id
                    and changing_vehicle and not cable_handover):
                raise ValueError("another_request_owns_attachment")
            if self.pending and self.grant and self.grant.get("ai_stop_latched"):
                raise ValueError("finish_previous_cleanup_first")
            if meter_kwh(self.hass, self.config.get("meter_entity"), dt_util.utcnow().timestamp()) is None:
                raise ValueError("energy_meter_invalid")
        if self.owned_manual and changing_vehicle and not (cable_handover and self._same_attachment()
                and self.owns(self.grant["vehicle_id"]) and self._running_manual_readback(dt_util.utcnow().timestamp())):
            raise ValueError("finish_previous_owned_manual_first")
        if self._cleanup_required or any(item.get("vehicle_id") == vehicle_id and item.get("restore_pending") for item in [*self.dormant_limits, *([self.limit] if self.limit else [])]):
            raise ValueError("finish_previous_cleanup_first")
        return snapshot

    def assign_authority(self, vehicle_id: str, snapshot: Any) -> None:
        """Commit the already validated Start without an intervening await."""
        if snapshot is None:
            return
        request = self.coordinator.sessions[vehicle_id]
        previous = self.grant
        continuing_manual = self.owned_manual and previous and previous["vehicle_id"] != vehicle_id
        old = previous if previous and previous["vehicle_id"] == vehicle_id and previous["connection_id"] == snapshot.connection_id else {}
        keeps_manual_mode = self.owned_manual or (
            previous and previous.get("manual_mode_owned") and not self._external_mode
            and self.fault not in OWNERSHIP_LOST and self._mode_confirmed("Manual")
        )
        if self.limit and self.limit["vehicle_id"] != vehicle_id:
            self.dormant_limits.append(self.limit)
            self.limit = None
        returning = next((item for item in self.dormant_limits if item["vehicle_id"] == vehicle_id), None)
        if returning:
            self.dormant_limits.remove(returning)
            self.limit = returning
        self.grant = {"vehicle_id": vehicle_id, "generation": request.generation, "connection_id": snapshot.connection_id, "manual_seconds": old.get("manual_seconds", 0.0), "manual_since": old.get("manual_since"), "max_kwh": float(self.config.get("maximum_command_kwh", DEFAULT_COMMAND_KWH))}
        if continuing_manual:
            self.grant["manual_since"] = request.started_at
        if self.config.get("enphase_profile") == AI_OPTIMISATION:
            self.grant["enphase_profile"] = AI_OPTIMISATION
            if keeps_manual_mode:
                self.grant["manual_mode_owned"] = True
            self.grant["cap_checked_at"] = request.started_at
            if request.origin_meter is None:
                request.origin_meter = meter_kwh(self.hass, self.config.get("meter_entity"), request.started_at)
                request.last_meter = request.origin_meter
            else:
                for key in ("cap_checked_at", "last_known_used_kwh", "unmetered_exposure_kwh"):
                    if key in old:
                        self.grant[key] = old[key]
        self.grant["binding"] = self._binding(vehicle_id)
        self.grant["start_watch_since"] = old.get("start_watch_since")
        replacing_start = self.pending["kind"] == "manual" if self.pending else self.grant["start_watch_since"] is not None
        if previous and previous["generation"] != request.generation and replacing_start:
            # Keep ownership needed for a stop, but never borrow an old start
            # attempt or readback for the freshly authorized order.
            self.pending = None
            if old.get("manual_since") is not None:
                self.grant["manual_seconds"] += max(0, request.started_at - old["manual_since"])
            self.grant["manual_since"] = None
            self.grant["start_watch_since"] = None
            self._start_restored_at = 0.0
        native_generation = state(self.hass, self.config.get("generation_entity"))
        self.grant["legacy_generation"] = native_generation.state if native_generation else None
        self.fault = None
        self._notified_fault = None
        self._notified_status = None
        self._stop_requested = False
        self._cleanup_connection = None
        self._restored = False
        self._external_mode = False
        self._clear_idle_pause()
        self._price_stop_requested = False

    async def authorize(self, vehicle_id: str) -> None:
        """Compatibility helper; production Start validates before mutation."""
        self.assign_authority(vehicle_id, self.validate_start(vehicle_id))
        await self.coordinator._save(immediate=True)

    def owns(self, vehicle_id: str, *, terminal: bool = False) -> bool:
        """Generation and attachment bind every callback, not just vehicle name."""
        request = self.coordinator.sessions.get(vehicle_id)
        return bool(self.grant and request and self.grant["vehicle_id"] == vehicle_id and self.grant["generation"] == request.generation and self.grant["connection_id"] == request.connection_id and (terminal or not request.terminal))

    def _same_attachment(self) -> bool:
        if not self.grant or self._connection_id() != self.grant["connection_id"]:
            return False
        if self._ai_grant:
            plug = state(self.hass, self.grant["binding"].get("plug_entity"))
            return bool(not self.grant.get("ai_detached") and plug and plug.state == "on")
        return True

    def _connection_id(self) -> str | None:
        return connection_identity(self.hass, self.config)

    def _can_restore_unplugged_smart(self, edge: float, now: float) -> bool:
        cfg = self.config
        plug = state(self.hass, cfg.get("plug_entity"))
        online = state(self.hass, cfg.get("charger_connectivity_entity"))
        if (now < edge or not plug or plug.state != "off" or plug.last_changed.timestamp() != edge
                or cfg.get("charger_connectivity_entity") and (not online or online.state != "on")
                or self._external_mode or self.fault in OWNERSHIP_LOST or self.interlock()
                or not self.owns(self.grant["vehicle_id"], terminal=True)
                or self.price_charge or self.green_hold
                or any(not request.terminal for request in self.coordinator.sessions.values())):
            return False
        power = physical_power(self.hass, cfg, now)
        selected = state(self.hass, cfg.get("control_mode_entity"))
        return bool(power["fresh"] and power["independent"] and not power["positive"]
                    and power["received_at"] >= edge - 2
                    and self._mode_confirmed("Manual") and selected
                    and "Smart" in (selected.attributes.get("options") or ())
                    and self.hass.services.has_service("select", "select_option"))

    async def _restore_unplugged_smart(self, now: float) -> bool:
        """Return the free charger to Smart once, independently of any request."""
        cleanup = self.grant and self.grant.get("unplug_restore")
        if not cleanup:
            return False
        edge, sent = cleanup["edge"], cleanup["sent"]
        plug = state(self.hass, self.config.get("plug_entity"))
        selected = state(self.hass, self.config.get("control_mode_entity"))
        attachment_changed = plug and (plug.state == "on"
                                       or plug.state == "off" and plug.last_changed.timestamp() != edge)
        ownership_ended = (self._external_mode or self.foreign_reason() or self.fault in OWNERSHIP_LOST
                           or selected and selected.state in {"Green", "Scheduled"})
        if ownership_ended or sent is None and attachment_changed:
            self.status = "unplug_smart_restore_superseded"
        elif self._mode_confirmed("Smart", sent):
            self.status = "unplug_smart_confirmed"
            ownership_ended = True
        elif sent is not None and now - sent >= FEEDBACK_TIMEOUT or edge > now + MAX_CLOCK_SKEW:
            self.status = "unplug_smart_unconfirmed"
        else:
            self.status = "waiting_unplug_smart_feedback" if sent is not None else "waiting_unplug_smart_restore"
            if sent is None and self._can_restore_unplugged_smart(edge, now):
                cleanup["sent"] = now
                await self.coordinator._save(immediate=True)
                try:
                    await self._call("select", "select_option", self.config["control_mode_entity"],
                                     option="Smart", unplug_restore=True)
                except DispatchRefused:
                    cleanup["sent"] = None
                    await self.coordinator._save(immediate=True)
                    return True
                except (TimeoutError, HomeAssistantError, ValueError):
                    _LOGGER.warning("Unplug Smart restore has no service confirmation; waiting for charger feedback")
                self.status = "waiting_unplug_smart_feedback"
            elif sent is None and now - edge >= FEEDBACK_TIMEOUT:
                # The same free cable may still get fresh measurements later.
                await self._notify_fault("unplug_smart_waiting_readback")
            return True
        self.grant.pop("unplug_restore")
        if ownership_ended:
            self.grant.pop("manual_mode_owned", None)
        await self.coordinator._save(immediate=True)
        if self.status == "unplug_smart_unconfirmed":
            await self._notify_fault(self.status)
        return True

    def _mode_confirmed(self, option: str, sent: float | None = None) -> bool:
        cfg = self.grant["binding"] if self.owned_manual and self.grant else self.config
        selected, feedback = state(self.hass, cfg.get("control_mode_entity")), state(self.hass, cfg.get("control_feedback_entity"))
        reported = state(self.hass, cfg.get("control_report_entity"))
        report_time = timestamp(reported.state) if reported else None
        expected = {"Manual": "MANUAL_CHARGING", "Green": "GREEN_CHARGING", "Smart": "SMART_CHARGING"}[option]
        switch = state(self.hass, cfg.get("charger_switch_entity"))
        power = physical_power(self.hass, cfg, dt_util.utcnow().timestamp())
        stopped = switch and switch.state == "off" and power["fresh"] and not power["positive"]
        recent = report_time is not None and -60 <= dt_util.utcnow().timestamp() - report_time <= 600
        if self.config.get("charger_fault_recovery"):
            # Stable cached mode is enough to send a new mode intent. Its
            # acknowledgment remains separate from proof of physical charging.
            changed_feedback = sent is not None and feedback and feedback.last_updated.timestamp() >= sent-2
            fresh_power = sent is not None and power["fresh"] and power["received_at"] >= sent-2
            recent = recent or sent is None or bool(changed_feedback or fresh_power)
        acknowledged = sent is None or report_time is not None and report_time >= sent-2 or stopped
        if self.config.get("charger_fault_recovery") and sent is not None:
            acknowledged = acknowledged or bool(feedback and feedback.last_updated.timestamp() >= sent-2 and feedback.attributes.get("effective_mode") == expected) or bool(power["fresh"] and power["received_at"] >= sent-2 and power["positive"])
        matches_selection = bool(selected and (selected.state == option or option == "Smart" and self._charger_mode_input(selected) and selected.state == "unknown"))
        return bool(matches_selection and feedback and feedback.state not in {"unknown","unavailable"} and feedback.attributes.get("requested_mode") is None and feedback.attributes.get("preferred_mode") == expected and (option == "Smart" or feedback.attributes.get("effective_mode") == expected or stopped) and recent and acknowledged)

    def _running_manual_readback(self, now: float) -> bool:
        """Observe continuing Manual; this is not acknowledgment of a new write."""
        cfg = self.grant["binding"]
        selected = state(self.hass, cfg.get("control_mode_entity"))
        feedback = state(self.hass, cfg.get("control_feedback_entity"))
        power = physical_power(self.hass, cfg, now)
        return bool(power["fresh"] and power["positive"]
                    and (self.pending is None or power["received_at"] > self.pending["sent"])
                    and selected and selected.state == "Manual"
                    and feedback and feedback.state not in {"unknown", "unavailable"}
                    and feedback.attributes.get("requested_mode") is None
                    and feedback.attributes.get("preferred_mode") == "MANUAL_CHARGING"
                    and feedback.attributes.get("effective_mode") == "MANUAL_CHARGING")

    def continuing_manual(self, request: Any) -> bool:
        """Preserve the start of our current block, including its start handshake."""
        owned = bool(request and self.coordinator.sessions.get(request.vehicle_id) is request
                    and self.enabled and self.owned_manual and self.owns(request.vehicle_id)
                    and self._same_attachment() and not self._stop_requested and not self._cleanup_required
                    and not self.fault and not self._external_mode and not self.foreign_reason()
                    and (self.pending is None or self.pending.get("kind") == "manual"))
        if not owned:
            return False
        reason = self.interlock()
        return not reason or reason in TRANSIENT_INTERLOCKS

    def unpriced_started(self, request: Any) -> bool:
        """Keep one started fallback block contiguous, bound to its departure."""
        if not request or not self.owns(request.vehicle_id) or not self.grant or "unpriced_departure" not in self.grant:
            return False
        previous = self.grant["unpriced_departure"]
        if previous is None or request.departure is None:
            return previous is request.departure
        previous, current = finite(previous), finite(request.departure)
        return previous is not None and current is not None and abs(previous-current) <= 60

    def _unpriced_dispatch_due(self, now: float) -> bool:
        request = self.coordinator.sessions.get(self.grant["vehicle_id"]) if self.grant else None
        remaining = finite(request.remaining_kwh) if request else None
        if request is None or request.terminal or remaining is None:
            return False
        try:
            power = self.coordinator.planning_power(request.vehicle_id)
        except ValueError:
            return False
        return deadline_fallback(now, request.departure, max(0, remaining), power, started=self.unpriced_started(request)).mode == "Manual"

    def vehicle_actuator(self, vehicle_id: str, key: str, domain: str) -> State | None:
        """Only address a configured control on the car reporting its cable."""
        profile = self.coordinator.profiles.get(vehicle_id, {})
        registry = self.hass.data.get(er.DATA_REGISTRY)
        entity_id = profile.get(key)
        cable = profile.get("cable_entity")
        if not registry or not entity_id or not cable or cable == self.config.get("plug_entity"):
            return None
        writer, sensor = registry.async_get(entity_id), registry.async_get(cable)
        if (not writer or writer.domain != domain or not writer.device_id or not sensor
                or writer.device_id != sensor.device_id or entity_id == self.config.get("charger_switch_entity")):
            return None
        if writer.platform == "tessie" and writer.translation_key != {
            "limit_entity": "charge_state_charge_limit_soc",
            "vehicle_charge_switch_entity": "charge_state_charging_state",
        }.get(key):
            return None
        soc_id = profile.get("soc_entity")
        soc = registry.async_get(soc_id) if soc_id else None
        if not soc or soc.device_id != writer.device_id:
            return None
        return state(self.hass, entity_id)

    def _attached_vehicle(self, vehicle_id: str, now: float) -> bool:
        if (vehicle_id not in self.coordinator.profiles or not self._same_attachment()
                or self.interlock() or self._external_mode or self.foreign_reason()
                or self.coordinator.other_vehicle_connected(vehicle_id)):
            return False
        car = vehicle_snapshot(self.hass, self.coordinator.profile(vehicle_id), self.config)
        return bool(car.connected is True and car.shared_connected is True and car.home is not False
                    and car.soc.fresh(now) and car.soc.unit == "%" and finite(car.soc.value) is not None
                    and 0 <= car.soc.value <= 100)

    async def raise_for_start(self, vehicle_id: str, target: float, original: State | None) -> None:
        """One opt-in, consumed before dispatch. Plan from readback only, never restore."""
        now = dt_util.utcnow().timestamp()
        source = self.vehicle_actuator(vehicle_id, "limit_entity", "number")
        if (not self.enabled or self._stop_requested or not self.owns(vehicle_id) or self.ai_stop_latched
                or self.pending or self.price_charge or self.green_hold or self.fault
                or not source or not original or source.entity_id != original.entity_id
                or source.last_updated != original.last_updated
                or not self._attached_vehicle(vehicle_id, now)):
            await self._notify_fault("limit_raise_skipped")
            return
        profile = self.coordinator.profile(vehicle_id)
        snapshot = vehicle_snapshot(self.hass, profile, self.config)
        try:
            if target != self.coordinator.target(profile):
                raise ValueError("Target changed during Start")
            need = demand(self.coordinator._config(vehicle_id, profile), snapshot, target, now)
        except ValueError:
            await self._notify_fault("limit_raise_skipped")
            return
        requested = need.requested_soc
        if requested <= snapshot.limit_soc.value or snapshot.soc.value >= requested:
            return
        low, high, step = (finite(source.attributes.get(key)) for key in ("min", "max", "step"))
        if (not need.source_fresh or not snapshot.limit_soc.fresh(now)
                or abs(snapshot.limit_soc.measured_at - snapshot.soc.measured_at) > MAX_COHERENCE_SPREAD
                or low is None or high is None or not low <= requested <= high
                or step is None or step < 1e-6 or abs((requested - low) / step - round((requested - low) / step)) > 1e-6
                or not self.hass.services.has_service("number", "set_value")):
            await self._notify_fault("limit_raise_skipped")
            return
        try:
            await self._dispatch("number", "set_value", source.entity_id, value=requested)
        except (Invalid, ValueError, TimeoutError, HomeAssistantError):
            await self._notify_fault("limit_raise_unconfirmed")

    async def _dispatch(self, domain: str, service: str, entity_id: str, *, price_charge: bool = False, **values: Any) -> None:
        if price_charge:
            cfg = self.config
            allowed = (domain, service) == ("select", "select_option") and entity_id == cfg.get("control_mode_entity") and values.get("option") in {"Manual", "Smart", "Green"}
            allowed |= (domain, service) == ("switch", "turn_off") and entity_id == cfg.get("charger_switch_entity")
            if self.price_charge and (source := self._price_amps_source()):
                charge = self.price_charge
                same_charger = source.entity_id == charge.get("amps_entity")
                allowed |= same_charger and (domain, service) == ("number", "set_value") and entity_id == source.entity_id and values.get("value") in (charge.get("amps"), charge.get("restore_amps"))
                allowed |= same_charger and (domain, service) == ("enphase_ev", "start_charging") and entity_id == cfg.get("charger_switch_entity") and values.get("charging_level") == charge.get("amps")
            if not (allowed and self.price_charge and not self.green_hold and not self.foreign_reason()):
                raise DispatchRefused("price_charge_outside_actuator_authority")
        context = Context()
        self._contexts.add(context.id)
        if len(self._contexts) > 100:
            self._contexts = {context.id}
        if not price_charge and self.green_hold and service == "turn_off" and entity_id == self.config.get("charger_switch_entity"):
            self.green_hold.update(off_dispatched=True,off_context=context.id)
            await self.coordinator._save(immediate=True)
        try:
            async with asyncio.timeout(SERVICE_TIMEOUT):
                await self.hass.services.async_call(domain, service, {"entity_id": entity_id, **values}, blocking=True, context=context)
        except Invalid as exc:
            if not price_charge:
                raise
            raise DispatchRefused("price_charge_service_contract_unavailable") from exc

    async def _call(self, domain: str, service: str, entity_id: str, *, unplug_restore: bool = False,
                    **values: Any) -> None:
        if unplug_restore:
            cleanup = self._ai_grant and self.grant.get("unplug_restore")
            if (not cleanup or cleanup["sent"] is None
                    or (domain, service, values.get("option")) != ("select", "select_option", "Smart")
                    or entity_id != self.config.get("control_mode_entity")
                    or not self._can_restore_unplugged_smart(cleanup["edge"], dt_util.utcnow().timestamp())):
                raise DispatchRefused("unplug_smart_authority_changed")
            await self._dispatch(domain, service, entity_id, **values)
            return
        negative = (domain, service) == ("switch", "turn_off") or domain == "select" and values.get("option") == "Green"
        smart = domain == "select" and values.get("option") == "Smart"
        cfg = self.grant["binding"] if negative and self.grant and (self.owned_manual or self._ai_grant) else self.config
        holding = bool(self.green_hold and (self.green_hold["connection_id"] == self._connection_id() or self.green_hold.get("release_required")) and self.green_hold["binding"] == {k:self.config.get(k) for k in BINDING_KEYS})
        if self.green_hold and not self.owned_manual and self.green_hold["binding"] != {k:self.config.get(k) for k in BINDING_KEYS}:
            raise DispatchRefused("economic_pause_binding_changed")
        green_resuming = bool(holding and self.green_hold.get("stage") == "resume_switch" and self.green_hold.get("pre_pause_on") is True and self.green_hold.get("off_confirmed") is True and not self.idle_blocked and not self._green_interrupt and
                              self._mode_confirmed("Green") and domain == "switch" and service == "turn_on" and entity_id == cfg.get("charger_switch_entity"))
        profile = self.coordinator.profiles.get(self.grant["vehicle_id"], {}) if self.grant else {}
        allowed = domain == "select" and service == "select_option" and entity_id == cfg.get("control_mode_entity") and values.get("option") in {"Green", "Manual"}
        allowed |= smart and service == "select_option" and self._ai_grant and entity_id == self.grant["binding"].get("control_mode_entity")
        allowed |= domain == "switch" and service in {"turn_on", "turn_off"} and entity_id == cfg.get("charger_switch_entity")
        allowed |= domain == "switch" and service == "turn_on" and profile.get("kind") == "tesla" and entity_id == profile.get("vehicle_charge_switch_entity")
        if not allowed:
            raise DispatchRefused("actuator_target_outside_configured_allowlist")
        if smart and (not self.enabled or self._stop_requested or self.grant.get("ai_stop_latched") or
                      not self.owns(self.grant["vehicle_id"]) or not self.pending or self.pending["kind"] != "smart"):
            raise DispatchRefused("smart_handoff_requires_active_request")
        reason = self.foreign_reason() or ("external_mode_command" if self._external_mode else None)
        if reason:
            raise DispatchRefused(reason)
        if not negative and (reason := self.interlock(check_grant=not green_resuming)):
            raise DispatchRefused(reason)
        cleanup = negative and self.owned_manual and self.grant and not self._ai_grant
        if not self._same_attachment() and not cleanup and not (holding and (negative or green_resuming)):
            raise DispatchRefused("attachment_changed_before_actuator_call")
        source = state(self.hass, entity_id)
        if smart and (not source or "Smart" not in (source.attributes.get("options") or ())):
            raise DispatchRefused("smart_mode_unavailable")
        if negative and (source is None or source.state in {"unknown", "unavailable"} or not self.hass.services.has_service(domain, service)):
            raise DispatchRefused("waiting_actuator_source")
        positive = (domain, service) == ("switch", "turn_on") or domain == "select" and values.get("option") == "Manual"
        if positive and not green_resuming and not (self.grant and self.owns(self.grant["vehicle_id"])):
            raise DispatchRefused("positive_call_requires_active_request")
        if positive and self._stop_requested and not green_resuming:
            raise DispatchRefused("stop_precedes_positive_actuator_call")
        if positive and self._ai_grant and self.grant.get("ai_stop_latched"):
            raise DispatchRefused("stop_precedes_positive_actuator_call")
        if positive and not green_resuming and not price_feed_live(self.hass, self.config, dt_util.utcnow().timestamp()):
            if not self._unpriced_dispatch_due(dt_util.utcnow().timestamp()):
                raise DispatchRefused("fallback_window_not_due")
        try:
            await self._dispatch(domain, service, entity_id, **values)
        except (TimeoutError, Invalid, HomeAssistantError) as exc:
            if (self.pending and self.pending["kind"] == "stop" and (domain, service) == ("switch", "turn_off")
                    and entity_id == cfg.get("charger_switch_entity")):
                _LOGGER.warning("Charger stop not acknowledged, awaiting independent power feedback")
                return
            if not isinstance(exc, TimeoutError):
                raise
            # A cloud timeout is not proof that the charger rejected the write.
            # Its already durable intent must await feedback, never be resent.
            mode_intent = domain == "select" and self.pending and (
                self.owned_manual and values.get("option") == "Manual" and self.pending["kind"] == "manual"
                or smart and self.pending["kind"] == "smart"
            )
            if not mode_intent:
                raise
            _LOGGER.warning("Charger mode service timed out; retaining its intent and awaiting feedback without resending (%s.%s)", domain, service)

    async def _begin(self, kind: str, now: float, *, recovery: bool = False) -> None:
        self.pending = {"kind": kind, "sent": now, "attempts": 1, "last_attempt": now}
        if kind == "stop" and self.grant:
            self.pending.update(stop_generation=self.grant["generation"], stop_route="charger_switch")
        self._start_restored_at = 0.0
        if recovery and kind == "manual":
            self.pending["recovery"] = True
        await self.coordinator._save(immediate=True)

    async def _green(self, now: float, *, smart: bool = False) -> None:
        """Finish the owned charger operation before yielding to its idle mode."""
        if self._ai_grant:
            await self._yield_ai(now, smart=smart)
            return
        if not self.owned_manual:
            return
        cfg = self.grant["binding"]
        if self.pending is None or self.pending.get("kind") not in {"stop", "green"}:
            await self._begin("stop", now)
            await self._call("switch", "turn_off", cfg["charger_switch_entity"])
            self.status = "waiting_physical_stop"
            return
        sent = self.pending["sent"]
        if self.pending["kind"] == "stop":
            switch = state(self.hass, cfg["charger_switch_entity"])
            power = physical_power(self.hass, cfg, now)
            if not (switch and switch.state == "off" and self._stop_power_confirmed(power)):
                self.status = "waiting_physical_stop"
                await self._retry_negative("switch", "turn_off", cfg["charger_switch_entity"], now)
                return
            await self._begin("green", now)
            await self._call("select", "select_option", cfg["control_mode_entity"], option="Green")
            self.status = "waiting_green_feedback"
            return
        if not self._mode_confirmed("Green", sent):
            self.status = "waiting_green_feedback"
            await self._retry_negative("select", "select_option", cfg["control_mode_entity"], now, option="Green")
            return
        await self._finish_manual(now, "green_confirmed")

    async def _finish_manual(self, now: float, status: str) -> None:
        if self.grant and self.grant.get("manual_since") is not None:
            self.grant["manual_seconds"] += max(0, now - self.grant["manual_since"])
            self.grant["manual_since"] = None
        if self.grant:
            self.grant["start_watch_since"] = None
            if status == "smart_confirmed":
                self.grant.pop("manual_mode_owned", None)
        self.owned_manual, self.pending = False, None
        if self.limit is None:
            self._cleanup_required = False
        self.status = status
        await self.coordinator._save(immediate=True)

    def _stop_power_confirmed(self, power: dict[str, Any]) -> bool:
        """A low pre-command sample cannot prove an actuator stopped the car."""
        # Green may use the configured EVSE fallback for ordinary stops only.
        pending = self.pending
        if not pending or pending["kind"] != "stop":
            return False
        ordinary_green = (not self._ai_grant and pending.get("attempts", 1) == 1
                          and pending.get("stop_route", "charger_switch") == "charger_switch"
                          and "late_stop_generation" not in pending and self.fault != "actuator_feedback_timeout")
        return bool(power["fresh"] and not power["positive"] and (power["independent"] or ordinary_green)
                    and power["received_at"] >= pending.get("last_attempt", pending["sent"]))

    async def _yield_ai(self, now: float, *, smart: bool) -> None:
        """Pause an owned block, or enforce an attachment-bound Stop in Slim."""
        if not self._same_attachment():
            current = self._connection_id()
            if current and current != self.grant["connection_id"] and (self.owned_manual or self.pending):
                await self._finish_manual(now, "attachment_or_command_replaced")
            return
        cfg = self.grant["binding"]
        latched = self.grant.get("ai_stop_latched") is True
        smart = smart and not latched and not self._stop_requested
        power = physical_power(self.hass, cfg, now)
        switch = state(self.hass, cfg.get("charger_switch_entity"))
        idle = bool(switch and switch.state == "off" and power["fresh"] and power["independent"] and not power["positive"])
        selected = state(self.hass, cfg.get("control_mode_entity"))
        smart_available = bool(selected and selected.state != "unavailable" and "Smart" in (selected.attributes.get("options") or ()))
        kind = self.pending.get("kind") if self.pending else None
        if kind == "smart" and smart:
            if self._mode_confirmed("Smart", self.pending["sent"]):
                await self._finish_manual(now, "smart_confirmed")
            else:
                self.status = "waiting_smart_feedback"
            return
        if not (self.owned_manual or latched or kind in {"stop", "smart"}):
            if not smart or not self._mode_confirmed("Manual"):
                return
            if not smart_available and idle:
                self.status = "smart_mode_unavailable"
                return
        if kind != "stop":
            if latched and self.grant.get("ai_stop_confirmed") and not self.owned_manual:
                if idle:
                    self.status = "ai_stop_confirmed"
                    return
                if not power["positive"] and (not switch or switch.state != "on"):
                    self.status = "owned_stop_unconfirmed"
                    await self._notify_fault(self.status)
                    return
            await self._begin("stop", now)
            await self._call("switch", "turn_off", cfg["charger_switch_entity"])
            self.status = "waiting_physical_stop"
            return
        if not (idle and self._stop_power_confirmed(power)):
            self.status = "waiting_physical_stop"
            await self._retry_negative("switch", "turn_off", cfg["charger_switch_entity"], now)
            return
        if smart and smart_available:
            await self._begin("smart", now)
            await self._call("select", "select_option", cfg["control_mode_entity"], option="Smart")
            self.status = "waiting_smart_feedback"
            return
        if latched:
            self.grant["ai_stop_confirmed"] = True
        await self._finish_manual(now, "ai_stop_confirmed" if latched else "smart_mode_unavailable" if smart else "ai_manual_stopped")

    def _late_stop_confirmed(self, request: Any, now: float) -> bool:
        """A delayed pause acknowledgement cannot clear a failed Start or a user Stop."""
        if (not self.pending or self.pending["kind"] != "stop" or not request
                or self.pending.get("late_stop_generation") != request.generation
                or self.fault != "actuator_feedback_timeout" or not self.owned_manual
                or not self.enabled or self._cleanup_required or self._stop_requested or self.ai_stop_latched
                or not self.owns(request.vehicle_id) or not self._same_attachment()):
            return False
        cfg = self.grant["binding"]
        power = physical_power(self.hass, cfg, now)
        switch = state(self.hass, cfg.get("charger_switch_entity"))
        charging = state(self.hass, self.config.get("charging_entity"))
        return bool(switch and switch.state == "off" and self._stop_power_confirmed(power)
                    and (not self.config.get("charging_entity") or charging and charging.state == "off"))

    async def _reconcile_completed_cleanup(self, now: float) -> None:
        """Retire a legacy leftover flag only after the same charger is idle."""
        if not self._cleanup_required or self.owned_manual or self.pending or self.limit or not self.grant:
            return
        vehicle_id = self.grant["vehicle_id"]
        if not self.owns(vehicle_id, terminal=True) or not self._same_attachment() or self.grant["binding"] != self._binding(vehicle_id):
            return
        switch = state(self.hass, self.config.get("charger_switch_entity"))
        power = physical_power(self.hass, self.config, now)
        report = state(self.hass, self.config.get("control_report_entity"))
        reported_at = timestamp(report.state) if report else None
        recent = reported_at is not None and -60 <= now - reported_at <= 600
        if recent and self._mode_confirmed("Green") and switch and switch.state == "off" and power["fresh"] and power["independent"] and not power["positive"]:
            self._cleanup_required = False
            self.grant["start_watch_since"] = None
            await self.coordinator._save(immediate=True)
            _LOGGER.info("Retired completed cleanup for generation %s using fresh idle power from %s (fallback=%s); fault and request preserved", self.grant["generation"], power["entity_id"], power["fallback_used"])

    def _stop_route(self, attempt: int, after: float, now: float) -> tuple[str, str, str] | None:
        """Escalate only if an independent meter still sees this load after the last stop."""
        if (not self.pending or self.pending["kind"] != "stop" or not self.grant
                or self.pending.get("stop_generation") != self.grant["generation"]
                or self._external_mode or self.foreign_reason() or not self._same_attachment()
                or self.grant["binding"] != self._binding(self.grant["vehicle_id"])):
            return None
        vehicle_id = self.grant["vehicle_id"]
        power = physical_power(self.hass, self.config, now)
        if (not self.owns(vehicle_id, terminal=True) or not (self.owned_manual or self.ai_stop_latched)
                or self.fault in OWNERSHIP_LOST or now - self.pending["sent"] > FEEDBACK_TIMEOUT
                or not power["independent"] or not power["positive"] or not after < power["received_at"] <= now):
            return None
        if attempt == 2 and self.hass.services.has_service("enphase_ev", "stop_charging"):
            charger = self._price_charger_entity("switch", "charging")
            if charger and charger.entity_id == self.config.get("charger_switch_entity"):
                return "enphase_ev", "stop_charging", charger.entity_id
        request = self.coordinator.sessions[vehicle_id]
        # Use the same switch eligibility as the existing vehicle start path.
        if (attempt == 3 and self.enabled and self.grant["binding"]["vehicle"].get("kind") == "tesla"
                and not request.identity_gap and request.connection_gap_since is None
                and self._attached_vehicle(vehicle_id, now)):
            switch = self.vehicle_actuator(vehicle_id, "vehicle_charge_switch_entity", "switch")
            if switch and switch.state == "on" and self.hass.services.has_service("switch", "turn_off"):
                return "switch", "turn_off", switch.entity_id
        return None

    async def _retry_negative(self, domain: str, service: str, entity_id: str, now: float, **values: Any) -> None:
        """Bound all stop paths together to three attempts, at least 30s apart."""
        source = state(self.hass, entity_id)
        available = source and source.state not in {"unknown", "unavailable"} and self.hass.services.has_service(domain, service)
        if not available:
            self.status = "waiting_actuator_source"
        pending = self.pending
        if not pending or pending.get("attempts", 1) >= 3:
            return
        previous = pending.get("last_attempt", pending["sent"])
        if now - previous < 30:
            return
        attempt = pending.get("attempts", 1) + 1
        route = self._stop_route(attempt, previous, now)
        if not route and not available:
            return
        before = pending.copy()
        pending.update(attempts=attempt, last_attempt=now)
        if pending["kind"] == "stop":
            pending["stop_route"] = "charger_switch" if not route else "vehicle" if attempt == 3 else "enphase_ev"
        await self.coordinator._save(immediate=True)
        if pending is not self.pending:
            return
        if route:
            if route != self._stop_route(attempt, previous, dt_util.utcnow().timestamp()):
                # No service received this intent. Reassess on the next observation.
                pending.clear()
                pending.update(before)
                await self.coordinator._save(immediate=True)
                return
            try:
                await self._dispatch(*route)
            except (Invalid, TimeoutError, HomeAssistantError):
                self.status = "owned_stop_unconfirmed"
            if pending["stop_route"] == "vehicle":
                self.grant["vehicle_stop_attempt"] = {"entity_id": route[2], "sent": now}
                await self.coordinator._save(immediate=True)
                await self._notify_fault("vehicle_stop_attempt")
            return
        await self._call(domain, service, entity_id, **values)

    async def _notify_fault(self, reason: str | None = None) -> None:
        """One local HA warning; never a silent unconfirmed physical stop."""
        slot = "_notified_fault" if reason is None else "_notified_status"
        reason = reason or self.fault
        if reason is None or (reason != "vehicle_stop_attempt" and reason == getattr(self, slot)):
            return
        setattr(self, slot, reason)
        if self.hass.services.has_service("persistent_notification", "create"):
            audit = self.limit_audit
            extra = (f" Laadlimiet {audit['entity_id']}: AdaptiveCharge schreef {audit['written']}%; oorspronkelijke instelling {audit['original']}%. Automatisch herstel is overgedragen; controleer deze voertuiglimiet zelf." if audit and audit.get("retired_reason") else "")
            message = {
                "limit_raise_skipped": "De autolimiet is niet verhoogd. Controleer de voertuiggegevens en de ingestelde limiet. De gemelde limiet blijft gelden.",
                "limit_raise_unconfirmed": "De verhoging is niet bevestigd. Controleer de limiet in de auto. AdaptiveCharge herhaalt de verhoging niet.",
                "physical_start_unconfirmed": "AdaptiveCharge heeft geen laadvermogen kunnen bevestigen. De opdracht blijft bewaard. Controleer de auto en de laadpaal.",
                "physical_start_still_unconfirmed": "De geplande laadbeurt levert nog geen bevestigd laadvermogen. Controleer de auto en de laadpaal.",
                "start_not_dispatched": "AdaptiveCharge wacht op bruikbare terugmelding van de auto of laadpaal. De opdracht blijft bewaard.",
                "start_still_not_dispatched": "De laadstart wacht nog op een meting. Controleer de terugmelding van de laadpaal en de vermogenssensor.",
                "foreign_controller_requires_new_start": "Een andere bediening heeft de laadpaal overgenomen. De oude opdracht blijft bewaard; een nieuwe eigen Start is nodig voor overname.",
                "external_mode_command_requires_new_start": "De laadmodus is door een andere bediening gewijzigd. De opdracht blijft bewaard; een nieuwe eigen Start is nodig voor overname.",
                "unplug_smart_waiting_readback": "De laadpaal meldde loskoppelen. AdaptiveCharge wacht nog op bruikbare terugmelding om van Handmatig naar Slim te gaan. Controleer de laadpaal en de vermogenssensor.",
                "price_charge_amps_exceeded": "Het gemeten vermogen overschreed de ingestelde laadstroom. De paal kreeg direct een stopopdracht. Alleen bij een korte startpiek is één nieuwe poging in een later voordelig kwartier mogelijk.",
                UNSOLICITED_RESTART: "De paal laadt opnieuw na een bevestigde stop. AdaptiveCharge gaf geen nieuwe start. Controleer de laadsessie. Na bevestigde stilstand kun je de prijsregeling hervatten als de knop beschikbaar is.",
                "unplug_smart_unconfirmed": "Na loskoppelen kon AdaptiveCharge Slim niet bevestigen. Controleer de laadmodus vóór je opnieuw aansluit.",
            }.get(reason, "Geen automatische nieuwe laadstart. Controleer de besturingsstatus en het fysieke laadvermogen; een aangevraagde stop kan nog onbevestigd zijn.")
            if reason in {"actuator_feedback_timeout", "owned_stop_unconfirmed"} and self.pending and self.pending["kind"] == "stop":
                message = "Het stoppen is nog niet bevestigd. Controleer direct het laadvermogen en stop zo nodig in de auto."
            notification_id = f"{DOMAIN}_{self.coordinator.entry.entry_id}"
            if reason == "vehicle_stop_attempt":
                notification_id += "_vehicle_stop"
                entity_id = self.grant["vehicle_stop_attempt"]["entity_id"]
                message = (f"De laadpaal bleef vermogen leveren. AdaptiveCharge heeft een stoppoging gedaan via {entity_id}. "
                           "Controleer het laadvermogen en bij de volgende laadbeurt de laadschakelaar van de auto.")
            if reason == "explicit_stop_preserved":
                message = f"De laadopdracht is gestopt. De eerder door AdaptiveCharge gepauzeerde laadschakelaar {self.config.get('charger_switch_entity')} blijft uit. Ook Green hervat pas als je de schakelaar weer aanzet of de auto opnieuw aansluit."
            if reason == "invalid_stored_green_pause":
                message = "De bewaarde economische pauze is ongeldig. De laadschakelaar kan nog uit staan; besturing blijft uit tot je deze toestand controleert."
            await self.hass.services.async_call("persistent_notification", "create", {"notification_id": notification_id, "title": "AdaptiveCharge vraagt aandacht", "message": message + extra}, blocking=True)

    async def _start_switch(self, entity_id: str, stage: str, now: float, *, retry_after: float | None = None) -> None:
        """Store intent before dispatch, including a possibly received timeout."""
        before = self.pending.copy()
        charger_start = stage == "charger_start_at"
        if charger_start:
            self.pending.pop("charger_call_completed", None)
        if retry_after is not None:
            self.pending["start_retried"] = True
        self.pending[stage] = now
        await self.coordinator._save(immediate=True)
        try:
            cfg = self.config
            plug = state(self.hass, cfg.get("plug_entity"))
            check_at = dt_util.utcnow().timestamp()
            power = physical_power(self.hass, cfg, check_at)
            if not plug or plug.state != "on" or not power["fresh"]:
                raise DispatchRefused("waiting_actuator_source")
            if (
                power["positive"] or not self._mode_confirmed("Manual", before["sent"])
                or not charger_start and not self._may_request_vehicle_start(check_at, power)
                or retry_after is not None and not self._confirmed_idle_since(check_at, retry_after, power)
            ):
                self.pending = before
                await self.coordinator._save(immediate=True)
                return
            await self._call("switch", "turn_on", entity_id)
        except DispatchRefused:
            self.pending = before
            await self.coordinator._save(immediate=True)
            raise
        except TimeoutError:
            _LOGGER.warning("Start not acknowledged by %s; checking physical feedback", entity_id)
        else:
            if charger_start:
                self.pending["charger_call_completed"] = True
        observed_at = dt_util.utcnow().timestamp()
        observed = await self._observe_start(observed_at, physical_power(self.hass, self.config, observed_at))
        if not observed and self.pending.get("charger_call_completed") and charger_start:
            await self.coordinator._save(immediate=True)

    def _may_request_vehicle_start(self, now: float, power: dict[str, Any]) -> bool:
        """Allow one vehicle request after a completed Enphase start in effective Manual."""
        switch = state(self.hass, self.config.get("charger_switch_entity"))
        if switch and switch.state == "on" and power["fresh"] and power["received_at"] > self._start_restored_at:
            return True
        # Enphase's switch can report actual charging, which may remain OFF
        # until the vehicle requests power. A timed-out call cannot qualify.
        started = self.pending.get("charger_start_at")
        feedback = state(self.hass, self.config.get("control_feedback_entity"))
        return bool(
            self.pending.get("charger_call_completed") and started is not None
            and started >= self._start_restored_at
            and VEHICLE_START_SETTLE_SECONDS <= now - started <= 2 * FEEDBACK_TIMEOUT
            and power["fresh"] and power["received_at"] > started
            and feedback and feedback.attributes.get("effective_mode") == "MANUAL_CHARGING"
        )

    async def _observe_start(self, now: float, power: dict[str, Any]) -> bool:
        """Complete the handshake only with a fresh observation after its intent."""
        if not (power["fresh"] and power["positive"] and power["received_at"] > self.pending["sent"]):
            return False
        self.pending = None
        self.grant["start_watch_since"] = None
        if self.grant.get("manual_since") is None:
            self.grant["manual_since"] = now
        self.status = "physical_charging_observed"
        await self.coordinator._save(immediate=True)
        return True

    def _confirmed_idle_since(self, now: float, last_start: float, power: dict[str, Any]) -> bool:
        """Require affirmative idle feedback before repeating an unproven start."""
        cfg = self.config
        switch = state(self.hass, cfg.get("charger_switch_entity"))
        report = state(self.hass, cfg.get("control_report_entity"))
        reported_at = timestamp(report.state) if report else None
        meter = meter_kwh(self.hass, cfg.get("meter_entity"), now)
        return bool(
            switch and switch.state == "off"
            and reported_at is not None and last_start < reported_at <= now + 60
            and power["fresh"] and power["independent"] and not power["positive"]
            and power["received_at"] > last_start
            and meter is not None and meter == self.pending.get("start_meter_kwh")
        )

    async def _manual(self, now: float, *, urgent: bool = False) -> None:
        cfg = self.config
        if self.owned_manual and self.pending is None and self.grant.get("manual_since") is not None:
            since = self.grant.get("start_watch_since") if self.grant else None
            if since is not None:
                power = physical_power(self.hass, cfg, now)
                if power["fresh"] and power["positive"] and power["received_at"] > since:
                    self.grant["start_watch_since"] = None
                    await self.coordinator._save(immediate=True)
                elif now - since > FEEDBACK_TIMEOUT:
                    self.status = "physical_start_unconfirmed"
                    await self._notify_fault("physical_start_unconfirmed")
                    return  # Preserve command; neither retry On nor cancel a phase pause.
            self.status = "manual_requested"  # Zero/anonymous OFF is not a retry.
            return
        if not self.owned_manual or self.pending is None:
            if not (self._mode_confirmed("Smart" if self._ai_grant else "Green") or self._mode_confirmed("Manual")):
                self.status = "waiting_existing_mode_feedback"
                return
            owned_before = self.owned_manual
            mode_owned_before = self.grant.get("manual_mode_owned")
            self.owned_manual = True
            if self._ai_grant:
                self.grant["manual_mode_owned"] = True
            prior_manual_since = self.grant.get("manual_since")
            if self.grant and self.grant.get("manual_since") is None:
                self.grant["manual_since"] = now
            await self._begin("manual", now)
            try:
                await self._call("select", "select_option", cfg["control_mode_entity"], option="Manual")
            except DispatchRefused:
                self.owned_manual, self.pending = owned_before, None
                self.grant["manual_since"] = prior_manual_since
                if not mode_owned_before:
                    self.grant.pop("manual_mode_owned", None)
                raise  # No Manual service was issued, so no charger cleanup is owed.
            self.status = "waiting_manual_feedback"
            return
        pending = self.pending
        manual_observed = "mode_ack_at" in pending and self._running_manual_readback(now)
        if not manual_observed and not self._mode_confirmed("Manual", pending["sent"]):
            self.status = "waiting_manual_feedback"
            return
        first_ack = "mode_ack_at" not in pending
        if first_ack or (
            pending.get("start_meter_kwh") is None
            and "charger_start_at" not in pending and "vehicle_start_at" not in pending
        ):
            meter = meter_kwh(self.hass, cfg.get("meter_entity"), now)
            if first_ack or meter is not None:
                pending.setdefault("mode_ack_at", now)
                pending["start_meter_kwh"] = meter
                await self.coordinator._save(immediate=True)
        power = physical_power(self.hass, cfg, now)
        if await self._observe_start(now, power):
            return

        settle = min(START_SETTLE_SECONDS, URGENT_START_SETTLE_SECONDS) if urgent else START_SETTLE_SECONDS
        switch = state(self.hass, cfg["charger_switch_entity"])
        profile = self.coordinator.profile(self.grant["vehicle_id"])
        vehicle_switch = state(self.hass, profile.get("vehicle_charge_switch_entity")) if profile.get("kind") == "tesla" else None
        charger_start = pending.get("charger_start_at")
        vehicle_start = pending.get("vehicle_start_at")
        # Manual may energize the outlet itself. If it does not, arm the outlet
        # before asking the car to draw power, even when EVSE feedback is delayed.
        self.status = "waiting_physical_start"
        idle = power["fresh"] and not power["positive"]
        if idle and switch and switch.state == "off" and not charger_start:
            if now - pending["mode_ack_at"] >= settle:
                await self._start_switch(switch.entity_id, "charger_start_at", now)
            return
        manual_settled = now - pending["mode_ack_at"] >= settle
        if idle and manual_settled and vehicle_switch and vehicle_switch.state == "off" and not vehicle_start and self._may_request_vehicle_start(now, power):
            await self._start_switch(vehicle_switch.entity_id, "vehicle_start_at", now)
            return
        last_start = max(charger_start or 0, vehicle_start or 0)
        if not last_start:
            waiting = now - max(pending["mode_ack_at"] + settle, self._start_restored_at)
            if waiting >= FEEDBACK_TIMEOUT:
                self.status = "start_not_dispatched"
                await self._notify_fault("start_still_not_dispatched" if waiting >= 2 * FEEDBACK_TIMEOUT else self.status)
            return
        feedback_since = max(last_start, self._start_restored_at)
        elapsed = now - feedback_since
        if elapsed < FEEDBACK_TIMEOUT:
            return
        if elapsed < 2 * FEEDBACK_TIMEOUT and not pending.get("start_retried") and not pending.get("recovery") and self._confirmed_idle_since(now, feedback_since, power):
            self.status = "recovering_physical_start"
            await self._start_switch(switch.entity_id, "charger_start_at", now, retry_after=feedback_since)
            return
        self.status = "physical_start_unconfirmed"
        await self._notify_fault("physical_start_still_unconfirmed" if elapsed >= 2 * FEEDBACK_TIMEOUT else self.status)

    async def restore_limit(self, obligation: dict[str, Any] | None = None) -> None:
        """Retire a pre-upgrade writer without changing any vehicle setting."""
        item = self.limit if obligation is None else obligation
        if item:
            self._retire_limit("automatic_vehicle_limit_control_removed", item)
            await self.coordinator._save(immediate=True)
            await self._notify_limit(item, "automatic_vehicle_limit_control_removed")

    async def _restore_dormant_limits(self) -> None:
        for item in list(self.dormant_limits):
            try:
                await self.restore_limit(item)
            except (ValueError, TimeoutError, HomeAssistantError):
                self.status = "waiting_limit_restore_readback"

    async def _notify_limit(self, item: dict[str, Any], reason: str) -> None:
        """A vehicle-limit warning never blocks the unrelated charger's command."""
        if item.get("notified_reason") == reason:
            return
        item["notified_reason"] = reason
        if self.hass.services.has_service("persistent_notification", "create"):
            await self.hass.services.async_call("persistent_notification", "create", {"notification_id": f"{DOMAIN}_limit_{item['vehicle_id']}", "title": "Controleer de Tesla-laadlimiet", "message": f"Automatisch herstel van {item['entity_id']} is niet bevestigd. AdaptiveCharge schreef {item['written']}%; de oorspronkelijke instelling was {item['original']}%. Controleer dit in de Tesla-app."}, blocking=True)
        await self.coordinator._save(immediate=True)

    def schedule(self, result: dict[str, Any], now: float) -> None:
        """One exact next-boundary timer; callbacks only reassess current state."""
        if self._timer:
            self._timer()
            self._timer = None
        if not self.enabled and not self.price_charge:
            return
        row = result.get("vehicles", {}).get((self.grant or {}).get("vehicle_id"), {})
        times = [w[k] for group in ("windows","green_windows","pause_windows") for w in (row.get("plan") or {}).get(group, []) for k in ("start", "end") if isinstance(w.get(k), (int, float)) and w[k] > now + 0.01]
        price_end = result.get("rolling_price_policy", {}).get("quarter_end")
        if price_end is not None and price_end > now:
            times.append(price_end)
        if times:
            self._timer = async_track_point_in_utc_time(self.hass, self._wake, datetime.fromtimestamp(min(times), timezone.utc))

    def _price_charge_binding(self, config: dict[str, Any]) -> dict[str, Any]:
        binding = {key: config.get(key) for key in PRICE_CHARGE_BINDING_KEYS}
        binding["enphase_profile"] = config.get("enphase_profile", SELF_CONSUMPTION)
        return binding

    def _physical_attachment(self) -> tuple[str | None, bool]:
        """Return the physical cable identity and whether it is positively unplugged."""
        cfg = self.config
        online = state(self.hass, cfg.get("charger_connectivity_entity"))
        if cfg.get("charger_connectivity_entity") and (not online or online.state != "on"):
            return None, False
        plug = state(self.hass, cfg.get("plug_entity"))
        if plug and plug.state == "on":
            return plug.last_changed.isoformat(), False
        return None, bool(plug and plug.state == "off")

    def _price_charge_allowed(self, selected: bool) -> bool:
        return bool(selected and not self.idle_blocked and not self._green_interrupt and self._price_control_ready())

    def _price_control_ready(self) -> bool:
        return bool(self.enabled and not self._stop_requested and not self.ai_stop_latched and not self.has_limits
                    and not self._cleanup_required and not self.owned_manual and not self.pending and not self.green_hold
                    and not any(not request.terminal for request in self.coordinator.sessions.values())
                    and not self.interlock(check_grant=False))

    def _legacy_handoff_confirmed(self) -> bool:
        """Only accept the original current on the audited charger after release to Smart."""
        audit = self.price_amps_audit or {}
        source = self._price_amps_source()
        previous = audit.get("previous_amps")
        return bool(not self.price_charge and self.price_charge_audit == "price_charge_baseline_restored"
                    and audit.get("reason") == "price_charge_amps_restore_timeout"
                    and self._mode_confirmed("Smart") and source and source.entity_id == audit.get("entity_id")
                    and type(previous) is int and finite(source.state) == previous
                    and self._price_amps_target(previous, source) == previous)

    def _parked_resume_ready(self) -> bool:
        """A parked price session may still owe a protected cleanup."""
        charge = self.price_charge
        return bool(charge and charge["phase"] == "parked" and not charge.get("yield_amps_override")
                    and not any(k in charge for k in ("restore_amps", "retry_after", "surge_at", "cleanup_since"))
                    and charge["binding"] == self._price_charge_binding(self.config)
                    and self._mode_confirmed("Manual"))

    def _restart_handoff_confirmed(self, charging: State, power: dict[str, Any]) -> bool:
        """Require post-stop evidence before an operator can rearm price selection."""
        report = state(self.hass, self.config.get("control_report_entity"))
        reported = timestamp(report.state) if report else None
        feedback = state(self.hass, self.config.get("control_feedback_entity"))
        source = self._price_amps_source()
        switch = state(self.hass, self.config.get("charger_switch_entity"))
        if not feedback or not switch or not source or reported is None:
            return False
        stopped_at = max(charging.last_changed.timestamp(), switch.last_changed.timestamp(), self._restart_observed_at)
        if (min(reported, power["received_at"]) < stopped_at - 2
                or self._price_amps_target(MAX_ROLLING_CHARGE_AMPS, source) is None
                or not -MAX_CLOCK_SKEW <= dt_util.utcnow().timestamp() - reported <= MAX_EVSE_AGE):
            return False
        audit = self.price_amps_audit or {}
        if audit.get("reason") == "price_charge_amps_restore_timeout" and (
            source.entity_id != audit.get("entity_id") or finite(source.state) != audit.get("previous_amps")
        ):
            return False
        effective = feedback.attributes.get("effective_mode")
        charge = self.price_charge
        if charge:
            return bool(self.price_charge_audit == UNSOLICITED_RESTART and self._parked_resume_ready()
                        and charge.get("return_only")
                        and charge["baseline"] == "Smart" and charge.get("manual_sent")
                        and charge.get("amps_entity") == source.entity_id
                        and charge.get("original_amps") == finite(source.state)
                        and effective == "MANUAL_CHARGING")
        return (self.price_charge_audit == RELEASED_RESTART and self._mode_confirmed("Smart")
                and effective in ("GREEN_CHARGING", "SMART_CHARGING"))

    @property
    def price_control_fault(self) -> str | None:
        """Keep vehicle diagnostics without attributing a retired grant to idle pricing."""
        if (self.fault == "external_mode_command_requires_new_start" and not self._external_mode
                and not (self.grant and (self.grant.get("ai_stop_latched") or self.grant.get("unplug_restore")))
                and self._price_control_ready() and not self.foreign_reason()):
            return None
        return self.fault

    def price_resume_blocker(self) -> str | None:
        """Use the same live checks for the price sensor, button and command."""
        if not self.idle_blocked or self._price_pause_origin is None:
            return "price_resume_no_user_pause"
        if (self._closed or self.price_control_fault or self._external_mode or self.foreign_reason()
                or not self._price_control_ready() or not self.coordinator.rolling_price_hours()
                or not self.coordinator.price_enabled
                or self._events or not self._physical_attachment()[0]):
            return "price_resume_unavailable"
        power = physical_power(self.hass, self.config, dt_util.utcnow().timestamp())
        charging = self._price_charger_entity("binary_sensor", "charging")
        if self._price_pause_origin == "restart" and power["positive"]:
            self._restart_observed_at = max(self._restart_observed_at, power["received_at"])
        if not (power["independent"] and self._price_charger_stopped(power)
                and charging and charging.state == "off"):
            return "price_resume_waiting_for_idle"
        if self._price_pause_origin == "legacy_handoff" and not self._legacy_handoff_confirmed():
            return "price_resume_waiting_for_handoff"
        if self._price_pause_origin == "restart":
            return None if self._restart_handoff_confirmed(charging, power) else "price_resume_waiting_for_handoff"
        charge = self.price_charge
        if charge and (not self._parked_resume_ready() or not charge.get("keep_stopped") or charge.get("return_only")):
            return "price_resume_unconfirmed_charger"
        return None

    async def resume_price(self) -> None:
        """Release only this outlet's verified idle Stop under the coordinator lock."""
        if blocker := self.price_resume_blocker():
            raise ValueError(blocker)
        charge = self.price_charge
        previous = deepcopy(charge)
        previous_origin = self._price_pause_origin
        previous_audit = self.price_charge_audit
        previous_stop = self._price_stop_requested
        if charge:
            attachment, _ = self._physical_attachment()
            # A restart can change last_changed. Only this explicit operator
            # action authorises the currently plugged-in, independently idle outlet.
            charge.update(attachment=attachment, keep_stopped=False)
            charge.pop("return_only", None)
        if previous_origin == "restart":
            self.price_charge_audit = "price_charge_external_session_acknowledged"
        self._clear_idle_pause()
        self._price_stop_requested = False
        try:
            await self.coordinator._save(immediate=True)
        except (Exception, asyncio.CancelledError):
            self.price_charge = previous
            self.price_charge_audit = previous_audit
            self.idle_blocked = self._green_interrupt = True
            self._price_stop_requested = previous_stop
            self._price_pause_origin = previous_origin
            raise

    def _price_charger_stopped(self, power: dict[str, Any]) -> bool:
        switch = state(self.hass, self.config.get("charger_switch_entity"))
        return bool(switch and switch.state == "off" and power["fresh"] and not power["positive"])

    def _price_charger_entity(self, domain: str, translation_key: str) -> State | None:
        """Find an Enphase control or readback on the configured charger's device."""
        registry = self.hass.data.get(er.DATA_REGISTRY)
        switch = self.config.get("charger_switch_entity")
        item = registry.async_get(switch) if registry and switch else None
        if not item or item.platform != "enphase_ev" or item.translation_key != "charging" or not item.device_id:
            return None
        matches = [entry for entry in er.async_entries_for_device(registry, item.device_id)
                   if entry.domain == domain and entry.platform == item.platform
                   and entry.config_entry_id == item.config_entry_id and entry.translation_key == translation_key]
        return state(self.hass, matches[0].entity_id) if len(matches) == 1 else None

    def _price_amps_source(self) -> State | None:
        return self._price_charger_entity("number", "charging_amps")

    def _price_amps_target(self, requested: int, source: State | None, ceiling: float | None = None) -> int | None:
        if not requested or not source or not self.hass.services.has_service("enphase_ev", "start_charging"):
            return None
        low, high, step = (finite(source.attributes.get(key)) for key in ("min", "max", "step"))
        current = finite(source.state)
        if (source.attributes.get("unit_of_measurement") != "A" or low is None or high is None
                or step != 1 or not low.is_integer() or not 6 <= low <= high
                or current is None or not low <= current <= min(high, 40) or not current.is_integer()):
            return None
        target = floor(min(requested, high, ceiling if ceiling is not None else current))
        return target if target >= low else None

    @staticmethod
    def _price_amps_exceeded(target: int, power: dict[str, Any]) -> bool:
        # A planning kW setting cannot prove the number of phases. Only
        # power above the maximum even on three phases proves an overshoot.
        return power["independent"] and power["positive"] and power["kw"] > target * 3 * .253 + .25

    async def _price_charge_write(self, phase: str, now: float) -> None:
        """Persist the attempt and recheck hardware and tariff before dispatch."""
        charge, cfg = self.price_charge, self.config
        previous = charge.copy()
        if phase == "restore_amps":
            charge["restore_sent"] = now
        else:
            charge.update(phase=phase, sent=now)
        if phase == "manual":
            charge["manual_sent"] = now
        # Both Manual and Start can energise the outlet. Commit their slot in
        # the same durable snapshot as the intent, before sending either.
        reservation = None
        reserved_policy = None
        if phase in ("manual", "charging"):
            policy = self.coordinator.rolling_policy(now)
            if not policy.get("eligible"):
                self.price_charge = previous
                raise DispatchRefused("price_charge_window_closed")
            reserved_policy = policy
            reservation = self.coordinator.reserve_price_quarter(policy)
        await self.coordinator._save(immediate=True)
        try:
            if self.foreign_reason() or charge["binding"] != self._price_charge_binding(self.config):
                raise DispatchRefused("price_charge_authority_changed")
            if any(event.get("takeover") for event in self._events):
                raise DispatchRefused("price_charge_user_took_over")
            attachment, unplugged = self._physical_attachment()
            check_at = dt_util.utcnow().timestamp()
            power = physical_power(self.hass, cfg, check_at)
            stopped = self._price_charger_stopped(power)
            if phase in ("setting_amps", "manual", "charging", "restore_amps"):
                source = self._price_amps_source()
                if not source or source.entity_id != charge.get("amps_entity"):
                    raise DispatchRefused("price_charge_amps_unavailable")
                # The Enphase number can restart an already charging outlet.
                charging = self._price_charger_entity("binary_sensor", "charging")
                if not charging or charging.state != "off":
                    raise DispatchRefused("price_charge_evse_still_charging")
            if phase in ("setting_amps", "manual", "charging"):
                policy = self.coordinator.rolling_policy(check_at)
                if reserved_policy is not None and (
                    policy.get("publication_end") != reserved_policy["publication_end"]
                    or policy.get("current_eur_kwh") is None
                    or (policy["current_eur_kwh"] < 0) != (reserved_policy["current_eur_kwh"] < 0)
                    or abs(policy["current_eur_kwh"] - reserved_policy["current_eur_kwh"]) > 1e-9
                ):
                    raise DispatchRefused("price_charge_window_closed")
                target = self._price_amps_target(policy.get("requested_amps", 0), source, charge["original_amps"])
                if (attachment != charge["attachment"] or not self._price_charge_allowed(target is not None)
                        or target != charge["amps"] or check_at // PRICE_QUARTER_SECONDS != now // PRICE_QUARTER_SECONDS):
                    raise DispatchRefused("price_charge_window_closed")
                mode = "Manual" if phase == "charging" else charge["baseline"]
                correct_mode = self._mode_confirmed(mode, previous.get("manual_sent"))
                if phase == "setting_amps":
                    correct_mode |= self._mode_confirmed("Manual")
                if not stopped or not correct_mode:
                    raise DispatchRefused("price_charge_start_readback_changed")
                if phase == "manual" and finite(source.state) != target:
                    raise DispatchRefused("price_charge_amps_unconfirmed")
            if phase == "restore_amps" and (
                not (stopped or unplugged and not power["positive"])
                or any(event.get("amps_override") for event in self._events)
                or finite(source.state) not in (charge["amps"], charge["restore_amps"])
                or self._price_amps_target(charge["restore_amps"], source, charge["restore_amps"]) != charge["restore_amps"]
            ):
                raise DispatchRefused("price_charge_amps_restore_interrupted")
            if phase == "restore_amps" and not unplugged:
                # Require a report after OFF before a write which Enphase could
                # interpret as a request to restart a still-active session.
                report = state(self.hass, cfg.get("control_report_entity"))
                reported = timestamp(report.state) if report else None
                if reported is None or reported < charge["sent"] - 2:
                    raise DispatchRefused("price_charge_waiting_for_stopped_report")
            if phase == "handoff" and (
                charge.get("return_only") and not self._price_return_safe(charge, unplugged, power)
                or not (stopped or unplugged and previous["phase"] == "parked" and not power["positive"])
                or not self._mode_confirmed("Manual")
                or not attachment and not unplugged
                or any(event["kind"] == "price_override" for event in self._events)
                or attachment and (attachment != charge["attachment"] or self._price_stop_requested
                                   or charge.get("keep_stopped"))
            ):
                raise DispatchRefused("price_charge_handoff_interrupted")
            if phase in ("setting_amps", "restore_amps"):
                value = charge["amps"] if phase == "setting_amps" else charge["restore_amps"]
                await self._dispatch("number", "set_value", source.entity_id, price_charge=True, value=value)
            elif phase in ("manual", "handoff"):
                option = "Manual" if phase == "manual" else charge["baseline"]
                selected = state(self.hass, cfg.get("control_mode_entity"))
                if not selected or option not in (selected.attributes.get("options") or ()):
                    raise DispatchRefused("price_charge_mode_unavailable")
                await self._dispatch("select", "select_option", selected.entity_id, price_charge=True, option=option)
            elif phase == "charging":
                await self._dispatch("enphase_ev", "start_charging", cfg["charger_switch_entity"],
                                     price_charge=True, charging_level=charge["amps"])
            else:
                await self._dispatch("switch", "turn_off", cfg["charger_switch_entity"], price_charge=True)
        except DispatchRefused:
            if reservation is not None:
                self.coordinator.cancel_price_reservation(reservation)
            self.price_charge = previous
            await self.coordinator._save(immediate=True)
            raise

    def _price_manual_settled(self, charge: dict[str, Any]) -> bool:
        """A stop must outlive a potentially delayed Manual mode selection."""
        sent = charge.get("manual_sent")
        if sent is None or self._mode_confirmed("Manual", sent):
            return True
        report = state(self.hass, self.config.get("control_report_entity"))
        received = timestamp(report.state) if report else None
        return bool(received is not None and received >= charge["sent"]
                    and self._mode_confirmed(charge["baseline"]))

    async def _retire_price_charge(self, reason: str, *, notify: bool = False) -> None:
        if self.price_charge:
            await self._forget_price_amps(self.price_charge, reason)
        self.price_charge = None
        self.price_charge_audit = reason
        self.status = reason
        await self.coordinator._save(immediate=True)
        if notify:
            await self._notify_fault(reason)

    async def _forget_price_amps(self, charge: dict[str, Any], reason: str | None = None) -> None:
        original = charge.pop("restore_amps", None)
        charge.pop("restore_since", None)
        charge.pop("restore_sent", None)
        if reason and original is not None:
            self.price_amps_audit = {"reason": reason, "entity_id": charge.get("amps_entity"),
                                     "written_amps": charge.get("amps"), "previous_amps": original}
            await self._notify_fault("price_charge_amps_restore_unconfirmed")

    async def _restore_price_amps(self, charge: dict[str, Any], now: float) -> bool:
        """Set the previous current at most once and give readback a bounded window."""
        original = charge.get("restore_amps")
        if original is None:
            return True
        source = self._price_amps_source()
        readback = finite(source.state) if source and source.entity_id == charge.get("amps_entity") else None
        if charge.get("restore_sent") is not None and readback == original:
            await self._forget_price_amps(charge)
        elif readback is not None and readback not in (charge.get("amps"), original):
            await self._forget_price_amps(charge, "price_charge_amps_changed_externally")
        elif now - charge.setdefault("restore_since", now) >= FEEDBACK_TIMEOUT:
            await self._forget_price_amps(charge, "price_charge_amps_restore_timeout")
        elif charge.get("restore_sent") is None:
            try:
                await self._price_charge_write("restore_amps", now)
            except (ValueError, TimeoutError, HomeAssistantError):
                # Unsupported/unavailable feedback may recover before the deadline.
                # A dispatched but unconfirmed write is never repeated.
                pass
            self.status = "price_charge_waiting_for_amps_restore"
            return False
        else:
            self.status = "price_charge_waiting_for_amps_restore"
            return False
        await self.coordinator._save(immediate=True)
        return True

    async def _arm_price_charge(self, charge: dict[str, Any], source: State, target: int, now: float) -> None:
        charge.setdefault("original_amps", int(float(source.state)))
        charge.update(amps_entity=source.entity_id, amps=target)
        if target != charge["original_amps"]:
            charge["restore_amps"] = charge["original_amps"]
        if self._mode_confirmed("Manual"):
            # An idle Manual outlet may expose the previous session level until
            # it starts. In Manual, Enphase's explicit level cannot fall back.
            await self._price_charge_write("charging", now)
        elif finite(source.state) != target:
            await self._price_charge_write("setting_amps", now)
        else:
            await self._price_charge_write("manual", now)

    async def _finish_price_stop(self, charge: dict[str, Any], attachment: str | None, unplugged: bool, now: float,
                                 *, hold: bool = False) -> None:
        """Restore the prior mode after OFF, or keep the debt while Stop bars Smart."""
        if (attachment or unplugged) and not await self._restore_price_amps(charge, now):
            return
        # A refreshed plug timestamp alone cannot release a parked user Stop to Smart.
        if not unplugged and (attachment is None or self.idle_blocked and self._price_pause_origin == "user"
                              or attachment == charge["attachment"]
                              and (hold or charge.get("keep_stopped") or self._price_stop_requested)):
            if charge["phase"] != "parked":
                charge["phase"] = "parked"
                self.price_charge_audit = self.price_charge_audit or "price_charge_off_baseline_deferred"
                await self.coordinator._save(immediate=True)
            self.status = "price_charge_off_baseline_deferred"
        elif charge["baseline"] == "Manual" or self._mode_confirmed(charge["baseline"]):
            await self._retire_price_charge("price_charge_stopped")
        else:
            if attachment and attachment != charge["attachment"]:
                # The outlet is confirmed off. Restore the mode on the pinned
                # charger now that the previous Stop no longer owns this cable.
                charge.update(attachment=attachment, keep_stopped=False)
                self._price_stop_requested = False
            await self._price_charge_write("handoff", now)

    def _price_return_safe(self, charge: dict[str, Any], unplugged: bool, power: dict[str, Any]) -> bool:
        """Mode cleanup after unsolicited power may never touch a connected car."""
        plug = state(self.hass, self.config.get("plug_entity"))
        return bool(self.enabled and unplugged and plug and charge["baseline"] == "Smart"
                    and charge.get("manual_sent") and plug.last_changed.timestamp() >= charge["manual_sent"]
                    and power["independent"] and self._price_charger_stopped(power)
                    and power["received_at"] >= plug.last_changed.timestamp()
                    and not any(not s.terminal for s in self.coordinator.sessions.values()))

    def _surge_retry_ready(self, charge: dict[str, Any], source: State | None, now: float,
                           power: dict[str, Any]) -> bool:
        """Only one later capped Start after a short, independently confirmed transient."""
        charging = self._price_charger_entity("binary_sensor", "charging")
        return bool(now >= charge["retry_after"] and not charge.get("retry_used")
                    and not charge.get("keep_stopped") and "restore_amps" not in charge
                    and "surge_at" not in charge and source and source.entity_id == charge.get("amps_entity")
                    and finite(source.state) == charge.get("original_amps")
                    and charging and charging.state == "off" and self._mode_confirmed("Manual")
                    and power["independent"] and self._price_charger_stopped(power)
                    and power["received_at"] >= charge["sent"])

    def _price_takeover_confirmed(self, charge: dict[str, Any], now: float) -> bool:
        """A Smart preference alone cannot release an owned Manual price stop."""
        cfg = self.config
        report = state(self.hass, cfg.get("control_report_entity"))
        reported_at = timestamp(report.state) if report else None
        if reported_at is None or reported_at < charge["started"]:
            return False
        if self._mode_confirmed("Green"):
            return True
        # Cached Smart can be a valid baseline for our own handoff. It is
        # insufficient evidence of an unsolicited change after a Manual write.
        if (reported_at < charge.get("manual_sent", charge["started"])
                or not -MAX_CLOCK_SKEW <= now - reported_at <= MAX_EVSE_AGE):
            return False
        feedback = state(self.hass, cfg.get("control_feedback_entity"))
        return bool(feedback and feedback.attributes.get("effective_mode") == "SMART_CHARGING"
                    and self._mode_confirmed("Smart"))

    async def _price_charge_step(self, result: dict[str, Any], now: float, *, releasing: bool = False) -> bool:
        """Run cable-only automatic charging under separate ownership from vehicle requests."""
        charge, cfg = self.price_charge, self.config
        attachment, unplugged = self._physical_attachment()
        policy = result.get("rolling_price_policy", {})
        if (policy.get("enabled") or charge) and unplugged:
            if (self.enabled and not (self.owned_manual or self.pending or self.ai_stop_latched)
                    and not any(not request.terminal for request in self.coordinator.sessions.values())):
                self._stop_requested = False
                self._price_stop_requested = False
            if self.idle_blocked:
                self._clear_idle_pause()
                await self.coordinator._save(immediate=True)
        source = self._price_amps_source() if policy.get("enabled") else None
        ceiling = charge.get("original_amps") if charge else None
        target = self._price_amps_target(policy.get("requested_amps", 0), source, ceiling)
        desired = bool(not releasing and attachment and now < policy.get("quarter_end", 0)
                       and self._price_charge_allowed(target is not None))
        if charge is None and not desired:
            if attachment and self._price_charge_allowed(policy.get("eligible", False)):
                self.price_charge_audit = "price_charge_amps_unavailable"
            return False
        power = physical_power(self.hass, cfg, now)
        stopped = self._price_charger_stopped(power)
        if charge is None:
            charging = self._price_charger_entity("binary_sensor", "charging")
            if not charging or charging.state != "off":
                self.price_charge_audit = "price_charge_waiting_for_enphase_idle"
                return False
            baseline = next((mode for mode in ("Manual", "Smart", "Green") if self._mode_confirmed(mode)), None)
            if not stopped or not baseline or now < self._price_start_retry_at:
                # Do not adopt another controller's existing charging session.
                return False
            charge = self.price_charge = {"attachment": attachment, "baseline": baseline,
                                          "binding": self._price_charge_binding(cfg),
                                          "phase": "parked", "sent": now, "started": now,
                                          "original_amps": int(float(source.state))}
            self.price_charge_audit = None
            try:
                await self._arm_price_charge(charge, source, target, now)
            except DispatchRefused as exc:
                self.price_charge = None
                self._price_start_retry_at = now + FEEDBACK_TIMEOUT
                await self.coordinator._save(immediate=True)
                self.price_charge_audit = self.status = str(exc)
                if self.status == "price_charge_service_contract_unavailable":
                    await self._notify_fault(self.status)
                return True
            except (ValueError, TimeoutError, HomeAssistantError):
                self.status = "price_charge_start_unconfirmed"
                return True
            self.status = "price_charge_start_requested"
            return True
        if self.foreign_reason():
            self.block_idle_for_connection()
            await self._retire_price_charge("price_charge_foreign_controller_handoff", notify=True)
            return False
        if self.owned_manual or self.pending or self.green_hold:
            await self._retire_price_charge("price_charge_superseded_by_charger_owner", notify=True)
            return False
        if charge["binding"] != self._price_charge_binding(cfg):
            self.block_idle_for_connection()
            await self._retire_price_charge("price_charge_cleanup_binding_changed", notify=True)
            return False
        if charge.get("return_only") and charge["phase"] == "parked":
            self.status = UNSOLICITED_RESTART
            if (result.get("active_vehicle") or releasing or self._mode_confirmed("Smart")
                    or self._mode_confirmed("Green") or attachment and attachment != charge["attachment"]):
                await self._retire_price_charge(RELEASED_RESTART if self._price_pause_origin == "restart"
                                                else "price_charge_unplug_cleanup_relinquished")
                return False
            if self._price_return_safe(charge, unplugged, power):
                try:
                    await self._price_charge_write("handoff", now)
                except (ValueError, TimeoutError, HomeAssistantError):
                    self.status = "price_charge_handoff_unconfirmed"
            return True
        if result.get("active_vehicle") or releasing:
            if "cleanup_since" not in charge:
                charge["cleanup_since"] = now
                await self.coordinator._save(immediate=True)
            elif now - charge["cleanup_since"] >= FEEDBACK_TIMEOUT:
                await self._retire_price_charge("price_charge_cleanup_unconfirmed", notify=True)
                return False
        hours = finite(cfg.get("maximum_manual_hours"))
        seconds = hours * 3600 if hours is not None and 1 <= hours <= 48 else MAX_MANUAL_SECONDS
        if not policy.get("eligible") and not charge.get("price_pause_seen"):
            charge["price_pause_seen"] = True
            await self.coordinator._save(immediate=True)
        if desired and not charge.get("price_pause_seen") and now - charge["started"] >= seconds:
            self.block_idle_for_connection()
            desired = False
            self.price_charge_audit = "price_charge_manual_time_cap"
            await self._notify_fault(self.price_charge_audit)
        phase = charge["phase"]
        elapsed = now - charge["sent"]
        hold = (self.enabled and not releasing and not result.get("active_vehicle")
                and policy.get("enabled") and not charge.get("yield_amps_override"))
        if (phase in ("charging", "stopping", "parked") and not charge.get("keep_stopped")
                and not self._price_stop_requested and self._price_takeover_confirmed(charge, now)):
            self.block_idle_for_connection()
            await self._retire_price_charge("price_charge_external_mode_confirmed")
            return False
        try:
            if phase == "handoff":
                if self._mode_confirmed(charge["baseline"], charge["sent"]):
                    if ((self._price_stop_requested or charge.get("keep_stopped")) and not unplugged
                            and (attachment is None or attachment == charge["attachment"])):
                        charge.pop("manual_sent", None)  # The handoff readback settled the mode write.
                        await self._price_charge_write("stopping", now)
                    else:
                        await self._retire_price_charge("price_charge_baseline_restored")
                else:
                    self.status = "price_charge_handoff_unconfirmed"
                    if elapsed >= FEEDBACK_TIMEOUT:
                        await self._notify_fault(self.status)
                return True
            if phase == "stopping":
                if "surge_at" in charge:
                    if (stopped and power["independent"] and power["received_at"] >= charge["surge_at"]
                            and power["received_at"] - charge["surge_at"] <= SURGE_START_SECONDS):
                        charge.pop("surge_at")
                        await self.coordinator._save(immediate=True)
                    elif (now - charge["surge_at"] >= SURGE_START_SECONDS or not power["independent"]
                          or power["positive"] and power["received_at"] >= charge["surge_at"] + SURGE_PERSISTENCE_SECONDS):
                        charge.pop("surge_at")
                        self.block_idle_for_connection(price_stop=True)
                        await self.coordinator._save(immediate=True)
                if stopped and self._price_manual_settled(charge) and (unplugged or power["received_at"] >= charge["sent"] - 2):
                    await self._finish_price_stop(charge, attachment, unplugged, now, hold=hold)
                else:
                    self.status = "price_charge_stop_unconfirmed"
                    if elapsed >= FEEDBACK_TIMEOUT:
                        await self._notify_fault(self.status)
                        await self._price_charge_write("stopping", now)
                return True
            if phase == "parked":
                if stopped or unplugged and not power["positive"]:
                    if desired and attachment == charge["attachment"]:
                        if "retry_after" in charge:
                            if not self._surge_retry_ready(charge, source, now, power):
                                self.status = "price_charge_waiting_after_startup_peak"
                                return True
                            charge.pop("retry_after")
                            charge["retry_used"] = True
                            self.price_charge_audit = "price_charge_retry_after_startup_peak"
                        if "restore_amps" not in charge:
                            if charge.pop("price_pause_seen", False):
                                charge["started"] = now
                            await self._arm_price_charge(charge, source, target, now)
                        else:
                            await self._finish_price_stop(charge, attachment, unplugged, now, hold=hold)
                    elif (result.get("active_vehicle") and attachment == charge["attachment"]
                          and charge.get("keep_stopped") and "restore_amps" not in charge):
                        await self._retire_price_charge("price_charge_handoff_to_departure_request")
                        return False
                    else:
                        await self._finish_price_stop(charge, attachment, unplugged, now, hold=hold)
                elif power["positive"]:
                    ordinary_pause = (not self.idle_blocked and not self._green_interrupt
                                      and not charge.get("keep_stopped") and attachment == charge["attachment"]
                                      and not self._price_stop_requested and not self._events)
                    self.block_idle_for_connection()
                    reason = UNSOLICITED_RESTART
                    feedback = state(self.hass, cfg.get("control_feedback_entity"))
                    _LOGGER.warning("Power resumed %.0fs after stop command (%.2f kW, price controller parked, "
                                    "ordinary pause=%s, preferred=%s, effective=%s, independent=%s)",
                                    now - charge["sent"], power["kw"], ordinary_pause,
                                    feedback and feedback.attributes.get("preferred_mode"),
                                    feedback and feedback.attributes.get("effective_mode"), power["independent"])
                    if (charge["baseline"] == "Smart" and charge.get("manual_sent")
                            and self._mode_confirmed("Manual") and not charge.get("yield_amps_override")):
                        if ordinary_pause and power["independent"] and self._parked_resume_ready():
                            self._price_pause_origin = "restart"
                            self._restart_observed_at = power["received_at"]
                        # Keep only the obligation to restore Smart on physical
                        # unplug. Do not stop or adopt the uncommanded session.
                        charge["return_only"] = True
                        self.status = reason
                        self.price_charge_audit = reason
                        await self.coordinator._save(immediate=True)
                        await self._notify_fault(reason)
                    else:
                        await self._retire_price_charge(reason, notify=True)
                return True
            if (not desired or attachment != charge["attachment"] or charge.get("amps") != target
                    or charge.get("amps_entity") != source.entity_id):
                await self._price_charge_write("stopping", now)
                self.status = "price_charge_stop_requested"
            elif self._price_amps_exceeded(target, power):
                # Hardware may energize on Manual before the capped start call.
                if (phase in {"manual", "charging"} and not charge.get("retry_used")
                        and 0 <= now - charge["sent"] <= SURGE_START_SECONDS and power["received_at"] >= charge["sent"]
                        and target < charge.get("original_amps", 0)):
                    charge.update(surge_at=now, retry_after=max(now + SURGE_COOLDOWN_SECONDS, policy["quarter_end"]))
                else:
                    self.block_idle_for_connection(price_stop=True)
                self.price_charge_audit = "price_charge_amps_exceeded"
                await self._price_charge_write("stopping", now)
                await self._notify_fault(self.price_charge_audit)
            elif phase == "setting_amps":
                if stopped and finite(source.state) == target:
                    next_phase = "charging" if self._mode_confirmed("Manual") else "manual"
                    await self._price_charge_write(next_phase, now)
                elif not stopped or elapsed >= FEEDBACK_TIMEOUT:
                    self.block_idle_for_connection(price_stop=True)
                    await self._price_charge_write("stopping", now)
                self.status = "price_charge_waiting_for_amps"
            elif phase == "manual":
                if self._mode_confirmed("Manual", charge["sent"]):
                    if stopped:
                        await self._price_charge_write("charging", now)
                    elif power["positive"]:
                        charge["phase"] = "charging"  # Mode selection itself started the outlet.
                        await self.coordinator._save(immediate=True)
                elif elapsed >= FEEDBACK_TIMEOUT:
                    self.block_idle_for_connection()
                    await self._price_charge_write("stopping", now)
                self.status = "price_charge_waiting_for_manual"
            else:
                self.status = "price_charging" if power["positive"] else "price_charge_waiting_for_vehicle"
                # The number can still display the previous setpoint. Expose
                # that uncertainty separately from proof of physical overdraw.
                mismatch = "price_charge_amps_readback_unconfirmed"
                if power["positive"] and finite(source.state) > target:
                    self.price_charge_audit = mismatch
                elif self.price_charge_audit == mismatch:
                    self.price_charge_audit = None
        except DispatchRefused as exc:
            self.status = str(exc)
            if self.status == "price_charge_service_contract_unavailable":
                self.block_idle_for_connection(price_stop=True)
                self.price_charge_audit = self.status
                await self.coordinator._save(immediate=True)
                await self._notify_fault(self.status)
        except (ValueError, TimeoutError, HomeAssistantError):
            self.status = "price_charge_actuator_unconfirmed"
        return True

    async def _economic_green_step(self, result: dict[str, Any], now: float, *, releasing: bool = False) -> bool:
        """Manage a proven own OFF and its durable baseline-Green cleanup debt.

        OFF must have been ours (pre-state ON, dispatched OFF, confirmed readback).
        A real unplug ends the request, not the charger's cleanup obligation. That
        obligation may restore only Green on the same pinned charger, never Manual.
        Explicit Stop/foreign control supersedes it and leaves an audited handoff.
        """
        active = result.get("active_vehicle")
        row = result.get("vehicles",{}).get(active,{}) if active else {}
        owned = bool(active and self.owns(active) and row.get("eligible_for_boost"))
        desired = bool(self.config.get("enphase_profile") != AI_OPTIMISATION and not releasing and not self.fault and self.enabled and self.config.get("economic_enabled") and not self.idle_blocked and
                       (owned and row.get("would_control_mode") == "Pause" or not active and result.get("economic_policy",{}).get("pause")))
        hold = self.green_hold
        if hold and (self.foreign_reason() or self._external_mode or self.idle_blocked or self._green_interrupt):
            reason = hold.get("retire_reason") or "green_pause_transferred_to_foreign_controller"
            await self._retire_green_pause(reason,notify=True)
            return False
        if self.owned_manual:
            return False
        if owned and row.get("would_control_mode") == "Manual" and hold:
            await self._retire_green_pause("pause_transferred_to_explicit_owned_manual")
            return False  # The Start-bound Manual executor now owes the cleanup.
        if hold and hold["connection_id"] != self._connection_id():
            hold.update(release_required=True,release_reason="charger_token_changed")
        if hold and hold.get("release_required"):
            desired = False
        if hold and hold.get("stage") in {"resume_mode","resume_switch"}:
            desired = False  # Finish the one owned cleanup before considering another pause.
        if not desired and hold is None:
            return False
        if hold and hold["binding"] != {k:self.config.get(k) for k in BINDING_KEYS}:
            self.status = "economic_pause_binding_changed_cleanup_retained"
            await self._notify_fault(self.status)
            return True
        if self.interlock(check_grant=False) or self.foreign_reason():
            self.status = "economic_pause_waiting_controller_sources"
            return True
        plug = state(self.hass,self.config.get("plug_entity"))
        if not plug or plug.state != "on" or not self._connection_id():
            self.status = "own_green_cleanup_waiting_attachment" if hold else "economic_pause_waiting_attachment"
            return True
        switch = state(self.hass,self.config.get("charger_switch_entity"))
        try:
            if hold is None:
                # The switch is actual charging, not an enable-permission flag.
                # An already OFF car/app must never be adopted and turned ON later.
                before_power = result.get("physical",{})
                if not switch or switch.state != "on" or not before_power.get("fresh") or not before_power.get("positive") or not self._mode_confirmed("Green"):
                    self.status = "economic_pause_no_running_green_to_own"
                    return False
                hold = {"connection_id":self._connection_id(),"binding":{k:self.config.get(k) for k in BINDING_KEYS},
                        "stage":"pausing","sent":now,"attempts":1,"last_attempt":now,
                        "pre_pause_on":True,"pre_pause_power_kw":before_power.get("kw"),"pre_pause_power_at":before_power.get("received_at"),
                        "off_dispatched":False,"off_confirmed":False,"release_required":False}
                self.green_hold = hold
                await self.coordinator._save(immediate=True)
                if self.green_hold is not hold or self._green_interrupt:
                    return True
                await self._call("switch","turn_off",self.config["charger_switch_entity"])
                self.status = "economic_green_pause_requested"
                return True
            physical = result.get("physical",{})
            post_off = bool(hold.get("off_dispatched") and switch and switch.state == "off" and switch.last_reported.timestamp() >= hold["sent"]-2
                            and physical.get("fresh") and not physical.get("positive") and physical.get("received_at",0) >= hold["sent"]-2)
            if not hold["off_confirmed"] and post_off:
                hold.update(off_confirmed=True,stage="paused")
                await self.coordinator._save(immediate=True)
                if self.green_hold is not hold or self._green_interrupt:
                    return True
            if desired:
                if hold["off_confirmed"]:
                    if switch and switch.state == "on":
                        self.idle_blocked = True
                        await self._retire_green_pause("economic_pause_unexpected_on_preserved",notify=True)
                    else:
                        self.status = "economic_green_paused"
                else:
                    self.status = "economic_green_pause_unconfirmed"
                    if now-hold.get("last_attempt",hold["sent"]) >= 30 and hold.get("attempts",1)<3:
                        hold["last_attempt"],hold["attempts"] = now,hold.get("attempts",1)+1
                        await self.coordinator._save(immediate=True)
                        if self.green_hold is hold and not self._green_interrupt:
                            await self._call("switch","turn_off",self.config["charger_switch_entity"])
                return True
            if switch and switch.state == "on" and self._mode_confirmed("Green"):
                await self._retire_green_pause("green_baseline_restored_readback")
                return True  # No positive write is needed if baseline is already back.
            if not hold["off_confirmed"]:
                self.status = "own_green_cleanup_off_not_confirmed"
                if now-hold["sent"] > FEEDBACK_TIMEOUT:
                    await self._notify_fault(self.status)
                return True  # Preserve the debt; never adopt an unproven OFF.
            if hold["stage"] not in {"resume_mode","resume_switch"}:
                hold.update(stage="resume_mode",sent=now)
                await self.coordinator._save(immediate=True)
                if self.green_hold is not hold or self._green_interrupt:
                    return True
                await self._call("select","select_option",self.config["control_mode_entity"],option="Green")
                self.status = "economic_green_resume_mode"
                return True
            if hold["stage"] == "resume_mode":
                if not self._mode_confirmed("Green",hold["sent"]):
                    self.status = "economic_green_resume_waiting_feedback"
                    return True
                hold.update(stage="resume_switch",sent=now)
                await self.coordinator._save(immediate=True)
                if self.green_hold is not hold or self._green_interrupt:
                    return True
                await self._call("switch","turn_on",self.config["charger_switch_entity"])
                self.status = "economic_green_resume_requested"
                return True
            if switch and switch.state == "on" and self._mode_confirmed("Green"):
                await self._retire_green_pause("economic_green_resumed_confirmed")
            else:
                self.status = "economic_green_resume_unconfirmed"
                if now-hold["sent"] > FEEDBACK_TIMEOUT:
                    await self._notify_fault(self.status)
            return True
        except (ValueError,TimeoutError,HomeAssistantError) as exc:
            self.status = f"own_green_cleanup_retained:{type(exc).__name__}"
            await self.coordinator._save(immediate=True)
            return True

    def _assess_caps(self, result: dict[str,Any], now: float) -> None:
        """Bound unmetered exposure without inventing delivered-energy credit.

        A missing vehicle update is irrelevant to this guard. When the meter is
        missing, maximum possible Manual energy advances a separate safety bound.
        The real goal ledger remains unchanged until actual measurements return.
        """
        if not self.grant or not self.owns(self.grant["vehicle_id"],terminal=True):
            return
        if self.fault == "invalid_stored_exposure_bound":
            return  # Retain valid limit/negative cleanup obligations, never repair authority silently.
        if self._ai_grant and (self.grant.get("ai_detached") or self._external_mode or self.fault in OWNERSHIP_LOST or self.foreign_reason()):
            return
        grant = self.grant
        request = self.coordinator.sessions.get(grant["vehicle_id"])
        if request is None:
            return
        ai_accounting = self._ai_grant and self._same_attachment() and (self.enabled or self.owned_manual or bool(self.pending))
        if not self.owned_manual and request.terminal and self.fault != "unmetered_energy_exposure_cap":
            return  # Idle terminal grants must not churn the persistent store.
        origin = request.origin_meter if request.origin_meter is not None else request.anchor_meter
        meter = finite(result.get("meter_kwh"))
        last_meter = meter if ai_accounting and meter is not None else request.last_meter
        used = max(0,last_meter-origin) if last_meter is not None and origin is not None else 0.0
        configured_rate = finite(self.config.get("power_kw"))
        # The planning rate may be lower than what autonomous Smart can draw.
        rate = (configured_rate if not ai_accounting and configured_rate is not None
                and 1 <= configured_rate <= MAX_CHARGER_POWER_KW else MAX_CHARGER_POWER_KW)
        previous = finite(grant.get("cap_checked_at"))
        exposure = finite(grant.get("unmetered_exposure_kwh")) or 0.0
        potentially_charging = self.owned_manual or ai_accounting and not grant.get("ai_stop_confirmed")
        if meter is not None:
            reported = finite(result.get("meter_observed_at")) or now
            since = max(reported, request.started_at if ai_accounting else finite(grant.get("manual_since")) or now)
            exposure = rate*max(0,now-since)/3600 if potentially_charging else 0.0
            grant["last_known_used_kwh"] = used
            if (self.fault == "unmetered_energy_exposure_cap" and reported > grant.get("exposure_fault_report_at",0)
                    and used + rate*600/3600 < grant["max_kwh"]):
                self.fault = None  # Recovered real accounting automatically reassesses the same request.
        elif potentially_charging:
            exposure += rate*max(0,now-(previous if previous is not None else now))/3600
        if potentially_charging or exposure or grant.get("unmetered_exposure_kwh"):
            grant["unmetered_exposure_kwh"],grant["cap_checked_at"] = exposure,now
        bounded_used = max(used,(finite(grant.get("last_known_used_kwh")) or used)+exposure)
        seconds = grant.get("manual_seconds",0)+max(0,now-grant["manual_since"]) if grant.get("manual_since") is not None else grant.get("manual_seconds",0)
        hours = finite(self.config.get("maximum_manual_hours",MAX_MANUAL_SECONDS/3600))
        maximum = hours*3600 if hours is not None and 1 <= hours <= 48 else MAX_MANUAL_SECONDS
        if not request.terminal or self.owned_manual or self.pending:
            if used >= grant["max_kwh"] or seconds >= maximum:
                self.fault = "command_energy_or_manual_time_cap"
            elif bounded_used >= grant["max_kwh"]:
                if self.fault != "unmetered_energy_exposure_cap":
                    grant["exposure_fault_report_at"] = finite(result.get("meter_observed_at")) or now
                self.fault = "unmetered_energy_exposure_cap"

    async def _enforce_ai_stop(self, request: Any, now: float) -> bool:
        """Keep a deliberate Stop or hard limit effective during Slim as well."""
        if not (self._ai_grant and not self.grant.get("ai_detached") and request and self.owns(request.vehicle_id, terminal=True)):
            return False
        if self.fault in OWNERSHIP_LOST:
            return False  # Physical authority was relinquished before a possible HA restart.
        cap_fault = self.fault in {"command_energy_or_manual_time_cap", "unmetered_energy_exposure_cap"}
        unsafe_meter_or_identity = self.enabled and (request.meter_fault or request.identity_gap)
        if (cap_fault or unsafe_meter_or_identity or self.enabled and request.terminal) and not self.grant.get("ai_stop_latched"):
            self.latch_ai_stop()
            if not request.terminal:
                request.stop(self.fault if cap_fault else request.reason)
            await self.coordinator._save(immediate=True)
        if not self.grant.get("ai_stop_latched"):
            return False
        if not self._same_attachment():
            current = self._connection_id()
            if current is not None and current != self.grant["connection_id"]:
                return False
            self.status = "waiting_connection_to_confirm_ai_stop"
            if self._connection_unknown_since is None:
                self._connection_unknown_since = now
                await self.coordinator._save(immediate=True)
            elif now - self._connection_unknown_since >= FEEDBACK_TIMEOUT:
                await self._notify_fault(self.status)
            return True
        self._connection_unknown_since = None
        try:
            await self._yield_ai(now, smart=False)
            if self.limit and self.grant.get("ai_stop_confirmed") and self.pending is None:
                await self.restore_limit()
        except (ValueError, TimeoutError, HomeAssistantError):
            self.status = "owned_stop_unconfirmed"
        if self.pending and now - self.pending["sent"] > FEEDBACK_TIMEOUT:
            self.status = "owned_stop_unconfirmed"
            await self._notify_fault(self.status)
        elif cap_fault:
            await self._notify_fault()
        return True

    async def step(self, result: dict[str, Any], now: float) -> None:
        """Execute the current request, never a captured old timer payload."""
        await self.drain_events()
        await self._restore_dormant_limits()
        if self.fault in {"invalid_stored_green_pause", "invalid_stored_unplug_restore"}:
            await self._notify_fault()
        if self.price_charge_audit == "price_charge_invalid_stored_authority":
            await self._notify_fault(self.price_charge_audit)
        self._assess_caps(result,now)
        request = self.coordinator.sessions.get(self.grant["vehicle_id"]) if self.grant else None
        if self.limit and not self.owned_manual and self.pending is None and (not self.enabled or request is None or request.terminal or self.fault):
            try:
                await self.restore_limit()
            except (ValueError, TimeoutError, HomeAssistantError):
                self.status = "waiting_limit_restore_readback"
        if not (self.price_charge or self.green_hold) and await self._restore_unplugged_smart(now):
            self.schedule(result, now)
            return
        if not self.price_charge and await self._economic_green_step(result,now):
            self.schedule(result,now)
            return
        if self.price_charge or result.get("rolling_price_policy", {}).get("enabled"):
            if now >= result.get("rolling_price_policy", {}).get("quarter_end", float("inf")):
                result["rolling_price_policy"] = self.coordinator.rolling_policy(now)
            self.schedule(result, now)
            if await self._price_charge_step(result, now):
                return
        if self.config.get("charger_fault_recovery") and self.grant and self.owns(self.grant["vehicle_id"]):
            gateway = state(self.hass,self.config.get("charger_connectivity_entity"))
            missing = bool(self.config.get("charger_connectivity_entity") and (not gateway or gateway.state != "on"))
            missing |= not self._charger_mode_input(state(self.hass,self.config.get("control_mode_entity")))
            missing |= any((s := state(self.hass,self.config.get(key))) is None or s.state in {"unknown","unavailable"} for key in ("control_feedback_entity","control_report_entity"))
            if missing and not self._stop_requested and not self.fault and not self.grant.get("ai_stop_latched"):
                if not self._charger_outage:
                    self._charger_outage = True
                    await self.coordinator._save(immediate=True)
                self.status = "charger_gateway_recovery_waiting"
                return
            if self._charger_outage and not missing:
                self._charger_outage = False
                self._restored = True
                if self.pending and self.pending.get("kind") == "manual" and "mode_ack_at" not in self.pending:
                    self.pending = None
                await self.coordinator._save(immediate=True)
        if not self.enabled and not self.owned_manual and not self.limit and not (
            self._ai_grant and (self.pending or self.grant.get("ai_stop_latched"))
        ):
            self.status = "disabled"
            return
        if self.grant and (self._external_mode or self.foreign_reason()):
            before = self.as_dict()
            self.fault = "foreign_controller_requires_new_start" if not self._external_mode else "external_mode_command_requires_new_start"
            self.status = self.fault
            self.owned_manual, self.pending = False, None
            if self.foreign_reason():
                item = self.limit
                self._retire_limit("foreign_controller_owner")
                if item:
                    await self._notify_limit(item, "foreign_controller_owner")
            elif self.limit:
                try:
                    await self.restore_limit()  # External mode owns charger, not the Tesla number.
                except (ValueError, TimeoutError, HomeAssistantError):
                    self.status = "waiting_limit_restore_readback"
            if self.as_dict() != before:
                await self.coordinator._save(immediate=True)
            await self._notify_fault()
            return
        if await self._enforce_ai_stop(request, now):
            self.schedule(result, now)
            return
        if not self.enabled and not self.owned_manual and not self.limit and not (self._ai_grant and self.pending):
            self.status = "disabled"
            return
        if reason := self.interlock():
            self.status = reason
            if self.owned_manual or self._ai_grant and self.pending:
                request = self.coordinator.sessions.get(self.grant["vehicle_id"])
                if reason in TRANSIENT_INTERLOCKS and self.fault is None and not self._stop_requested and not self._cleanup_required and request and not request.terminal:
                    if self._interlock_since is None:
                        self._interlock_since = now
                        await self.coordinator._save(immediate=True)
                    if now - self._interlock_since < FEEDBACK_TIMEOUT:
                        return  # Block positive writes immediately, tolerate a short telemetry gap.
                before = self.as_dict()
                if self.fault is None:
                    self.fault = self._interlock_fault = reason
                self._cleanup_required = True
                if self.as_dict() != before:
                    await self.coordinator._save(immediate=True)
                try:
                    await self._green(now)  # Pinned negative targets, never changed config.
                except (ValueError, TimeoutError, HomeAssistantError):
                    self.status = "owned_stop_unconfirmed"
                await self._notify_fault()
                if self.status != "owned_stop_unconfirmed":
                    self.status = reason
            elif self.limit:
                try:
                    await self.restore_limit()
                except (ValueError, TimeoutError, HomeAssistantError):
                    self.status = "waiting_limit_restore_readback"
            return
        self._interlock_since = None
        if self._interlock_fault and not self.owned_manual and not self.limit and not self.pending:
            if self.fault == self._interlock_fault:
                self.fault = None
            self._interlock_fault = None
            await self.coordinator._save(immediate=True)
        if not self.grant:
            self.status = "enabled_no_request"
            self.schedule(result, now)
            return
        vehicle_id = self.grant["vehicle_id"]
        request = self.coordinator.sessions.get(vehicle_id)
        if not self.owns(vehicle_id, terminal=True):
            self.status = "attachment_or_command_replaced"
            if self.owned_manual or self.pending or self.limit:
                before = self.as_dict()
                self.fault = "stored_command_missing_or_replaced"
                self._cleanup_required = True
                try:
                    await self._green(now)
                    if not self.owned_manual:
                        await self.restore_limit()
                        self._cleanup_required = False
                except (ValueError, TimeoutError, HomeAssistantError):
                    self.status = "owned_stop_unconfirmed"
                if self.as_dict() != before:
                    await self.coordinator._save(immediate=True)
                await self._notify_fault()
            return
        if self._connection_id() is not None:
            self._connection_unknown_since = None
        if request and not request.terminal and request.connection_gap_since is not None:
            # Keep the logical request, but do not carry its Manual intent onto
            # an attachment that became unobservable. Return owned Manual to
            # baseline while same-vehicle evidence recovers automatically.
            if self.owned_manual or self._ai_grant and self.pending:
                try:
                    await self._green(now)
                except (ValueError,TimeoutError,HomeAssistantError):
                    self.status = "owned_stop_unconfirmed"
                    return
            self.status = "attachment_recovery_waiting_vehicle_evidence_request_preserved"
            return
        if not self._same_attachment():
            current = self._connection_id()
            if self._ai_grant and current == self.grant["connection_id"]:
                current = None  # Token is cached but plug state is uncertain.
            if not current:
                self.status = "waiting_connection_identity"
                if request.terminal and not self.owned_manual and not self.pending and not self.limit:
                    return
                before = self.as_dict()
                if self._connection_unknown_since is None:
                    self._connection_unknown_since = now
                if request.terminal or self.fault or self._cleanup_required or now - self._connection_unknown_since >= FEEDBACK_TIMEOUT:
                    self._cleanup_required = True
                    try:
                        await self._green(now)
                        if not self.owned_manual:
                            await self.restore_limit()
                            self._cleanup_required = False
                        if self.pending and now - self.pending["sent"] > FEEDBACK_TIMEOUT:
                            self.fault = "actuator_feedback_timeout"
                    except (ValueError, TimeoutError, HomeAssistantError):
                        self.fault = "owned_stop_unconfirmed"
                    if self.as_dict() != before:
                        await self.coordinator._save(immediate=True)
                    await self._notify_fault()
                return
            self._connection_unknown_since = None
            if request and not request.terminal:
                request.stop("connection_replaced")
            # The enabled charger manager returns its own lingering Manual to
            # baseline. No other request may exist; a new explicit Start cannot
            # adopt this old grant or its cleanup timer.
            if any(not s.terminal and s is not request for s in self.coordinator.sessions.values()):
                self.status = "new_request_owns_charger"
                return
            self._cleanup_connection = current
        row = result.get("vehicles", {}).get(vehicle_id, {})
        native_generation = state(self.hass, self.config.get("generation_entity"))
        saved_generation = self.grant.get("legacy_generation")
        if request and not request.terminal and saved_generation is not None and native_generation and native_generation.state not in {"unknown", "unavailable", saved_generation}:
            request.stop("external_native_generation_changed")
            self._stop_requested = True
            await self.coordinator._save(immediate=True)
        was_restored = self._restored
        self._restored = False
        recovery_boost = bool(self.enabled and not self._stop_requested and not self.fault and request and not request.terminal and row.get("eligible_for_boost") and row.get("would_control_mode") == "Manual")
        recovery = was_restored and self.pending is None or bool(self.pending and self.pending.get("recovery"))
        if (recovery_boost and recovery and self.owned_manual and not self._cleanup_required
                and not (self.limit and self.limit.get("restore_pending"))
                and (self.pending is None or self.pending.get("kind") == "manual")
                and self._running_manual_readback(now)):
            # The same owned request is already physically charging. A cloud
            # report predating HA startup must not cause a redundant Manual
            # write followed by a false acknowledgment timeout.
            self.pending = None
            self.grant["start_watch_since"] = now
            if self.grant.get("manual_since") is None:
                self.grant["manual_since"] = now
            was_restored = False
            await self.coordinator._save(immediate=True)
            _LOGGER.info("Restored owned Manual without a new actuator write; awaiting next independent power observation (generation %s)", self.grant["generation"])
        feedback_anchor = self.pending.get("mode_ack_at", self.pending.get("sent")) if self.pending else None
        if self.pending and self.pending["kind"] == "manual" and self._start_restored_at:
            feedback_anchor = max(feedback_anchor, self._start_restored_at)
        feedback_window = FEEDBACK_TIMEOUT + (START_SETTLE_SECONDS if self.pending and "mode_ack_at" in self.pending else 0)
        manual_confirmed = (
            self.pending and self.pending["kind"] == "manual" and "mode_ack_at" in self.pending
            and (self._mode_confirmed("Manual", self.pending["sent"]) or self._running_manual_readback(now))
        )
        if self.pending and not manual_confirmed and not self._interlock_fault and (finite(feedback_anchor) is None or now - feedback_anchor > feedback_window):
            if (self.pending["kind"] == "stop" and self.fault is None and self.owned_manual
                    and self.enabled and not self._cleanup_required and not self._stop_requested
                    and self.owns(vehicle_id) and self._same_attachment()):
                self.pending["late_stop_generation"] = request.generation
            self.fault = "actuator_feedback_timeout"
            if self._late_stop_confirmed(request, now):
                self.fault = None
                self._notified_fault = None
                # Consume the pending stop through the normal handoff below.
                await self.coordinator._save(immediate=True)
        await self._reconcile_completed_cleanup(now)
        if self.fault:
            self.status = self.fault
            # No positive retry; a pending stop can still gain confirmation.
            waiting_stop = (self.pending and self.pending.get("late_stop_generation") == request.generation
                            and not self._stop_requested and not self._cleanup_required and self.owns(vehicle_id))
            if waiting_stop:
                # Do not consume a weak OFF before the independent reading arrives.
                if not self._price_charger_stopped(physical_power(self.hass, self.config, now)):
                    try:
                        await self._retry_negative("switch", "turn_off", self.config["charger_switch_entity"], now)
                    except (ValueError, TimeoutError, HomeAssistantError):
                        self.status = "owned_stop_unconfirmed"
            elif self.owned_manual or self._ai_grant and self.pending:
                try:
                    await self._green(now)
                except (ValueError, TimeoutError, HomeAssistantError):
                    self.status = "owned_stop_unconfirmed"
            elif self.limit:
                await self.restore_limit()
            await self._notify_fault()
            return
        if self._cleanup_required:
            try:
                await self._green(now)
            except (ValueError, TimeoutError, HomeAssistantError):
                self.status = "owned_stop_unconfirmed"
            if not self.owned_manual:
                self._cleanup_required = False
                self._stop_requested = False
                await self.coordinator._save(immediate=True)
            return
        if self.limit and self.limit.get("restore_pending"):
            await self.restore_limit()
            if self.limit:
                return
        boost = bool(self.enabled and not self._stop_requested and not self.fault and request and not request.terminal and row.get("eligible_for_boost") and row.get("would_control_mode") == "Manual")
        unpriced = (row.get("plan") or {}).get("reason", "").startswith("unpriced_")
        if boost and unpriced and not self.unpriced_started(request):
            self.grant["unpriced_departure"] = request.departure
            await self.coordinator._save(immediate=True)
        elif not unpriced and "unpriced_departure" in self.grant:
            self.grant.pop("unpriced_departure")
            await self.coordinator._save(immediate=True)
        try:
            if boost and was_restored and self.owned_manual and self.pending is None:
                # Exactly one explicit recovery handshake after a real reload;
                # ordinary zero-power/anonymous OFF never enters this path.
                await self._begin("manual", now, recovery=True)
                await self._call("select", "select_option", self.config["control_mode_entity"], option="Manual")
                self.status = "restoring_manual_feedback"
            elif boost and (self.pending is None or self.pending.get("kind") == "manual"):
                reason = (row.get("plan") or {}).get("reason")
                await self._manual(now, urgent=request.departure is None or reason in {"direct_request", "departure_urgency", "unpriced_deadline_fallback"})
            else:
                smart = bool(self._ai_grant and self.enabled and request and not request.terminal
                             and not self._stop_requested and self._same_attachment())
                await self._green(now, smart=smart)
                if not self.owned_manual and (not self.enabled or request is None or request.terminal
                                              or self._ai_grant and request.confirmed_soc is not None):
                    await self.restore_limit()
                    if self._cleanup_connection and not self.limit:
                        self.grant, self._cleanup_connection = None, None
                        await self.coordinator._save(immediate=True)
        except (ValueError, TimeoutError, HomeAssistantError) as exc:
            if isinstance(exc, DispatchRefused) and str(exc) in TRANSIENT_INTERLOCKS:
                self.status = str(exc)
                await self.coordinator._save(immediate=True)
                return
            if str(exc) == "fallback_window_not_due":
                if self._mode_confirmed("Smart" if self._ai_grant else "Green"):
                    self.owned_manual, self.pending = False, None
                    if self.grant:
                        if self.grant.get("manual_since") is not None:
                            self.grant["manual_seconds"] += max(0, now - self.grant["manual_since"])
                        self.grant["manual_since"] = None
                        self.grant["start_watch_since"] = None
                else:
                    self._cleanup_required = self.owned_manual
                self.status = "waiting_fallback_window"
                await self.coordinator._save(immediate=True)
                return
            # Persist a visible fault; never automatically resend a positive call.
            self.fault = str(exc) if isinstance(exc, DispatchRefused) else f"actuator_error:{type(exc).__name__}"
            self.status = self.fault
            await self.coordinator._save(immediate=True)
            await self._notify_fault()
        finally:
            self.schedule(result, now)

    async def shutdown(self) -> None:
        """Remove timers/listeners and persist; no unrequested Stop on HA restart."""
        if self._closed:
            return
        self._closed = True
        for cancel in (self._timer, self._interval, self._bus):
            if cancel:
                cancel()

    async def prepare_unload(self) -> None:
        """Explicit removal/reconfigure yields our Manual; HA restart retains it."""
        if self.hass.is_stopping:
            return
        self._stop_requested = True
        self._cleanup_required = self.owned_manual or bool(self._ai_grant and self.pending)
        deadline = asyncio.get_running_loop().time() + FEEDBACK_TIMEOUT + 5
        while True:
            async with self.coordinator._lock:
                await self.drain_events()
                if self._external_mode or self.foreign_reason():
                    self.fault = "external_mode_command_requires_new_start" if self._external_mode else "foreign_controller_requires_new_start"
                    self.owned_manual, self.pending = False, None
                    if self.foreign_reason():
                        item = self.limit
                        self._retire_limit("foreign_controller_owner")
                        if item:
                            await self._notify_limit(item, "foreign_controller_owner")
                    else:
                        await self.restore_limit()
                else:
                    try:
                        if self.green_hold:
                            await self._economic_green_step({"active_vehicle":None},dt_util.utcnow().timestamp(),releasing=True)
                        if self.price_charge:
                            await self._price_charge_step({}, dt_util.utcnow().timestamp(), releasing=True)
                        await self._green(dt_util.utcnow().timestamp())
                        if not self.owned_manual:
                            await self.restore_limit()
                    except (ValueError, TimeoutError, HomeAssistantError):
                        self.status = "owned_stop_unconfirmed"
                await self.coordinator._save(immediate=True)
            price_released = not self.price_charge or self.price_charge["phase"] == "parked"
            if not self.owned_manual and not self.green_hold and price_released and not (self._ai_grant and self.pending) and (not self.limit or not self.limit.get("restore_pending")):
                break
            if asyncio.get_running_loop().time() >= deadline:
                async with self.coordinator._lock:
                    self.fault = self._interlock_fault = "unload_stop_unconfirmed"
                    await self.coordinator._save(immediate=True)
                    await self._notify_fault()
                break  # Durable cleanup obligation, but no FAILED_UNLOAD/task leak.
            await asyncio.sleep(1)
