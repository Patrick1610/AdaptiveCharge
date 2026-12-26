"""Enphase AI uses one measured energy ledger across both charger modes."""

from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock
import asyncio

import pytest
from homeassistant.core import Context, Event
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.adaptive_charge_preview.const import AI_OPTIMISATION
from custom_components.adaptive_charge_preview.coordinator import PreviewCoordinator
from custom_components.adaptive_charge_preview.core.models import Tariff
from .test_control import close, controlled, fast_feedback, tick


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [60, 143])
async def test_late_off_releases_same_request_for_next_block(tmp_path, delay):
    hass, c, v, calls = await controlled(tmp_path, ai=True, cable_identity=True)
    try:
        await tick(c, 4)
        request = c.sessions[v]
        identity = (request.generation, request.connection_id, request.origin_meter)

        async def delayed_off(call):
            calls.append(("switch", "off"))
            hass.states.async_set("sensor.hw_power", 6, {"unit_of_measurement": "W"})

        hass.services.async_register("switch", "turn_off", delayed_off)
        narrow_request(c, v)
        set_meter(hass, 102)
        object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data, "price_entity": "sensor.price"}))
        t = int(datetime.now(timezone.utc).timestamp() // 900) * 900
        def block(cheap):
            hass.states.async_set("sensor.price", .1 if cheap else .9, {"data": [
                {"time": t + 900*i, "price": (.1 if i < 12 else .9) if cheap else (.9 if i < 3 else .12)}
                for i in range(24)]})
        block(False)
        await tick(c)
        assert c.control.pending["kind"] == "stop"
        c.control.pending["sent"] -= delay
        await tick(c)
        if delay > 120:
            assert c.control.fault == "actuator_feedback_timeout"
            hass.states.async_set("switch.ev_charger", "off")
            await tick(c)
            assert c.control.fault and c.control.pending["kind"] == "stop"
        hass.states.async_set("switch.ev_charger", "off")
        hass.states.async_set("binary_sensor.ev_charging", "off")
        hass.states.async_set("sensor.hw_power", 5.7, {"unit_of_measurement": "W"})
        await tick(c, 4)
        assert not c.control.fault and c.control.status == "smart_confirmed"
        assert calls.count(("switch", "on")) == 1
        block(True)
        await tick(c, 5)
        assert calls.count(("switch", "on")) == 2
        assert identity == (request.generation, request.connection_id, request.origin_meter)
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_manual_rate_learning_is_scoped_bounded_and_independent(tmp_path):
    hass, c, v, calls = await controlled(tmp_path, ai=True, cable_identity=True)
    try:
        await tick(c, 4)
        now = datetime.now(timezone.utc).timestamp()
        c.control.grant["manual_since"] = now - 200
        for offset, kw in [(90, 7.1), (90, 3.2), (60, 7.2), (30, 11)]:
            c._sample_delivery(v, {"received_at":now-offset, "kw":kw}, now)
        capacity = c._capacity(v, c.profile(v))
        assert capacity["sample_count"] == 3 and c.planning_power(v) == 7.2
        assert c._capacity(v, {**c.profile(v), "planning_power_kw": 5})["power_kw"] == 5
        await c.async_preview_action("start", v, {})
        assert c.planning_power(v) == 11
        assert calls.count(("switch", "on")) == 1
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_phase_feedback_uses_only_the_selected_power_meter(tmp_path):
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from custom_components.adaptive_charge_preview.sources import charger_phase_currents
    hass, c, _, calls = await controlled(tmp_path, ai=True)
    try:
        hass.config_entries._entries[c.entry.entry_id] = c.entry
        registry = er.async_get(hass)
        for label in ("charger", "house"):
            device = dr.async_get(hass).async_get_or_create(config_entry_id=c.entry.entry_id,
                                                            identifiers={("homewizard", label)})
            for field, value in (("power", 7100), ("current_phase_1", 15),
                                 ("current_phase_2", 0), ("current_phase_3", 15.4)):
                item = registry.async_get_or_create("sensor", "homewizard", label + field,
                        suggested_object_id=label + "_" + field, device_id=device.id, translation_key=field)
                hass.states.async_set(item.entity_id, value, {"unit_of_measurement": "A" if field != "power" else "W"})
        now = datetime.now(timezone.utc).timestamp()
        assert charger_phase_currents(hass, "sensor.charger_power", now) == [15, 0, 15.4]
        assert charger_phase_currents(hass, "sensor.charger_power", now + 600) is None
        hass.states.async_set("sensor.charger_current_phase_2", "unavailable")
        assert charger_phase_currents(hass, "sensor.charger_power", now) is None
        assert not calls
    finally:
        await close(hass, c)


def set_meter(hass, kwh):
    hass.states.async_set("sensor.iq_energy", kwh, {"unit_of_measurement": "kWh"})


def narrow_request(c, vehicle):
    """Plan a future fallback block without replacing the order or its meter anchor."""
    departure = (datetime.now(timezone.utc) + timedelta(hours=5)).timestamp()
    c.values[vehicle]["departure"] = departure
    c.sessions[vehicle].set_departure(departure)


@pytest.mark.asyncio
@pytest.mark.parametrize("economic", [False, True])
async def test_ai_plans_full_remaining_energy_despite_solar_forecast(tmp_path, economic):
    hass, c, vehicle, _ = await controlled(tmp_path, ai=True)
    try:
        object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data, "economic_enabled": economic}))
        now = datetime.now(timezone.utc).timestamp()
        tariffs = [Tariff(now, now + 3600, 0.35, 0.10, 10), Tariff(now + 3600, now + 7200, 0.15, 0.10, 10)]
        result = c._plan(now, now + 7200, 5, 0, tariffs, 11, c.sessions[vehicle], True)
        assert result.mode == "Smart"
        assert result.windows[0].start >= now + 3600
        assert sum(window.kwh for window in result.windows) == pytest.approx(5)
        assert result.expected_solar_kwh == 0
        assert result.green_windows == result.pause_windows == ()
        assert result.cost == pytest.approx(0.75)
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_credits_smart_before_first_tick_and_preserves_credit_across_handoff(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True)
    try:
        narrow_request(c, vehicle)
        set_meter(hass, 102)
        await tick(c)
        request = c.sessions[vehicle]
        initial = request.anchor_need
        assert request.origin_meter == request.anchor_meter == 100
        assert request.remaining_kwh == pytest.approx(initial - 2)
        assert calls == []
        c.values[vehicle]["departure"] = None
        await tick(c, 3)
        assert calls == [("mode", "Manual"), ("switch", "on")]
        set_meter(hass, 103)
        narrow_request(c, vehicle)
        await tick(c, 3)
        assert calls[-2:] == [("switch", "off"), ("mode", "Smart")]
        set_meter(hass, 105)
        result = await tick(c, 3)
        assert request.remaining_kwh == pytest.approx(initial - 5)
        row = result["vehicles"][vehicle]
        assert sum(w["kwh"] for w in row["plan"]["windows"]) == pytest.approx(initial - 5)
        assert calls.count(("mode", "Smart")) == 1
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_historical_last_session_cannot_cancel_the_next_planned_block(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True, cable_identity=True)
    try:
        now = datetime.now(timezone.utc).timestamp()
        first_quarter = int(now // 900) * 900
        old_session = "sensor.iq_ev_charger_last_session"
        hass.states.async_set(old_session, 0, {"plugged_in_at": "2026-11-25T21:54:43+01:00"})
        await tick(c, 3)
        assert calls == [("mode", "Manual"), ("switch", "on")]

        object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data, "price_entity": "sensor.price"}))
        narrow_request(c, vehicle)
        hass.states.async_set("sensor.price", .9, {"data": [
            {"time": first_quarter + index * 900, "price": .9 if index < 3 else .12}
            for index in range(24)
        ]})
        hass.states.async_set("binary_sensor.tesla_cable", "unknown")
        set_meter(hass, 102)
        await tick(c, 3)
        assert calls[-2:] == [("switch", "off"), ("mode", "Smart")]
        request = c.sessions[vehicle]
        original = (request.generation, request.connection_id, request.origin_meter, request.remaining_kwh)

        hass.states.async_set(old_session, 31.75, {
            "plugged_in_at": "2026-11-25T11:18:11+01:00", "plugged_out_at": "2026-11-25T21:54:27+01:00"
        })
        await tick(c, 2)
        assert not request.terminal
        assert (request.generation, request.connection_id, request.origin_meter, request.remaining_kwh) == original

        # A replan selects the current quarter using the same active request.
        hass.states.async_set("sensor.price", .10, {"data": [
            {"time": first_quarter + index * 900, "price": .1 if index < 12 else .9}
            for index in range(24)
        ]})
        await tick(c, 3)
        assert calls[-2:] == [("mode", "Manual"), ("switch", "on")]
        assert hass.states.is_state("binary_sensor.ev_charging", "on")
        assert request.generation == original[0] and request.origin_meter == original[2]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_explicit_other_vehicle_start_transfers_the_shared_cable_once(tmp_path):
    hass, c, first_vehicle, calls = await controlled(tmp_path, ai=True, cable_identity=True)
    try:
        subentry = c.entry.subentries[first_vehicle]
        second = ConfigSubentry(
            data=MappingProxyType({**subentry.data, "cable_entity": "binary_sensor.other_car"}),
            subentry_type="vehicle", title="Other car", unique_id="other",
        )
        object.__setattr__(c.entry, "subentries", MappingProxyType({first_vehicle: subentry, second.subentry_id: second}))
        await tick(c, 3)
        assert c.control.owned_manual and c.control.pending is None
        set_meter(hass, 103)
        first_request = c.sessions[first_vehicle]
        handoff = {"target_range_km": 250, "departure": "now"}
        hass.states.async_set("binary_sensor.other_car", "off")
        with pytest.raises(ValueError, match="confirm_vehicle_change_at_charger"):
            await c.async_preview_action("start", second.subentry_id, handoff)
        assert c.control.owns(first_vehicle) and not first_request.terminal
        hass.states.async_set("binary_sensor.other_car", "on")
        with pytest.raises(ValueError, match="confirm_vehicle_change_at_charger"):
            await c.async_preview_action("start", second.subentry_id, handoff)
        hass.states.async_set("binary_sensor.tesla_cable", "unknown")
        await c.async_preview_action("start", second.subentry_id, handoff)
        await tick(c, 3)
        replacement = c.sessions[second.subentry_id]
        assert first_request.terminal and first_request.reason == "replaced_by_preview_request"
        assert not replacement.terminal and c.control.owns(second.subentry_id)
        assert replacement.origin_meter == 103 and replacement.connection_id == first_request.connection_id
        assert calls == [("mode", "Manual"), ("switch", "on")]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmation", ["vehicle", "explicit_start"])
async def test_unknown_cable_after_restart_preserves_budget_until_same_car_is_confirmed(tmp_path, confirmation):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True, cable_identity=True)
    reloaded = None
    try:
        narrow_request(c, vehicle)
        set_meter(hass, 102)
        await tick(c, 2)
        request = c.sessions[vehicle]
        before = (request.generation, request.origin_meter, request.remaining_kwh)
        saved = c._store_data()
        await c.async_shutdown()
        hass.states.async_set("binary_sensor.evse_plug", "unavailable")
        hass.states.async_set("binary_sensor.tesla_cable", "off")
        reloaded = PreviewCoordinator(hass, c.entry)
        reloaded.store.async_load = AsyncMock(return_value=saved)
        reloaded.store.async_save = AsyncMock()
        reloaded.store.async_delay_save = Mock()
        reloaded.async_request_refresh = AsyncMock()
        await reloaded.async_initialize()
        reloaded.values[vehicle]["departure"] = None
        await tick(reloaded)
        assert not reloaded.sessions[vehicle].terminal
        hass.states.async_set("binary_sensor.evse_plug", "on")
        await tick(reloaded, 3)
        restored = reloaded.sessions[vehicle]
        assert not restored.terminal and restored.connection_gap_since is not None
        assert (restored.generation, restored.origin_meter, restored.remaining_kwh) == before
        assert calls == []

        if confirmation == "vehicle":
            hass.states.async_set("binary_sensor.tesla_cable", "on")
            hass.states.async_set("sensor.car_capture", datetime.now(timezone.utc).isoformat())
        else:
            await reloaded.async_preview_action("start", vehicle, {"departure": "now"})
        await tick(reloaded, 3)
        assert restored.connection_gap_since is None
        assert restored.generation == before[0] + (confirmation == "explicit_start")
        assert (restored.origin_meter, restored.remaining_kwh) == before[1:]
        assert calls == [("mode", "Manual"), ("switch", "on")]

        hass.states.async_set("binary_sensor.evse_plug", "off")
        hass.states.async_set("binary_sensor.evse_plug", "on")
        await hass.async_block_till_done()
        await tick(reloaded, 2)
        assert restored.terminal and restored.reason == "physical_charger_unplug_edge"
        assert calls.count(("switch", "on")) == 1
    finally:
        if reloaded:
            await reloaded.async_shutdown()
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["plug_report", "charger_connectivity", "entry_reload", "legacy_entry_reload"])
async def test_cable_recovery_with_unchanged_vehicle_cable_state(tmp_path, interruption):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True, cable_identity=True)
    reloaded = None
    try:
        narrow_request(c, vehicle)
        set_meter(hass, 102)
        await tick(c, 2)
        request = c.sessions[vehicle]
        original = (request.generation, request.origin_meter, request.remaining_kwh)
        saved = c._store_data()
        connectivity = "binary_sensor.evse_connectivity"
        if interruption == "charger_connectivity":
            object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data, "charger_connectivity_entity": connectivity}))
            saved["control"]["grant"]["binding"] = c.control._binding(vehicle)
            hass.states.async_set(connectivity, "on")
        elif interruption == "legacy_entry_reload":
            legacy = "sensor.iq_ev_charger_last_session"
            saved["sessions"][vehicle]["connection_id"] = saved["control"]["grant"]["connection_id"] = "legacy-connection"
            saved["control"]["grant"]["binding"].update(connection_entity=legacy, connection_attribute="plugged_in_at")
            hass.states.async_set(legacy, 0, {"plugged_in_at": "historical-record"})
        await c.async_shutdown()
        reloaded = PreviewCoordinator(hass, c.entry)
        reloaded.store.async_load = AsyncMock(return_value=saved)
        reloaded.store.async_save = AsyncMock()
        reloaded.store.async_delay_save = Mock()
        reloaded.async_request_refresh = AsyncMock()
        await reloaded.async_initialize()
        restored = reloaded.sessions[vehicle]
        if interruption in {"charger_connectivity", "plug_report"}:
            entity_id = connectivity if interruption == "charger_connectivity" else "binary_sensor.evse_plug"
            hass.states.async_set(entity_id, "unavailable")
            await hass.async_block_till_done()
            await tick(reloaded, 2)
            assert not restored.terminal and restored.connection_gap_since
            hass.states.async_set(entity_id, "on")
            await hass.async_block_till_done()
        await tick(reloaded)
        old_cable = hass.states.get("binary_sensor.tesla_cable")
        hass.states.async_set("binary_sensor.tesla_cable", "on")
        assert hass.states.get("binary_sensor.tesla_cable").last_changed == old_cable.last_changed
        hass.states.async_set("sensor.car_capture", datetime.now(timezone.utc).isoformat())
        reloaded.values[vehicle]["departure"] = None
        await tick(reloaded, 3)
        assert (restored.generation, restored.origin_meter, restored.remaining_kwh) == original
        assert restored.connection_gap_since is None
        assert calls == [("mode", "Manual"), ("switch", "on")]
    finally:
        if reloaded:
            await reloaded.async_shutdown()
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_requested", [False, True])
async def test_car_swap_without_charger_edge_respects_a_prior_stop(tmp_path, stop_requested):
    hass, c, first, calls = await controlled(tmp_path, ai=True, cable_identity=True)
    try:
        subentry = c.entry.subentries[first]
        second = ConfigSubentry(data=MappingProxyType({**subentry.data, "cable_entity": "binary_sensor.other_car"}),
                                subentry_type="vehicle", title="Other car", unique_id="other")
        object.__setattr__(c.entry, "subentries", MappingProxyType({first: subentry, second.subentry_id: second}))
        first_request = c.sessions[first]
        await tick(c, 3)
        # An out-of-order older vehicle edge cannot revoke the current grant.
        old_capture = datetime.fromtimestamp(first_request.started_at - 60, timezone.utc).isoformat()
        hass.states.async_set("binary_sensor.tesla_cable", "off", {"measured_at": old_capture})
        hass.states.async_set("binary_sensor.other_car", "on")
        await hass.async_block_till_done()
        await tick(c)
        assert not first_request.terminal
        handoff = {"target_range_km": 250, "departure": "now"}
        if stop_requested:
            await c.async_preview_action("stop", first, {})
            await tick(c, 3)
            assert c.control.ai_stop_latched
            with pytest.raises(ValueError, match="confirm_vehicle_change_at_charger"):
                await c.async_preview_action("start", second.subentry_id, handoff)
        hass.states.async_set("binary_sensor.tesla_cable", "on")
        capture = (datetime.now(timezone.utc) + timedelta(seconds=15)).isoformat()
        hass.states.async_set("binary_sensor.tesla_cable", "off", {"measured_at": capture})
        hass.states.async_set("switch.ev_charger", "off")
        hass.states.async_set("sensor.hw_power", 0, {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        await tick(c)
        assert first_request.terminal
        assert first_request.reason == ("explicit_stop" if stop_requested else "vehicle_disconnected")
        assert c.control.grant["ai_detached"] and not c.control.ai_stop_latched
        await c.async_preview_action("start", second.subentry_id, handoff)
        await tick(c, 3)
        assert c.control.owns(second.subentry_id)
        assert c.sessions[second.subentry_id].connection_id == first_request.connection_id
        assert calls.count(("switch", "on")) == 2
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_goal_allows_smart_but_stop_blocks_it_even_after_reload(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True)
    reloaded = None
    try:
        await tick(c, 3)
        hass.states.async_set("sensor.tesla_soc", 64, {"unit_of_measurement": "%"})
        hass.states.async_set("sensor.tesla_range", 256, {"unit_of_measurement": "km"})
        hass.states.async_set("sensor.tesla_energy", 44.8, {"unit_of_measurement": "kWh"})
        hass.states.async_set("sensor.car_capture", datetime.now(timezone.utc).isoformat())
        set_meter(hass, 112)
        await tick(c, 4)
        assert c.sessions[vehicle].phase == "watching"
        assert calls[-2:] == [("switch", "off"), ("mode", "Smart")]
        set_meter(hass, 113)
        hass.states.async_set("sensor.hw_power", 4100, {"unit_of_measurement": "W"})
        hass.states.async_set("switch.ev_charger", "on")
        await tick(c, 2)
        assert calls[-1] == ("mode", "Smart")
        await c.async_preview_action("stop", vehicle, {})
        await tick(c, 3)
        assert calls[-1] == ("switch", "off")
        assert c.control.status == "ai_stop_confirmed"

        saved = c._store_data()
        await c.async_shutdown()
        reloaded = PreviewCoordinator(hass, c.entry)
        reloaded.store.async_load = AsyncMock(return_value=saved)
        reloaded.store.async_save = AsyncMock()
        reloaded.store.async_delay_save = Mock()
        reloaded.async_request_refresh = AsyncMock()
        await reloaded.async_initialize()
        hass.states.async_set("sensor.hw_power", 4100, {"unit_of_measurement": "W"})
        hass.states.async_set("switch.ev_charger", "on")
        await tick(reloaded, 3)
        assert calls[-2:] == [("switch", "off"), ("switch", "off")]
        assert calls.count(("mode", "Smart")) == 1
        assert reloaded.sessions[vehicle].terminal
    finally:
        if reloaded:
            await reloaded.async_shutdown()
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_hard_energy_cap_also_stops_smart_with_unknown_selector(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True, unknown_selector=True)
    try:
        narrow_request(c, vehicle)
        c.control.grant["max_kwh"] = 3
        await tick(c)
        assert calls == []
        hass.states.async_set("sensor.hw_power", 4200, {"unit_of_measurement": "W"})
        hass.states.async_set("switch.ev_charger", "on")
        set_meter(hass, 103)
        await tick(c, 3)
        assert calls == [("switch", "off")]
        assert c.control.fault == "command_energy_or_manual_time_cap"
        assert c.control.status == "ai_stop_confirmed"
        assert not c.control.owned_manual
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_can_start_using_smart_preference_when_selector_reads_unknown(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True, unknown_selector=True)
    try:
        await tick(c, 3)
        assert calls == [("mode", "Manual"), ("switch", "on")]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_never_recredits_energy_when_a_delayed_soc_update_arrives(tmp_path):
    hass, c, vehicle, _ = await controlled(tmp_path, ai=True)
    try:
        narrow_request(c, vehicle)
        await tick(c)
        request = c.sessions[vehicle]
        allowance = request.anchor_need
        capture = datetime.now(timezone.utc)
        set_meter(hass, 106)
        # HA can stamp both inputs at the same clock tick. This scenario needs
        # a meter report known to be newer than the subsequently delivered SOC.
        hass.states.get("sensor.iq_energy").last_reported = capture + timedelta(seconds=1)
        await tick(c)
        hass.states.async_set("sensor.tesla_soc", 53, {"unit_of_measurement": "%"})
        hass.states.async_set("sensor.tesla_range", 212, {"unit_of_measurement": "km"})
        hass.states.async_set("sensor.tesla_energy", 37.1, {"unit_of_measurement": "kWh"})
        hass.states.async_set("sensor.car_capture", capture.isoformat())
        await tick(c, 2)
        assert request.remaining_kwh == pytest.approx(allowance - 6)
        assert request.origin_meter == 100
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_first_meter_reset_cannot_increase_the_budget(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True)
    try:
        set_meter(hass, 5)
        await tick(c, 3)
        assert c.sessions[vehicle].terminal
        assert c.sessions[vehicle].reason == "energy_meter_regressed"
        assert calls == [("switch", "off")]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_unadvertised_smart_does_not_repeat_stop_while_idle(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True)
    try:
        await tick(c, 3)
        hass.states.async_set("select.ev_mode", "Manual", {"options": ["Green", "Manual"]})
        narrow_request(c, vehicle)
        result = await tick(c, 8)
        assert result["control_status"] == "smart_mode_unavailable"
        assert calls == [("mode", "Manual"), ("switch", "on"), ("switch", "off")]
        hass.states.async_set("select.ev_mode", "Manual", {"options": ["Smart", "Manual"]})
        await tick(c, 4)
        assert calls[-1] == ("mode", "Smart")
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_stop_reasserted_when_switch_reports_on_without_independent_power(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True)
    try:
        narrow_request(c, vehicle)
        await c.async_preview_action("stop", vehicle, {})
        await tick(c, 3)
        assert c.control.status == "ai_stop_confirmed"
        hass.states.async_set("sensor.hw_power", "unavailable")
        hass.states.async_set("switch.ev_charger", "on")
        await tick(c, 3)
        assert calls == [("switch", "off"), ("switch", "off")]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_stop_without_attachment_waits_for_safe_negative_control(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True)
    try:
        narrow_request(c, vehicle)
        hass.states.async_set("sensor.connection", "unavailable")
        await c.async_preview_action("stop", vehicle, {})
        await tick(c)
        assert c.control.status == "waiting_connection_to_confirm_ai_stop"
        assert calls == []
        hass.states.async_set("sensor.connection", "connection-a")
        await tick(c, 3)
        assert calls == [("switch", "off")]
        assert c.control.status == "ai_stop_confirmed"
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_native_takeover_survives_reload_after_stop(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True)
    reloaded = None
    try:
        narrow_request(c, vehicle)
        await c.async_preview_action("stop", vehicle, {})
        await tick(c, 3)
        c.control._service_seen(Event("call_service", {
            "domain": "enphase_ev", "service": "start_charging",
            "service_data": {"entity_id": "switch.ev_charger"},
        }, context=Context(user_id="user")))
        await tick(c, 2)
        assert c.control.fault == "external_mode_command_requires_new_start"
        saved = c._store_data()
        await c.async_shutdown()
        reloaded = PreviewCoordinator(hass, c.entry)
        reloaded.store.async_load = AsyncMock(return_value=saved)
        reloaded.store.async_save = AsyncMock()
        reloaded.store.async_delay_save = Mock()
        await reloaded.async_initialize()
        hass.states.async_set("sensor.hw_power", 4100, {"unit_of_measurement": "W"})
        hass.states.async_set("switch.ev_charger", "on")
        await tick(reloaded, 2)
        assert calls == [("switch", "off")]
    finally:
        if reloaded:
            await reloaded.async_shutdown()
        await close(hass, c)


@pytest.mark.asyncio
async def test_profile_change_requires_no_active_green_or_ai_request(tmp_path):
    hass, c, _, _ = await controlled(tmp_path)
    try:
        assert c.control.binding_change_blocked({**c.entry.data, "enphase_profile": AI_OPTIMISATION})
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_unplug_retires_latched_stop_even_if_charger_token_is_cached(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True)
    try:
        narrow_request(c, vehicle)
        await c.async_preview_action("stop", vehicle, {})
        await tick(c, 3)
        hass.states.async_set("binary_sensor.evse_plug", "off")
        await hass.async_block_till_done()
        await tick(c)
        assert c.control.grant["ai_detached"]
        assert "ai_stop_latched" not in c.control.grant
        hass.states.async_set("binary_sensor.evse_plug", "on")
        hass.states.async_set("switch.ev_charger", "on")
        hass.states.async_set("sensor.hw_power", 4100, {"unit_of_measurement": "W"})
        await tick(c, 3)
        assert calls == [("switch", "off")]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_first", [False, True])
async def test_ai_unplug_restores_an_owned_manual_mode_once(tmp_path, stop_first):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True, cable_identity=True)
    try:
        await tick(c, 3)
        assert calls == [("mode", "Manual"), ("switch", "on")]
        if stop_first:
            await c.async_preview_action("stop", vehicle, {})
            await tick(c, 3)
            assert calls[-1] == ("switch", "off")
            assert hass.states.is_state("select.ev_mode", "Manual")
            assert c.control.grant["manual_mode_owned"] and not c.control.owned_manual
        expected = [*calls, ("mode", "Smart")]
        hass.states.async_set("binary_sensor.evse_plug", "off")
        hass.states.async_set("switch.ev_charger", "off")
        await hass.async_block_till_done()
        if not stop_first:
            await tick(c)
            assert calls == expected[:-1]  # The independent meter still reports charging.
        hass.states.async_set("sensor.hw_power", 0, {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        await tick(c, 3)
        assert c.sessions[vehicle].terminal
        assert c.control.grant["ai_detached"]
        assert "unplug_restore" not in c.control.grant
        assert calls == expected

        hass.states.async_set("binary_sensor.evse_plug", "on")
        await hass.async_block_till_done()
        await tick(c, 3)
        assert c.sessions[vehicle].terminal and calls == expected
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["replug", "foreign", "external_mode"])
async def test_ai_unplug_rechecks_ownership_and_cable_before_smart_write(tmp_path, interrupt):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True, cable_identity=True)
    try:
        await tick(c, 3)
        expected = calls.copy()
        hass.states.async_set("binary_sensor.evse_plug", "off")
        hass.states.async_set("switch.ev_charger", "off")
        hass.states.async_set("sensor.hw_power", 0, {"unit_of_measurement": "W"})
        await hass.async_block_till_done()

        async def change_while_saving(data):
            cleanup = (c.control.grant or {}).get("unplug_restore")
            if not cleanup or cleanup["sent"] is None:
                return
            if interrupt == "replug":
                hass.states.async_set("binary_sensor.evse_plug", "on")
            elif interrupt == "foreign":
                hass.states.async_set("input_boolean.legacy_master", "on")
            else:
                c.control._service_seen(Event("call_service", {
                    "domain": "select", "service": "select_option",
                    "service_data": {"entity_id": "select.ev_mode", "option": "Manual"},
                }, context=Context(user_id="driver")))

        c.store.async_save.side_effect = change_while_saving
        await tick(c, 3)
        assert c.sessions[vehicle].terminal and calls == expected
        assert "unplug_restore" not in (c.control.grant or {})
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("ai", [False, True])
async def test_vehicle_departure_stops_owned_charging_without_authorizing_another_car(tmp_path, ai):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=ai, cable_identity=True)
    tracker = "device_tracker.test_car"
    unsub = async_track_state_change_event(hass, [tracker], c._source_changed)
    try:
        subentry = c.entry.subentries[vehicle]
        object.__setattr__(subentry, "data", MappingProxyType({**subentry.data, "home_entity": tracker}))
        hass.states.async_set(tracker, "home")
        await tick(c, 3)
        expected = calls.copy()
        assert expected == [("mode", "Manual"), ("switch", "on")]

        hass.states.async_set(tracker, "unavailable")
        await hass.async_block_till_done()
        await tick(c)
        assert not c.sessions[vehicle].terminal
        hass.states.async_set(tracker, "home")
        hass.states.async_set(tracker, "not_home", {"measured_at": "2020-01-01T00:00:00Z"})
        await hass.async_block_till_done()
        await tick(c)
        assert not c.sessions[vehicle].terminal
        hass.states.async_set(tracker, "home")
        hass.states.async_set(tracker, "Garage")
        await hass.async_block_till_done()
        await tick(c)
        assert not c.sessions[vehicle].terminal and calls == expected

        hass.states.async_set(tracker, "home")
        hass.states.async_set(tracker, "not_home")
        await hass.async_block_till_done()
        await tick(c, 3)
        assert c.sessions[vehicle].reason == "vehicle_departed"
        assert hass.states.is_state("binary_sensor.evse_plug", "on")
        if ai:
            assert c.control.ai_stop_latched
            assert not c.control.grant.get("ai_detached")
            assert calls == [*expected, ("switch", "off")]

            other = ConfigSubentry(
                data=MappingProxyType({**subentry.data, "home_entity": None, "cable_entity": "binary_sensor.other_car"}),
                subentry_type="vehicle", title="Other car", unique_id="other",
            )
            object.__setattr__(c.entry, "subentries", MappingProxyType({vehicle: subentry, other.subentry_id: other}))
            hass.states.async_set("binary_sensor.other_car", "on")
            with pytest.raises(ValueError, match="confirm_vehicle_change_at_charger"):
                await c.async_preview_action("start", other.subentry_id, {"departure": "now"})
            assert calls == [*expected, ("switch", "off")]
        else:
            assert calls == [*expected, ("switch", "off"), ("mode", "Green")]

        hass.states.async_set("binary_sensor.evse_plug", "off")
        hass.states.async_set("switch.ev_charger", "off")
        hass.states.async_set("sensor.hw_power", 0, {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        await tick(c, 3)
        assert calls == [*expected, ("switch", "off"), ("mode", "Smart" if ai else "Green")]
    finally:
        unsub()
        await close(hass, c)


@pytest.mark.asyncio
async def test_sent_unplug_smart_is_not_replayed_after_reload_or_replug(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True, cable_identity=True)
    reloaded = None
    try:
        await tick(c, 3)

        async def late_mode_feedback(call):
            calls.append(("mode", call.data["option"]))

        hass.services.async_register("select", "select_option", late_mode_feedback)
        hass.states.async_set("binary_sensor.evse_plug", "off")
        hass.states.async_set("switch.ev_charger", "off")
        hass.states.async_set("sensor.hw_power", 0, {"unit_of_measurement": "W"})
        await hass.async_block_till_done()
        await tick(c)
        expected = [("mode", "Manual"), ("switch", "on"), ("mode", "Smart")]
        assert calls == expected

        saved = c._store_data()
        await c.async_shutdown()
        reloaded = PreviewCoordinator(hass, c.entry)
        reloaded.store.async_load = AsyncMock(return_value=saved)
        reloaded.store.async_save = AsyncMock()
        reloaded.store.async_delay_save = Mock()
        reloaded.async_request_refresh = AsyncMock()
        await reloaded.async_initialize()
        hass.states.async_set("binary_sensor.evse_plug", "on")
        await hass.async_block_till_done()
        await tick(reloaded, 3)
        with pytest.raises(ValueError, match="finish_previous_cleanup_first"):
            await reloaded.async_preview_action("start", vehicle, {"departure": "now"})
        assert calls == expected and reloaded.sessions[vehicle].terminal

        hass.states.async_set("select.ev_mode", "Smart", {"options": ["Smart", "Manual"]})
        hass.states.async_set("sensor.ev_feedback", "Smart", {
            "requested_mode": None, "preferred_mode": "SMART_CHARGING", "effective_mode": "SMART_CHARGING",
        })
        hass.states.async_set("sensor.ev_report", datetime.now(timezone.utc).isoformat())
        await tick(reloaded)
        await reloaded.async_preview_action("start", vehicle, {"departure": "now"})
        assert calls == expected and not reloaded.sessions[vehicle].terminal
    finally:
        if reloaded:
            await reloaded.async_shutdown()
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_stop_cannot_latch_a_new_order_while_waiting_on_lock(tmp_path):
    hass, c, vehicle, calls = await controlled(tmp_path, ai=True)
    try:
        async with c._lock:
            stop = asyncio.create_task(c.async_control_stop(vehicle))
            await asyncio.sleep(0)
            assert c.control._stop_requested
            c.control.assign_authority(vehicle, c.control.validate_start(vehicle))
        await stop
        assert not c.sessions[vehicle].terminal
        assert "ai_stop_latched" not in c.control.grant
        await tick(c, 3)
        assert calls == [("mode", "Manual"), ("switch", "on")]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_loss_of_meter_uses_physical_upper_bound_not_planning_power(tmp_path):
    hass, c, vehicle, _ = await controlled(tmp_path, ai=True)
    try:
        object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data, "power_kw": 2}))
        grant = c.control.grant
        grant["max_kwh"] = 1
        c.control._assess_caps({"meter_kwh": None}, grant["cap_checked_at"] + 180)
        assert c.control.fault == "unmetered_energy_exposure_cap"
        assert grant["unmetered_exposure_kwh"] == pytest.approx(1.1)
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ai_first_vehicle_capture_after_start_keeps_later_meter_credit(tmp_path):
    hass, c, vehicle, _ = await controlled(tmp_path, ai=True)
    try:
        narrow_request(c, vehicle)
        request = c.sessions[vehicle]
        captured = datetime.now(timezone.utc)
        assert captured.timestamp() > request.started_at
        hass.states.async_set("sensor.car_capture", captured.isoformat())
        set_meter(hass, 101)
        await tick(c)
        assert request.anchor_meter == 100
        assert request.remaining_kwh == pytest.approx(request.anchor_need - 1)
    finally:
        await close(hass, c)
