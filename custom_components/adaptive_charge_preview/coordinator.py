"""Shared calculations and persisted commands, with one optional executor."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta
import json
import logging
from statistics import median
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.recorder import DATA_INSTANCE
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import AI_OPTIMISATION, DOMAIN, MAX_CLOCK_SKEW, MAX_EVSE_AGE, MAX_HORIZON_SECONDS, MAX_ROLLING_PRICE_HOURS, PRICE_QUARTER_SECONDS, SELF_CONSUMPTION, STORAGE_VERSION, VERSION
from .const import (DEFAULT_PRICE_STRATEGY, PRICE_STRATEGIES, MISSING_PRICE_RECHECK_SECONDS, RATE_MIN_SAMPLES,
                    RATE_SAMPLE_INTERVAL, RATE_SETTLE_SECONDS, RATE_WINDOW)
from .core.models import Tariff, VehicleConfig, VehicleSnapshot, demand, finite, observe_goal, valid_ac_capacity_ratio
from .core.planner import plan
from .core.economics import economic_plan, idle_green_policy, published_price_day, quarter_imports, rolling_import_policy
from .core.session import Session
from .control import ChargerControl
from .price_history import recorded_import_quarters
from .sources import boolean, charger_phase_currents, capture_at, local_time, measurement, meter_kwh, observed_at, physical_power, price_feed_live, price_rows, state, uses_plug_identity, validate_source_bindings, vehicle_snapshot, planning_capacity
from .tariffs import export_is_known

_LOGGER = logging.getLogger(__name__)


class PreviewCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """One shared charger with independent vehicle targets and one executor."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {entry.title}", update_interval=timedelta(minutes=1))
        self.entry = entry
        self.store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.values: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, Session] = {}
        self.generation = 0
        self.suppressed_token: str | None = None
        self._lock = asyncio.Lock()
        self._unsub = None
        self._last_saved: str | None = None
        self._delay_pending = False
        self.control = ChargerControl(self)
        self._attachment_ends: list[tuple[float, str | None, str]] = []
        self.references: dict[str,tuple] = {}
        self._gateway_online: bool | None = None
        self._connection_gaps: list[float] = []
        self._uncertain_unplug_at: float | None = None
        self.reference_times: dict[str,float] = {}
        self._raise_once: tuple[str, str, str, float, float] | None = None
        self._rates: dict[str, dict[str, Any]] = {}
        self._delivery_low: dict[str,dict[str,Any]] = {}
        self._price_history: dict[int, float] = {}
        self.price_strategy = DEFAULT_PRICE_STRATEGY
        self.price_enabled = True
        self._price_publication: int | None = None
        # Preserve the 5.4 grant format for migration and audit.
        self._price_grants: dict[int, int] = {}
        self._missing_until: dict[int, float] = {}
        self._backfill_quarter: int | None = None
        self._price_history_task: asyncio.Task[None] | None = None

    def _price_binding(self) -> list[Any]:
        return [self.entry.data.get(key, default) for key, default in (
            ("price_entity", None), ("price_attribute", "data"),
            ("price_time_key", "time"), ("import_price_key", "price"), ("price_interval_min", 15),
        )] + [self.hass.config.time_zone]

    def rolling_price_hours(self) -> int:
        hours = finite(self.entry.data.get("rolling_price_hours"))
        return int(hours) if hours is not None and 1 <= hours <= MAX_ROLLING_PRICE_HOURS and hours.is_integer() else 0

    def rolling_policy(self, now: float, rows: list[Tariff] | None = None) -> dict[str, Any]:
        """Refresh and evaluate the charger-level rolling import price."""
        hours = self.rolling_price_hours()
        if not hours:
            return {"enabled": False, "below_mean": False, "strategy": self.price_strategy}
        if rows is None:
            rows = []
            price_rows(self.hass, self.entry.data, now, imports=rows)
        quotes = quarter_imports(rows)
        self._price_history.update(quotes)
        self._price_history = {start: price for start, price in self._price_history.items()
                               if now - (MAX_ROLLING_PRICE_HOURS + 1) * 3600 <= start <= now + MAX_HORIZON_SECONDS}
        quarter = int(now // PRICE_QUARTER_SECONDS) * PRICE_QUARTER_SECONDS
        # Only a complete, newer delivery day refreshes the allowance. A
        # correction, midnight rollover, partial update or replay cannot mint it.
        publication = published_price_day(quotes, now, self.hass.config.time_zone, self._price_publication)
        if publication != self._price_publication:
            if self._price_publication is not None:
                self._price_grants.clear()
            self._price_publication = publication
        used = sum(t < quarter for t in self._price_grants)
        policy = rolling_import_policy(quotes, self._price_history, now, hours, used=used,
                                       strategy=self.price_strategy)
        policy["publication_end"] = self._price_publication
        if (self._price_publication is not None and quarter >= self._price_publication
                and not policy["quarters"] and policy["reason"] == "outside_cheapest_quarters"):
            policy["reason"] = "awaiting_new_publication"
        if not self.price_enabled:
            policy.update(enabled=False, eligible=False, requested_amps=0, reason="price_control_disabled")
        return policy

    def reserve_price_quarter(self, policy: dict[str, Any]) -> int | None:
        """Charge a place once, whether starting or continuing in this quarter."""
        if (not policy.get("eligible") or policy["current_eur_kwh"] < 0
                or policy["publication_end"] != self._price_publication):
            return None
        start = policy["quarter_end"] - PRICE_QUARTER_SECONDS
        if start in self._price_grants:
            return None
        self._price_grants[start] = policy["published_until"]
        return start

    def cancel_price_reservation(self, start: int) -> None:
        """Undo only a new reservation whose dispatch was definitely refused."""
        self._price_grants.pop(start, None)

    async def _async_backfill_price_history(self, hours: int) -> None:
        """Recover missing quarters without blocking setup or charger commands."""
        recorder = self.hass.data.get(DATA_INSTANCE)
        config, binding = dict(self.entry.data), self._price_binding()
        if recorder is None or not await asyncio.shield(recorder.async_db_ready):
            return
        now = dt_util.utcnow()
        quarter = int(now.timestamp()) // PRICE_QUARTER_SECONDS * PRICE_QUARTER_SECONDS
        start = quarter - hours * 3600
        live = []
        price_rows(self.hass, config, now.timestamp(), imports=live)
        missing = set(range(start, quarter, PRICE_QUARTER_SECONDS)) - self._price_history.keys() - quarter_imports(live).keys()
        # Skip known gaps until the backoff expires, but allow a new recent
        # gap to be recovered separately from a missing week of Recorder data.
        self._missing_until = {t: expiry for t, expiry in self._missing_until.items()
                               if t in missing and expiry > now.timestamp()}
        missing -= self._missing_until.keys()
        if not missing:
            return
        self._missing_until.update(dict.fromkeys(missing, now.timestamp() + MISSING_PRICE_RECHECK_SECONDS))
        try:
            prices = await recorder.async_add_executor_job(
                recorded_import_quarters, self.hass, config, binding[-1], dt_util.utc_from_timestamp(min(missing)), now, missing,
            )
        except Exception:
            _LOGGER.warning("Unable to read recorded charging tariffs; collecting live prices", exc_info=True)
            return
        if not prices:
            return
        async with self._lock:
            if self._price_binding() != binding:
                return
            # Live quotes or this integration's cache may have filled the gap while Recorder was reading.
            for recovered in prices:
                self._missing_until.pop(recovered, None)
            self._price_history = {**prices, **self._price_history}
            await self._save(immediate=True)
        await self.async_request_refresh()

    @property
    def profiles(self) -> dict[str, dict[str, Any]]:
        """HA subentry identities remain stable when the vehicle is renamed."""
        return {sub.subentry_id: {**sub.data, "name": sub.title} for sub in self.entry.subentries.values() if sub.subentry_type == "vehicle"}

    async def async_initialize(self) -> None:
        """Restore only this preview's data before publishing any entities."""
        validate_source_bindings(self.hass, [dict(self.entry.data), *self.profiles.values()])
        stored = await self.store.async_load() or {}
        if not isinstance(stored, dict):
            _LOGGER.warning("Ignored malformed preview store")
            stored = {}
        for key in ("values", "sessions"):
            if not isinstance(stored.get(key, {}), dict):
                stored[key] = {}
        self.values = {k: v for k, v in stored.get("values", {}).items() if k in self.profiles and isinstance(v, dict)}
        references = stored.get("references",{})
        if isinstance(references,dict):
            self.references = {k:tuple(v) for k,v in references.items() if k in self.profiles and isinstance(v,(list,tuple)) and len(v)==5 and all(finite(x) is not None for x in v)}
        times = stored.get("reference_times",{})
        if isinstance(times,dict):
            self.reference_times = {k:float(v) for k,v in times.items() if k in self.profiles and finite(v) is not None and float(v)>0}
        generation = stored.get("generation", 0)
        self.generation = generation if type(generation) is int and generation >= 0 else 0
        self.suppressed_token = stored.get("suppressed_token") if isinstance(stored.get("suppressed_token"), str) else None
        prices = stored.get("price_history")
        if stored.get("price_history_binding") == self._price_binding() and isinstance(prices, dict):
            self._price_history = {int(start): float(price) for start, price in prices.items()
                                   if isinstance(start, str) and start.isascii() and start.isdecimal()
                                   and len(start) <= 12 and finite(price) is not None}
        grants = stored.get("price_grants")
        if isinstance(grants, dict):
            self._price_grants = {int(t): end for t, end in grants.items()
                                  if isinstance(t, str) and t.isascii() and t.isdecimal() and len(t) <= 12
                                  and type(end) is int and int(t) < end and len(str(end)) <= 12
                                  and not int(t) % PRICE_QUARTER_SECONDS
                                  and not end % PRICE_QUARTER_SECONDS}
        # Upgrades retain the old 4/8/16 caps until a strategy is selected.
        strategy = stored.get("price_strategy", "conservative" if isinstance(grants, dict) else DEFAULT_PRICE_STRATEGY)
        self.price_strategy = strategy if isinstance(strategy, str) and strategy in PRICE_STRATEGIES else "conservative"
        self.price_enabled = stored.get("price_enabled", True) is True
        publication = stored.get("price_publication")
        if type(publication) is int and 0 < publication < 10**12 and not publication % PRICE_QUARTER_SECONDS:
            self._price_publication = publication
        elif "price_publication" not in stored and self._price_grants:
            self._price_publication = max(self._price_grants.values())
        for vehicle_id, data in stored.get("sessions", {}).items():
            if vehicle_id not in self.profiles:
                continue
            try:
                request = Session.restore(data)
            except (TypeError, ValueError):
                _LOGGER.warning("Ignored malformed preview command for %s", vehicle_id)
                continue
            if request.vehicle_id == vehicle_id:
                self.sessions[vehicle_id] = request
                self.generation = max(self.generation, request.generation)
        active = [s for s in self.sessions.values() if not s.terminal]
        if len(active) > 1:
            for request in active:
                request.stop("conflicting_stored_requests")
        # A legacy price pause needs the ordering of vehicle and price requests.
        self.control.restore(stored.get("control"))
        source_ids = {str(v) for cfg in [dict(self.entry.data), *self.profiles.values()] for k, v in cfg.items() if k.endswith("_entity") and k != "current_limit_entity" and v}
        if source_ids:
            self._unsub = async_track_state_change_event(self.hass, source_ids, self._source_changed)
        gateway = state(self.hass,self.entry.data.get("charger_connectivity_entity"))
        self._gateway_online = gateway.state == "on" if gateway else None
        self.control.start_listeners()
        self._schedule_backfill(dt_util.utcnow().timestamp())

    def _schedule_backfill(self, now: float) -> None:
        """At most one Recorder query per quarter, including setup."""
        quarter = int(now // PRICE_QUARTER_SECONDS)
        if self._backfill_quarter == quarter or self._price_history_task and not self._price_history_task.done():
            return
        if DATA_INSTANCE in self.hass.data and self.entry.data.get("price_entity") and (hours := self.rolling_price_hours()):
            self._backfill_quarter = quarter
            self._price_history_task = self.entry.async_create_background_task(
                self.hass, self._async_backfill_price_history(hours), "AdaptiveCharge restore recorded prices"
            )

    @callback
    def _source_changed(self, _event: Any) -> None:
        old, new = _event.data.get("old_state"), _event.data.get("new_state")
        gateway = state(self.hass,self.entry.data.get("charger_connectivity_entity"))
        if _event.data.get("entity_id") == self.entry.data.get("charger_connectivity_entity"):
            self._gateway_online = new.state == "on" if new else False
            if old and old.state == "on" and not self._gateway_online and uses_plug_identity(self.entry.data):
                self._connection_gaps.append((new or old).last_updated.timestamp())
        online = not self.entry.data.get("charger_connectivity_entity") or self._gateway_online is not False and gateway and gateway.state == "on"
        source = _event.data.get("entity_id")
        if self._raise_once and not self.limit_armed(self._raise_once[0]):
            self.disarm_limit()
        if source == self.entry.data.get("plug_entity") and old and new:
            if old.state != new.state:
                self.disarm_limit()
            if new.state == "on":
                self._uncertain_unplug_at = None
            elif new.state == "off" and old.state == "on" and online:
                self._attachment_ends.append((new.last_changed.timestamp(), None, "physical_charger_unplug_edge"))
            elif new.state in {"off","unknown","unavailable"}:
                self._connection_gaps.append(new.last_updated.timestamp())
                if new.state == "off" and online:
                    self._uncertain_unplug_at = new.last_updated.timestamp()
        elif old and new and old.state != new.state:
            for vehicle_id, profile in self.profiles.items():
                if source == profile.get("cable_entity") and old.state == "on" and new.state == "off" and uses_plug_identity(self.entry.data):
                    reason = "vehicle_disconnected"
                elif source == profile.get("home_entity") and boolean(old) is True and boolean(new) is False:
                    reason = "vehicle_departed"
                else:
                    continue
                self.disarm_limit(vehicle_id)
                self._attachment_ends.append((capture_at(new) or new.last_changed.timestamp(), vehicle_id, reason))
        self.hass.async_create_task(self.async_request_refresh(), name="adaptive_charge_preview refresh")

    async def async_shutdown(self) -> None:
        """Persist after explicit unload preparation; HA shutdown keeps authority."""
        if self._price_history_task:
            self._price_history_task.cancel()
            await asyncio.gather(self._price_history_task, return_exceptions=True)
        await super().async_shutdown()
        async with self._lock:
            await self.control.shutdown()
            if self._unsub:
                self._unsub()
                self._unsub = None
            await self._save(immediate=True)

    def profile(self, vehicle_id: str) -> dict[str, Any]:
        """Return one selected profile including local preview overrides."""
        return {**self.profiles[vehicle_id], **self.values.get(vehicle_id, {})}

    def target(self, profile: dict[str, Any]) -> float:
        """Local preview values override a read-only external helper binding."""
        if "target_km" in profile:
            value = finite(profile["target_km"])
        else:
            value = measurement(self.hass, profile.get("target_entity")).value
        if value is None or not 0 < value <= 2000:
            raise ValueError("target_unavailable_or_invalid")
        return value

    def departure(self, profile: dict[str, Any]) -> float | None:
        if "departure" in profile:
            return profile["departure"]
        source = state(self.hass, profile.get("departure_entity"))
        if not source:
            if profile.get("departure_entity"):
                raise ValueError("departure_unavailable_or_invalid")
            return None
        parsed = local_time(source.state, self.hass.config.time_zone)
        if parsed is None:
            raise ValueError("departure_unavailable_or_invalid")
        return parsed

    def _config(self, vehicle_id: str, profile: dict[str, Any]) -> VehicleConfig:
        return VehicleConfig(vehicle_id, profile["name"], profile["kind"], float(profile.get("droop_pp", 1)), float(profile.get("margin", 0.15)))

    def _capacity(self, vehicle_id: str, profile: dict[str, Any]) -> dict[str, Any]:
        """Only this vehicle and this grant can benefit from measured throughput."""
        capacity = planning_capacity(self.hass, dict(self.entry.data), profile)
        previous = self._rates.get(vehicle_id)
        grant = self.control.grant or {}
        if (not self.control.owns(vehicle_id) or not previous
                or previous["key"] != (grant.get("generation"), grant.get("connection_id"))):
            self._rates.pop(vehicle_id, None)
            return capacity
        samples = previous["samples"]
        capacity.update(sample_count=len(samples), phase_currents_a=previous["phases"])
        if len(samples) >= RATE_MIN_SAMPLES:
            kw = round(median(samples), 2)
            capacity["measured_kw"] = kw
            if kw < capacity["power_kw"]:
                capacity.update(power_kw=kw, capacity_source="measured_manual", reason="measured_manual_power")
        return capacity

    def planning_power(self, vehicle_id: str) -> float:
        """Use the same observed capacity in planning, urgency and dispatch."""
        return self._capacity(vehicle_id, self.profile(vehicle_id))["power_kw"]

    def _sample_delivery(self, vehicle_id: str, physical: dict[str, Any], now: float) -> None:
        grant = self.control.grant
        since = finite(grant.get("manual_since"))
        received, actual = physical["received_at"], physical["kw"]
        if (since is None or received < since + RATE_SETTLE_SECONDS or received > now or actual < 1
                or not self.control._same_attachment() or self.control.fault):
            return
        rate = self._rates.setdefault(vehicle_id, {
            "key": (grant["generation"], grant["connection_id"]), "last": 0, "samples": [], "phases": None,
        })
        if received - rate["last"] < RATE_SAMPLE_INTERVAL:
            return
        phases = charger_phase_currents(self.hass, physical.get("entity_id"), now)
        if phases is not None and max(phases) < 1:
            return
        rate.update(last=received, phases=phases, samples=[*rate["samples"], actual][-RATE_WINDOW:])

    def _plan(self, now: float, departure: float | None, needed: float, band: float, rows: list, power: float, request: Any, export_known: bool) -> Any:
        shared = self.entry.data
        ai = shared.get("enphase_profile") == AI_OPTIMISATION
        if ai:
            # Slim is an independent scheduler. Only delivered kWh may reduce
            # the energy we promise to cover before this request's departure.
            rows = [replace(slot, solar_kw=0.0) for slot in rows]
            band = 0.0  # The minimum remains a goal until reached; watch hysteresis is separate.
        args = dict(power=power,reserve_min=float(shared.get("reserve_min",15)),minimum_min=float(shared.get("minimum_min",3)),
                    fallback_started=self.control.unpriced_started(request),continue_current=self.control.continuing_manual(request))
        if shared.get("economic_enabled"):
            prediction = economic_plan(now,departure,needed,band,rows,**args,timezone=self.hass.config.time_zone,
                                       early_offset_cents=float(shared.get("early_offset_cents",0)),export_known=export_known)
        else:
            prediction = plan(now,departure,needed,band,rows,**args)
        if not ai:
            return prediction
        return replace(prediction, mode="Smart" if prediction.mode == "Green" else prediction.mode,
                       reason="smart_between_boost_windows" if prediction.reason == "green_between_boost_windows" else prediction.reason,
                       cost_scope="selected_manual_at_import_price")

    def _native(self) -> tuple[dict[str, Any] | None, str | None]:
        """Unknown JSON is not an explicit cancellation; empty JSON is."""
        source = state(self.hass, self.entry.data.get("session_entity"))
        if source is None:
            return None, None
        try:
            data = json.loads(source.state)
        except (ValueError, TypeError):
            return None, None
        if not isinstance(data, dict):
            return None, None
        active = state(self.hass, self.entry.data.get("active_entity"))
        if active and active.state == "off":
            return {}, None
        if active and active.state != "on":
            return None, None
        if not data:
            return {}, None
        if data.get("v") not in {"tesla", "id3"} or finite(data.get("u")) is None or float(data["u"]) <= 0:
            return None, None
        generation = state(self.hass, self.entry.data.get("generation_entity"))
        if generation and finite(generation.state) is None:
            return None, None
        return data, f"{data.get('v')}:{data.get('u')}:{generation.state if generation else ''}"

    @callback
    def _state_for_store(self) -> dict[str, Any]:
        """Take one coherent current snapshot when HA actually serializes it."""
        self._delay_pending = False
        data = self._store_data()
        self._last_saved = json.dumps(data, sort_keys=True, allow_nan=False)
        return data

    def _store_data(self) -> dict[str, Any]:
        return {"values": deepcopy(self.values), "sessions": {k: s.as_dict() for k, s in self.sessions.items()}, "references":deepcopy(self.references), "reference_times":deepcopy(self.reference_times), "generation": self.generation, "suppressed_token": self.suppressed_token, "control": self.control.as_dict(), "price_history": {str(start): price for start, price in self._price_history.items()}, "price_history_binding": self._price_binding(),
                "price_publication": self._price_publication, "price_strategy": self.price_strategy,
                "price_enabled": self.price_enabled, "price_grants": {str(t): end for t, end in self._price_grants.items()}}

    async def _save(self, *, immediate: bool = False) -> None:
        """Bound routine persistence to 60 seconds; do not re-arm its timer."""
        if immediate:
            await self.store.async_save(self._state_for_store())
        elif not self._delay_pending and json.dumps(self._store_data(), sort_keys=True, allow_nan=False) != self._last_saved:
            self._delay_pending = True
            self.store.async_delay_save(self._state_for_store, 60)

    async def _async_update_data(self) -> dict[str, Any]:
        async with self._lock:
            await self.control.drain_events()
            result = await self._observe()
            await self.control.step(result, dt_util.utcnow().timestamp())
            charge = self.control.price_charge
            new_grant = None
            if charge and charge["phase"] in ("manual", "charging") and not result.get("active_vehicle"):
                new_grant = self.reserve_price_quarter(result["rolling_price_policy"])
            result["charger_connected"] = boolean(state(self.hass, self.entry.data.get("plug_entity")))
            result.update(control_enabled=self.control.enabled, read_only=not self.control.enabled and not self.control.owned_manual and not self.control.has_limits and not self.control.green_hold and not self.control.pending and not self.control.ai_stop_latched and not self.control.price_charge, control_status=self.control.status, control_fault=self.control.fault, control_pending=deepcopy(self.control.pending), limit_audit=deepcopy(self.control.limit_audit),economic_pause=deepcopy(self.control.green_hold),economic_pause_audit=deepcopy(self.control.pause_audit),idle_green_blocked=self.control.idle_blocked,command_generation=self.generation,integration_version=VERSION,
                          unmetered_exposure_upper_kwh=(self.control.grant or {}).get("unmetered_exposure_kwh",0),
                          owned_manual=self.control.owned_manual,limit_cleanup_pending=self.control.has_limits,
                          ai_stop_latched=self.control.ai_stop_latched,
                          rolling_price_charge_audit=self.control.price_charge_audit,
                          rolling_price_amps_audit=deepcopy(self.control.price_amps_audit),
                          rolling_price_charge_phase=self.control.price_charge["phase"] if self.control.price_charge else None)
            blocker = self.control.price_resume_blocker()
            result["price_control_fault"] = self.control.price_control_fault
            result["price_resume_available"] = blocker is None
            result["price_resume_blocker"] = blocker if self.control.idle_blocked else None
            for row in result["vehicles"].values():
                row["control_enabled"] = self.control.enabled
                if self.control.ai_stop_latched and self.control.owns(row["vehicle_id"], terminal=True):
                    row["would_control_mode"] = "Stop"
                    row["eligible_for_boost"] = False
                    row["executor_status"] = self.control.status
                if self.control.owns(row["vehicle_id"]):
                    row["executor_status"] = self.control.status
                    if row.get("phase") == "would_boost" and self.control.enabled:
                        row["phase"] = "charging" if result["physical"]["positive"] and self.control.owned_manual and self.control.pending is None else "paused"
            self._delivery_diagnostics(result,dt_util.utcnow().timestamp())
            await self._save(immediate=new_grant is not None)
            return result

    def _delivery_diagnostics(self, result: dict[str,Any], now: float) -> None:
        """Learn only from settled, independently observed owned Manual blocks."""
        physical = result["physical"]
        switch = state(self.hass,self.entry.data.get("charger_switch_entity"))
        for vehicle_id,row in result["vehicles"].items():
            expected, actual = finite(row.get("planning_power_kw")), finite(physical.get("kw"))
            received = finite(physical.get("received_at"))
            applicable = bool(self.control.owns(vehicle_id) and self.control.owned_manual
                and self.control.pending is None and row.get("would_control_mode") == "Manual"
                and switch and switch.state == "on" and physical.get("fresh") and physical.get("independent")
                and expected is not None and expected > 0 and actual is not None and received is not None)
            capacity = row.get("planning_capacity") or {}
            if applicable and not capacity.get("reason", "").startswith("safe_mode"):
                self._sample_delivery(vehicle_id, physical, now)
            if capacity.get("capacity_source") == "measured_manual":
                expected = planning_capacity(self.hass, self.entry.data, self.profile(vehicle_id))["power_kw"]
            if not applicable or actual >= expected*.7:
                self._delivery_low.pop(vehicle_id,None)
                row["delivery"] = {"state":"on_rate" if applicable else "not_observed"}
                continue
            previous = self._delivery_low.get(vehicle_id)
            if previous is None or now < previous["since"]:
                previous = {"since":now,"last_report":received,"samples":1}
                self._delivery_low[vehicle_id] = previous
            elif received > previous["last_report"]:
                previous.update(last_report=received,samples=previous["samples"]+1)
            warning = previous["samples"] >= 3 and now-previous["since"] >= 120
            remaining = finite((row.get("session") or {}).get("remaining_kwh"))
            departure = finite(row.get("departure"))
            finish = now+max(0,remaining)/actual*3600 if remaining is not None and actual > .05 else None
            row["delivery"] = {"state":"below_capacity" if warning else "observing",
                "observed_kw":actual,"planning_kw":expected,"since":previous["since"],
                "distinct_samples":previous["samples"],
                "continuous_finish_at_observed_rate":dt_util.utc_from_timestamp(finish).isoformat() if finish is not None else None,
                "departure_lateness_seconds":max(0,finish-departure) if finish is not None and departure is not None else None}
            if warning:
                row["warnings"].append("delivered_power_below_planning_capacity")

    async def async_resume_price(self) -> None:
        """Resume pricing only on a settled outlet, never queue past a newer Stop."""
        if self._lock.locked() or self._attachment_ends or self._uncertain_unplug_at is not None:
            raise ValueError("price_resume_busy")
        async with self._lock:
            await self.control.resume_price()
        await self.async_request_refresh()

    async def async_set_price_options(self, *, strategy: str | None = None, enabled: bool | None = None) -> None:
        """Change only the charger price preference, never Master or user Stop."""
        if strategy is not None and strategy not in PRICE_STRATEGIES:
            raise ValueError("invalid_price_strategy")
        async with self._lock:
            # Commit the preference before it can affect the controller.
            data = self._store_data()
            if strategy is not None:
                data["price_strategy"] = strategy
            if enabled is not None:
                data["price_enabled"] = enabled
            await self.store.async_save(data)
            self.price_strategy = data["price_strategy"]
            self.price_enabled = data["price_enabled"]
            self._delay_pending = False
            self._last_saved = json.dumps(data, sort_keys=True, allow_nan=False)
        await self.async_refresh()

    async def async_set_control_enabled(self, enabled: bool) -> None:
        """Persist the master; enabling alone cannot adopt a preview request."""
        self.disarm_limit()
        if not enabled:
            self.control._stop_requested = True
        async with self._lock:
            await self.control.set_enabled(enabled)
            if enabled:
                self.control._stop_requested = False
        await self.async_request_refresh()

    async def async_control_stop(self, vehicle_id: str, reason: str = "explicit_stop") -> None:
        """Revoke resume rights before requesting any negative hardware action."""
        self.disarm_limit()
        owned_grant = self.control.grant if self.control.owns(vehicle_id, terminal=True) else None
        if owned_grant is not None:
            self.control._stop_requested = True
        async with self._lock:
            if owned_grant is not None and self.control.grant is not owned_grant:
                return  # A later Start superseded the captured command.
            self.control.block_idle_for_connection(user_stop=True)
            if owned_grant is not None:
                self.control.latch_ai_stop()
            request = self.sessions.get(vehicle_id)
            if request:
                request.stop(reason)
            await self._save(immediate=True)
        await self.async_request_refresh()

    async def _process_cable_events(self, now: float, shared: dict[str, Any]) -> None:
        """Apply observed disconnects before accounting or a new Start."""
        if self._uncertain_unplug_at is not None and now-self._uncertain_unplug_at >= 5:
            plug_now = state(self.hass,shared.get("plug_entity"))
            charger_now = state(self.hass,shared.get("charger_connectivity_entity"))
            if plug_now and plug_now.state == "off" and (not shared.get("charger_connectivity_entity") or charger_now and charger_now.state == "on"):
                self._attachment_ends.append((plug_now.last_changed.timestamp(), None, "physical_charger_unplug_edge"))
                self._uncertain_unplug_at = None
        for gap in self._connection_gaps:
            for request in self.sessions.values():
                if not request.terminal and gap >= request.started_at-1:
                    request.connection_gap_since = request.connection_gap_since or gap
        self._connection_gaps.clear()
        ended = False
        for edge, vehicle_id, reason in self._attachment_ends:
            if edge > now + MAX_CLOCK_SKEW:
                continue
            if reason == "vehicle_departed" and edge < now - MAX_EVSE_AGE:
                _LOGGER.debug("Ignoring stale departure report for %s", vehicle_id)
                continue
            for request in self.sessions.values():
                if (vehicle_id is None or request.vehicle_id == vehicle_id) and not request.terminal and edge >= request.started_at:
                    request.stop(reason)
                    ended = True
                    if request.source_token:
                        self.suppressed_token = request.source_token
            owner = self.control.grant and self.sessions.get(self.control.grant["vehicle_id"])
            if reason != "vehicle_departed" and (
                vehicle_id is None or owner and owner.vehicle_id == vehicle_id and edge >= owner.started_at
            ):
                self.control.attachment_ended(edge, charger_unplugged=vehicle_id is None)
                ended = True
        self._attachment_ends.clear()
        if ended:
            await self._save(immediate=True)

    def other_vehicle_connected(self, selected: str) -> bool:
        """Check for conflicting positive vehicle-cable evidence."""
        cables = (state(self.hass, profile.get("cable_entity"))
                  for vehicle_id, profile in self.profiles.items() if vehicle_id != selected)
        return any(cable and cable.state == "on" for cable in cables)

    def _recover_plug_identity(self, request: Session, snapshot: VehicleSnapshot, now: float) -> None:
        """Keep the budget across a cable reporting gap; confirm before rebinding."""
        if not request.connection_id or not snapshot.connection_id:
            return
        if snapshot.connection_id == request.connection_id:
            request.connection_gap_since = None
            return
        if request.connection_gap_since is None:
            request.connection_gap_since = now
        cable = state(self.hass, self.profile(request.vehicle_id).get("cable_entity"))
        cable_at = capture_at(cable) or observed_at(cable)
        fresh_since = max(request.connection_gap_since, now - MAX_EVSE_AGE)
        if snapshot.connected is not True or snapshot.home is False or not all(
            seen_at is not None and fresh_since <= seen_at <= now for seen_at in (cable_at, snapshot.soc.measured_at)
        ):
            return
        if self.other_vehicle_connected(request.vehicle_id):
            return
        owned = self.control.owns(request.vehicle_id)
        request.refresh_charger_token(snapshot.connection_id)
        if owned:
            self.control.refresh_attachment_token(snapshot.connection_id)
        request.connection_gap_since = None

    async def _observe(self) -> dict[str, Any]:
        """Only reads HA sources and saves preview-owned state."""
        now = dt_util.utcnow().timestamp()
        profiles = self.profiles
        if self.control.grant:
            removed = self.control.grant["vehicle_id"]
            if removed not in profiles and removed in self.sessions:
                self.sessions[removed].stop("vehicle_profile_removed")
        self.sessions = {k: s for k, s in self.sessions.items() if k in profiles or self.control.grant and k == self.control.grant["vehicle_id"]}
        self.values = {k: v for k, v in self.values.items() if k in profiles}
        shared = dict(self.entry.data)
        cable_identity = uses_plug_identity(shared)
        enphase_profile = shared.get("enphase_profile", SELF_CONSUMPTION)
        idle_mode = "Smart" if enphase_profile == AI_OPTIMISATION else "Green"
        imports = []
        rows, price_warnings = price_rows(self.hass, shared, now, imports=imports)
        # Zonneplan marks unresolved export intervals on the rows themselves.
        export_known = shared.get("export_contract") == "zonneplan" or export_is_known(price_warnings)
        await self._process_cable_events(now, shared)
        meter = meter_kwh(self.hass, shared.get("meter_entity"), now)
        meter_observation = measurement(self.hass,shared.get("meter_entity"))
        native, native_token = self._native()
        native_candidates = [v for v, p in profiles.items() if native and native.get("v") == p["kind"]]
        active = next((s for s in self.sessions.values() if not s.terminal), None)
        if active and active.source_token:
            if native == {} or native_token is not None and native_token != active.source_token:
                active.stop("observed_native_request_ended_or_replaced")
                active = None
        result: dict[str, Any] = {"control_enabled": False, "read_only": True, "updated_at": dt_util.utcnow().isoformat(), "vehicles": {}, "physical": physical_power(self.hass, shared, now), "meter_kwh": meter, "native_session": native, "native_token": native_token}
        result["price_feed_valid"] = price_feed_live(self.hass, shared, now, rows, price_warnings)
        policy = result["rolling_price_policy"] = self.rolling_policy(now, imports)
        if policy.get("known_quarters", 0) < policy.get("required_quarters", 0):
            self._schedule_backfill(now)
        result["meter_observed_at"] = meter_observation.received_at
        result["enphase_profile"] = enphase_profile
        result["observed_enphase_profile"] = self.control.observed_enphase_profile()
        result["economic_policy"] = idle_green_policy(rows,now,self.hass.config.time_zone,
            enabled=bool(idle_mode == "Green" and shared.get("economic_enabled") and shared.get("idle_green_price_filter")
                         and not self.rolling_price_hours()),export_known=export_known)
        result["economic_policy"]["warnings"] = list(price_warnings)
        for vehicle_id in self.profiles:
            profile = self.profile(vehicle_id)
            snapshot = vehicle_snapshot(self.hass, profile, shared)
            row: dict[str, Any] = {
                "vehicle_id": vehicle_id, "name": profile["name"],
                "maximum_soc": profile.get("maximum_soc", 100),  # Legacy night-probe telemetry only.
                "vehicle_stop_attempt": (deepcopy(self.control.grant.get("vehicle_stop_attempt"))
                                         if self.control.grant and self.control.owns(vehicle_id, terminal=True) else None),
                "observations": asdict(snapshot), "control_enabled": False,
                "eligible_for_boost": False, "would_control_mode": idle_mode,
                "plan_provisional": True, "plan": None,
                "target_km": None, "departure": None,
                "goal_and_budget_aligned": False, "estimated_ac_kwh_per_soc_point": None,
                "value_sources": {"target": "preview_override" if "target_km" in profile else "bound_helper", "departure": "preview_override" if "departure" in profile else "bound_helper"},
            }
            request = self.sessions.get(vehicle_id)
            if request and not request.terminal:
                gateway = state(self.hass,shared.get("charger_connectivity_entity"))
                if (cable_identity or shared.get("charger_fault_recovery") and self.control.owns(vehicle_id)) and shared.get("charger_connectivity_entity") and (not gateway or gateway.state != "on"):
                    # An offline EVSE's cached false/token change is not an
                    # observed cable removal. Preserve the allowance and wait.
                    snapshot = replace(snapshot,connected=None,shared_connected=None,connection_id=None,connection_measured_at=None)
                    row["connection_recovery"] = "gateway_unavailable_request_preserved"
                if cable_identity:
                    self._recover_plug_identity(request, snapshot, now)
                    if snapshot.shared_connected is None:
                        snapshot = replace(snapshot, connected=None, connection_id=None, connection_measured_at=None)
                    elif (snapshot.shared_connected is True and request.connection_gap_since is None
                            and snapshot.connection_id == request.connection_id):
                        # A cached car-level OFF cannot replace observed continuity at the charger.
                        snapshot = replace(snapshot, connected=True)
                if request.connection_gap_since is not None and snapshot.shared_connected is True:
                    if not cable_identity and (snapshot.connection_id == request.connection_id or snapshot.connected is True and snapshot.home is not False and snapshot.soc.measured_at is not None and snapshot.soc.measured_at >= request.connection_gap_since):
                        request.connection_gap_since = None
                    else:
                        snapshot = replace(snapshot,connected=None,shared_connected=None,connection_id=None,connection_measured_at=None)
                        row["connection_recovery"] = "attachment_gap_waiting_vehicle_evidence_request_preserved"
                if (not cable_identity and shared.get("charger_fault_recovery") and self.control.owns(vehicle_id) and snapshot.shared_connected is True
                        and snapshot.connected is True and snapshot.home is not False and snapshot.connection_id
                        and request.connection_id != snapshot.connection_id
                        and not any(vehicle_snapshot(self.hass,self.profile(other),shared).connected is True for other in profiles if other != vehicle_id)):
                    request.refresh_charger_token(snapshot.connection_id)
                    self.control.refresh_attachment_token(snapshot.connection_id)
                if self._uncertain_unplug_at is not None and snapshot.shared_connected is False:
                    snapshot = replace(snapshot,connected=None,shared_connected=None,connection_id=None,connection_measured_at=None)
                    row["connection_recovery"] = "unqualified_off_waiting_persistence"
                request.observe_connection(now, snapshot, trust_attachment=self.control.owns(vehicle_id))
                if request.terminal:
                    if native and native.get("v") == profile["kind"]:
                        self.suppressed_token = native_token
                    elif request.source_token:
                        self.suppressed_token = request.source_token
                    active = None
            planning_power = None
            try:
                capacity = self._capacity(vehicle_id, profile)
                planning_power = capacity["power_kw"]
                row["planning_power_kw"] = planning_power
                row["planning_capacity"] = capacity
                departure = self.departure(profile)
                row["departure"] = departure
                if request and not request.terminal and request.departure != departure:
                    request.set_departure(departure)
                target = self.target(profile)
                row["target_km"] = target
                cfg = self._config(vehicle_id, profile)
                calculation = snapshot
                try:
                    need = demand(cfg, calculation, target, now)
                    if need.source_fresh:
                        self.references[vehicle_id] = (snapshot.soc.value,snapshot.battery_kwh.value,snapshot.range_km.value,snapshot.limit_soc.value,snapshot.soh.value)
                        if need.measured_at is not None:
                            self.reference_times[vehicle_id] = need.measured_at
                except ValueError:
                    reference = request.reference_values if request and request.reference_values is not None else self.references.get(vehicle_id)
                    if not request or not self.control.owns(vehicle_id) or reference is None:
                        raise
                    replacements = {key: replace(getattr(snapshot, key), value=reference[i], unit=unit, measured_at=None) for i,(key,unit) in enumerate((("soc","%"),("battery_kwh","kWh"),("range_km","km"),("limit_soc","%"),("soh","%")))}
                    if snapshot.limit_soc.unit == "%" and finite(snapshot.limit_soc.value) is not None and 0 < snapshot.limit_soc.value <= 100:
                        replacements["limit_soc"] = snapshot.limit_soc
                    calculation = replace(snapshot, **replacements)
                    need = demand(cfg, calculation, target, now)
                    row["calculation_from_saved_reference"] = True
                    captured = request.reference_measured_at or self.reference_times.get(vehicle_id)
                    row["saved_reference_measured_at"] = captured
                    row["saved_reference_age_seconds"] = max(0,now-captured) if captured is not None else None
                if native and len(native_candidates) == 1 and native_token != self.suppressed_token and not active and native.get("v") == profile["kind"] and snapshot.connected is True:
                    self.generation += 1
                    active = Session(vehicle_id, self.generation, snapshot.connection_id, now, target, departure, source_token=native_token)
                    self.sessions[vehicle_id] = active
                request = self.sessions.get(vehicle_id)
                reference = request.reference_values if request else None
                per_pp = reference[1] / reference[0] * (1 + cfg.margin) if not need.source_fresh and reference and reference[0] > 0 else None
                goal = observe_goal(cfg, snapshot, need, now, estimated_per_pp=per_pp)
                row["goal_observation"] = asdict(goal) if goal is not None else None
                if goal is not None and not need.source_fresh:
                    allocation_per_pp = per_pp if per_pp is not None else need.band_kwh / cfg.droop_pp
                    if valid_ac_capacity_ratio(allocation_per_pp, cfg.margin):
                        # Keep actual goal fields, with only battery energy derived
                        # from the saved ratio. Target/limit deltas and the planner
                        # now use the same threshold and ratio as goal observation.
                        # This is a calculation value, never a new vehicle reading.
                        calculation = replace(snapshot, battery_kwh=replace(snapshot.battery_kwh,
                            value=goal.soc * allocation_per_pp / (1 + cfg.margin), unit="kWh", measured_at=None))
                        need = demand(cfg, calculation, target, now)
                        row["goal_and_budget_aligned"] = True
                        row["estimated_ac_kwh_per_soc_point"] = allocation_per_pp
                estimated = need.needed_kwh
                if request and not request.terminal:
                    controlled = self.control.owns(vehicle_id)
                    if request.target_km != target or request.departure != departure:
                        old_need = demand(cfg, calculation, request.target_km, now)
                        request.set_target(target, departure, need, old_need, allow_estimated=controlled)
                    if controlled and request.anchor_signature and request.anchor_need is not None and request.anchor_signature[3] != calculation.limit_soc.value:
                        old_limit = request.anchor_signature[3]
                        if old_limit is not None:
                            old_need = demand(cfg, replace(calculation, limit_soc=replace(calculation.limit_soc, value=old_limit)), target, now)
                            request.anchor_need += need.needed_kwh - old_need.needed_kwh
                            request.anchor_signature = (*request.anchor_signature[:3], calculation.limit_soc.value)
                    accounting_meter = meter if meter is not None else request.last_meter if controlled and shared.get("charger_fault_recovery") else None
                    if meter is None and accounting_meter is not None:
                        row["meter_credit_delayed"] = True
                    estimated_value = request.update(now, calculation, need, accounting_meter, cfg.droop_pp,
                                                     meter_id=shared.get("meter_entity"), allow_estimated=controlled, goal=goal,
                                                     metered_through=meter_observation.received_at if idle_mode == "Smart" else None)
                    if estimated_value is not None:
                        estimated = estimated_value
                    if request.terminal and request.source_token:
                        self.suppressed_token = request.source_token
                        active = None
                prediction = self._plan(now,departure,estimated,need.band_kwh if need.source_fresh else 0,rows,planning_power,request,export_known)
                prediction_data = prediction.as_dict()
                if not export_known and prediction.expected_solar_kwh > 0:
                    prediction_data["cost"] = None
                    prediction_data["green_cost"] = None
                phase = request.phase if request else "idle"
                reason = request.reason if request else "advice_only_no_request"
                if request and not request.terminal and phase == "scheduled" and prediction.reason == "small_remainder_within_tolerance":
                    request.accept_tolerance(snapshot.soc.value)
                    phase, reason = "within_tolerance", prediction.reason
                elif request and not request.terminal and phase == "scheduled" and prediction.mode == "Manual":
                    phase, reason = "would_boost", prediction.reason
                eligible = bool(request and not request.terminal and (need.source_fresh or self.control.owns(vehicle_id)) and estimated_value is not None and phase in {"scheduled", "would_boost"}) if request else False
                row.update({"target_km": target, "departure": departure, "demand": asdict(need), "plan": prediction_data, "plan_provisional": not need.source_fresh or prediction.early_threshold_active, "eligible_for_boost": eligible, "would_control_mode": prediction.mode if eligible else idle_mode, "phase": phase, "reason": reason, "session": request.as_dict() if request else None, "warnings": list(dict.fromkeys([*need.warnings, *price_warnings, *prediction.warnings]))})
                if len(native_candidates) > 1 and vehicle_id in native_candidates:
                    row["warnings"].append("native_vehicle_identity_ambiguous")
                native_plan = state(self.hass, profile.get("native_plan_entity"))
                if native_plan:
                    row["comparison"] = {"native_mode": native_plan.attributes.get("control_mode"), "preview_mode": prediction.mode, "native_needed_kwh": native_plan.attributes.get("estimated_kwh"), "native_updated_at": native_plan.attributes.get("updated_at"), "same_mode": native_plan.attributes.get("control_mode") == prediction.mode}
            except (ValueError, TypeError) as exc:
                ended = bool(request and request.terminal)
                row.update({"phase": request.phase if ended else "waiting_data", "reason": request.reason if ended else str(exc), "warnings": list(dict.fromkeys([str(exc), *price_warnings])), "plan": None, "session": request.as_dict() if request else None})
                # A temporary missing vehicle value cannot erase an owned
                # allowance or require a new VW update after an HA restart.
                if planning_power is not None and request and self.control.owns(vehicle_id) and request.observe_connection(now, snapshot, trust_attachment=True) and meter is not None and request.meter_id == shared.get("meter_entity"):
                    remaining = request.consume_meter(meter)
                    if remaining is not None:
                        prediction = self._plan(now,request.departure,remaining,0,rows,planning_power,request,export_known)
                        row.update(phase=request.phase, reason=request.reason, target_km=request.target_km, departure=request.departure, plan=prediction.as_dict(), eligible_for_boost=request.phase == "scheduled", would_control_mode=prediction.mode if request.phase == "scheduled" else idle_mode, session=request.as_dict())
            result["vehicles"][vehicle_id] = row
        result["active_vehicle"] = next((s.vehicle_id for s in self.sessions.values() if not s.terminal), None)
        await self._save()
        return result

    def _limit_key(self, vehicle_id: str) -> tuple[str, str, str, float, float] | None:
        profile = self.profiles.get(vehicle_id, {})
        plug = state(self.hass, self.entry.data.get("plug_entity"))
        cable = state(self.hass, profile.get("cable_entity"))
        connection = self.control._connection_id()
        if (plug and plug.state == "on" and cable and cable.state == "on" and connection
                and not self.other_vehicle_connected(vehicle_id)):
            return (vehicle_id, connection, profile.get("limit_entity", ""),
                    plug.last_changed.timestamp(), cable.last_changed.timestamp())
        return None

    def limit_armed(self, vehicle_id: str) -> bool:
        return bool(self._raise_once and self._raise_once == self._limit_key(vehicle_id))

    def arm_limit(self, vehicle_id: str) -> None:
        """Permission never outlives this plug, a Stop or a master change."""
        key = self._limit_key(vehicle_id)
        if not key or not self.control.enabled or self._lock.locked():
            raise ValueError("Sluit de auto aan en wacht tot AdaptiveCharge klaar is.")
        if not self.control.vehicle_actuator(vehicle_id, "limit_entity", "number"):
            raise ValueError("Kies een instelbare laadlimiet van dezelfde auto.")
        self._raise_once = key
        self.async_update_listeners()

    def disarm_limit(self, vehicle_id: str | None = None) -> None:
        if self._raise_once and (vehicle_id is None or self._raise_once[0] == vehicle_id):
            self._raise_once = None
            self.async_update_listeners()

    async def async_preview_action(self, action: str, vehicle_id: str, data: dict[str, Any]) -> None:
        """Change own commands; the optional executor alone can actuate afterward."""
        if action == "stop":
            self.disarm_limit()
        if action == "stop" and self.control.owns(vehicle_id, terminal=True):
            await self.async_control_stop(vehicle_id)
            return
        if action == "stop" and self.control.price_charge and vehicle_id in self.profiles:
            self.control.interrupt_idle_start(stop=True)
        async with self._lock:
            await self.control.drain_events()
            if action not in {"start", "stop", "set_target", "follow_helpers"}:
                raise ValueError("Unknown preview action")
            if vehicle_id not in self.profiles:
                raise ValueError("Unknown preview vehicle")
            overrides = dict(self.values.get(vehicle_id, {}))
            if action == "follow_helpers":
                overrides.pop("target_km", None)
                overrides.pop("departure", None)
                candidate = {**self.profiles[vehicle_id], **overrides}
                try:
                    self.target(candidate)
                    self.departure(candidate)
                except ValueError as exc:
                    raise ValueError("No valid bound target/departure helper to follow") from exc
            if "target_range_km" in data:
                value = finite(data["target_range_km"])
                if value is None or not 0 < value <= 2000:
                    raise ValueError("Invalid target range")
                overrides["target_km"] = value
            if "departure" in data:
                parsed = None if data["departure"] in (None, "now") else local_time(data["departure"], self.hass.config.time_zone)
                if parsed is None and data["departure"] not in (None, "now"):
                    raise ValueError("Invalid departure")
                overrides["departure"] = parsed
            if "droop_pp" in data:
                value = finite(data["droop_pp"])
                if value is None or not 0.1 <= value <= 10:
                    raise ValueError("Invalid droop percentage points")
                overrides["droop_pp"] = value
            if action == "start":
                now = dt_util.utcnow().timestamp()
                shared = dict(self.entry.data)
                cable_identity = uses_plug_identity(shared)
                await self._process_cable_events(now, shared)
                authority_snapshot = self.control.validate_start(vehicle_id)
                profile = {**self.profiles[vehicle_id], **overrides}
                snapshot = vehicle_snapshot(self.hass, profile, shared)
                if snapshot.connected is not True and not (self.control.enabled and snapshot.shared_connected is True and snapshot.connection_id):
                    raise ValueError("Preview start requires selected vehicle connection")
                target, departure = self.target(profile), self.departure(profile)
                arm = self._raise_once if self.limit_armed(vehicle_id) else None
                original = state(self.hass, profile.get("limit_entity"))
                self.generation += 1
                existing = self.sessions.get(vehicle_id)
                if existing and not existing.terminal and (snapshot.connection_id is None or existing.connection_id == snapshot.connection_id or cable_identity):
                    # Repeated Start on this connection isn't a fresh energy allowance.
                    if snapshot.connection_id and existing.connection_id != snapshot.connection_id:
                        if self.control.owns(vehicle_id):
                            self.control.refresh_attachment_token(snapshot.connection_id)
                        existing.refresh_charger_token(snapshot.connection_id)
                    existing.connection_gap_since = None
                    existing.generation = self.generation
                    existing.source_token = None
                else:
                    for request in self.sessions.values():
                        if not request.terminal:
                            request.stop("replaced_by_preview_request")
                    self.sessions[vehicle_id] = Session(vehicle_id, self.generation, snapshot.connection_id, dt_util.utcnow().timestamp(), target, departure)
                    self.sessions[vehicle_id].reference_values = existing.reference_values if existing and existing.reference_values else self.references.get(vehicle_id)
                    self.sessions[vehicle_id].reference_measured_at = existing.reference_measured_at if existing else self.reference_times.get(vehicle_id)
            elif action == "stop":
                if not any(not s.terminal for s in self.sessions.values()) or self.control.owns(vehicle_id,terminal=True):
                    self.control.block_idle_for_connection(user_stop=True)
                request = self.sessions.get(vehicle_id)
                native, token = self._native()
                if native and native.get("v") == self.profiles[vehicle_id]["kind"]:
                    self.suppressed_token = token
                if request:
                    if request.source_token:
                        self.suppressed_token = request.source_token
                    request.stop()
                self.generation += 1
            self.values[vehicle_id] = overrides
            if action == "start":
                self.control.assign_authority(vehicle_id, authority_snapshot)
                if authority_snapshot is not None and self.entry.data.get("enphase_profile") == AI_OPTIMISATION:
                    self._seed_ai_budget(vehicle_id, authority_snapshot)
            await self._save(immediate=True)
            if action == "start":
                authorised = arm and self._raise_once is arm and self.limit_armed(vehicle_id)
                self.disarm_limit()
                if authorised and authority_snapshot is not None:
                    await self.control.raise_for_start(vehicle_id, target, original)
        await self.async_request_refresh()

    def _seed_ai_budget(self, vehicle_id: str, snapshot: VehicleSnapshot) -> None:
        """Link the starting car estimate to the meter before Slim can advance it."""
        request = self.sessions[vehicle_id]
        if request.anchor_meter is not None or request.origin_meter is None:
            return
        profile = self.profile(vehicle_id)
        cfg = self._config(vehicle_id, profile)
        now = dt_util.utcnow().timestamp()
        try:
            need = demand(cfg, snapshot, self.target(profile), now)
        except ValueError:
            return  # The normal observation path may still use a saved reference.
        request.update(now, snapshot, need, request.origin_meter, cfg.droop_pp,
                       meter_id=self.entry.data.get("meter_entity"), allow_estimated=True)
