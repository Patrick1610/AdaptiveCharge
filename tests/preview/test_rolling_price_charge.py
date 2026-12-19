"""Published price quarters and cable-only Enphase control."""

from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, patch

import pytest

from homeassistant.core import Context, Event, State
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.recorder import DATA_INSTANCE
from voluptuous import Invalid

from custom_components.adaptive_charge_preview.control import FEEDBACK_TIMEOUT
from custom_components.adaptive_charge_preview.coordinator import PreviewCoordinator
from custom_components.adaptive_charge_preview.core.economics import quarter_imports, rolling_import_policy
from custom_components.adaptive_charge_preview.core.models import Tariff
from custom_components.adaptive_charge_preview.price_history import recorded_import_quarters

from .test_control import close, controlled, tick

CHARGING_AMPS = "number.test_ev_amps"
AMP_ATTRIBUTES = {"unit_of_measurement": "A", "min": 6, "max": 16, "step": 1}


@pytest.mark.asyncio
async def test_seven_days_of_imports_survive_fourteen_daylight_splits(tmp_path):
    from custom_components.adaptive_charge_preview.sources import price_rows
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        now = datetime(2026, 12, 19, tzinfo=timezone.utc).timestamp()
        history = [{"time": now - i * 900, "price": .30} for i in range(672, 0, -1)]
        hass.states.async_set("sensor.price", .19, {"data": [*history, {"time": now, "price": .19}]})
        config = {**c.entry.data, "rolling_price_hours": 168, "export_contract": "zonneplan",
                  "zonneplan_tax_valid_until": "2026-12-31", "zonneplan_tax_eur_kwh": .11}
        object.__setattr__(c.entry, "data", MappingProxyType(config))

        def solar_event(_, event, day):
            return datetime(day.year, day.month, day.day, 7 if event == "sunrise" else 15, 38, tzinfo=timezone.utc)

        with patch("custom_components.adaptive_charge_preview.tariffs.get_astral_event_date", solar_event):
            raw = []
            rows, _ = price_rows(hass, config, now, imports=raw)
            assert len(quarter_imports(rows)) == 673 - 14
            assert len(quarter_imports(raw)) == 673
            policy = c.rolling_policy(now)
            assert policy["known_quarters"] == 672 and policy["requested_amps"] == 16
            c._price_history.clear()
            hass.states.async_set("sensor.price", .19, {"data": [*history[1:], {"time": now, "price": .19}]})
            assert c.rolling_policy(now)["requested_amps"] == 0
            assert not calls
    finally:
        await close(hass, c)


def test_full_rolling_window_excludes_the_current_quarter_and_accepts_negative_prices():
    quarter = 1_800_000_000
    prices = {start: -0.02 for start in range(quarter - 86400, quarter, 900)}
    now = quarter + 180
    assert rolling_import_policy({quarter: -.08}, prices, now, 24)["below_mean"]
    assert not rolling_import_policy({quarter: -.02}, prices, now, 24)["below_mean"]
    assert not rolling_import_policy({quarter: 0}, prices, now, 24)["below_mean"]
    assert rolling_import_policy({}, prices, now, 24)["current_eur_kwh"] is None
    prices.pop(quarter - 900)
    assert rolling_import_policy({quarter: -.08}, prices, now, 24)["mean_eur_kwh"] is None
    assert not quarter_imports([Tariff(quarter, quarter + 3600, .20, 0, 0)])
    assert not quarter_imports([Tariff(quarter, quarter + 900, .20, 0, 0),
                                Tariff(quarter + 100, quarter + 900, .30, 0, 0)])


@pytest.mark.parametrize("average,current,amps", [
    (.40, .40, 0), (.40, .39, 0), (.40, .36, 0), (.40, .359, 6), (.40, .28, 6), (.40, .279, 16),
    (-.04, -.04, 0), (-.04, -.05, 6), (-.04, -.044, 0), (-.04, -.052, 6), (-.04, -.053, 16), (0, -.01, 16),
])
def test_price_thresholds(average, current, amps):
    quarter = 1_800_000_000
    history = {start: average for start in range(quarter - 168 * 3600, quarter, 900)}
    assert rolling_import_policy({quarter: current}, history, quarter, 168)["requested_amps"] == amps


def prices(hass, current: float) -> None:
    quarter = int(datetime.now(timezone.utc).timestamp() // 900) * 900
    hass.states.async_set("sensor.price", current, {
        "data": [{"time": start, "price": .30} for start in range(quarter - 3600, quarter, 900)]
                + [{"time": quarter, "price": current}, {"time": quarter + 900, "price": current}],
    })


async def idle_charger(tmp_path, *, ai: bool):
    hass, coordinator, vehicle, calls = await controlled(tmp_path, ai=ai, cable_identity=True)
    coordinator.sessions.clear()
    coordinator.values.clear()
    coordinator.control.grant = None
    object.__setattr__(coordinator.entry, "data", MappingProxyType({
        **coordinator.entry.data, "price_entity": "sensor.price", "rolling_price_hours": 1,
    }))
    registry = er.async_get(hass)
    hass.config_entries._entries[coordinator.entry.entry_id] = coordinator.entry
    device = dr.async_get(hass).async_get_or_create(config_entry_id=coordinator.entry.entry_id,
                                                   identifiers={("enphase_ev", "test-iq-charger")})
    hass.states.async_remove("switch.ev_charger")
    registry.async_get_or_create("switch", "enphase_ev", "switch", suggested_object_id="ev_charger",
                                 device_id=device.id, translation_key="charging")
    hass.states.async_set("switch.ev_charger", "off")
    registry.async_get_or_create("number", "enphase_ev", "amps", suggested_object_id="test_ev_amps",
                                 device_id=device.id, translation_key="charging_amps")
    hass.states.async_remove("binary_sensor.ev_charging")
    registry.async_get_or_create("binary_sensor", "enphase_ev", "charging", suggested_object_id="ev_charging",
                                 device_id=device.id, translation_key="charging")
    hass.states.async_set("binary_sensor.ev_charging", "off")
    hass.states.async_set(CHARGING_AMPS, 16, AMP_ATTRIBUTES)

    async def enphase_start(call):
        assert call.data["entity_id"] == "switch.ev_charger"
        amps = call.data["charging_level"]
        calls.append(("capped_start", amps))
        hass.states.async_set("switch.ev_charger", "on", context=call.context)
        hass.states.async_set("binary_sensor.ev_charging", "on")
        hass.states.async_set(CHARGING_AMPS, amps, AMP_ATTRIBUTES)
        hass.states.async_set("sensor.hw_power", amps * 690, {"unit_of_measurement": "W"})

    async def enphase_stop(call):
        assert call.data["entity_id"] == "switch.ev_charger"
        calls.append(("switch", "off"))
        hass.states.async_set("switch.ev_charger", "off", context=call.context)
        hass.states.async_set("binary_sensor.ev_charging", "off")
        hass.states.async_set("sensor.hw_power", 0, {"unit_of_measurement": "W"})
        hass.states.async_set("sensor.ev_report", datetime.now(timezone.utc).isoformat())

    hass.services.async_register("enphase_ev", "start_charging", enphase_start)
    hass.services.async_register("switch", "turn_off", enphase_stop)
    assert coordinator.control._price_amps_source() is not None, list(registry.entities)
    return hass, coordinator, vehicle, calls


@pytest.mark.asyncio
@pytest.mark.parametrize("setting,expected", [(None, 6), (10, 10)])
async def test_reduced_current_is_set_before_manual_and_expensive_quarter_holds_outlet_off(tmp_path, setting, expected):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        if setting is not None:
            object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data, "rolling_reduced_amps": setting}))
        prices(hass, .25)
        await tick(c)
        assert calls == [("limit", expected)]
        await tick(c, 4)
        assert calls == [("limit", expected), ("mode", "Manual"), ("capped_start", expected)]
        prices(hass, .40)
        await tick(c, 5)
        assert calls[-2:] == [("switch", "off"), ("limit", 16)]
        assert c.control.price_charge["phase"] == "parked"
        prices(hass, .20)
        await tick(c, 4)
        assert calls[-1] == ("capped_start", 16)
        prices(hass, .24)
        await tick(c, 6)
        assert calls[-2:] == [("switch", "off"), ("capped_start", expected)]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_restart_replaces_the_old_eight_amp_lease_with_the_new_default(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        old_data = c.entry.data
        object.__setattr__(c.entry, "data", MappingProxyType({**old_data, "rolling_reduced_amps": 8}))
        prices(hass, .25)
        await tick(c, 4)
        assert calls[-1] == ("capped_start", 8)
        stored = c._store_data()
        await c.async_shutdown()
        object.__setattr__(c.entry, "data", old_data)
        c = PreviewCoordinator(hass, c.entry)
        c.store.async_load = AsyncMock(return_value=stored)
        c.store.async_save = AsyncMock()
        c.store.async_delay_save = Mock()
        c.async_request_refresh = AsyncMock()
        await c.async_initialize()
        result = await tick(c, 8)
        assert calls[-3:] == [("switch", "off"), ("limit", 16), ("capped_start", 6)]
        assert result["rolling_price_policy"]["reduced_amps"] == 6
        assert c.control.price_charge["amps"] == 6 and not c.sessions
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_overcurrent_from_manual_mode_auto_start_stops_then_retries_once(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        async def uncommanded_power(call):
            hass.states.async_set("switch.ev_charger", "on")
            hass.states.async_set("binary_sensor.ev_charging", "on")
            hass.states.async_set("sensor.hw_power", 11000, {"unit_of_measurement": "W"})
            hass.states.async_set("select.ev_mode", "Manual", {"options": ["Smart", "Manual"]})
            hass.states.async_set("sensor.ev_feedback", "Manual", {
                "requested_mode": None, "preferred_mode": "MANUAL_CHARGING", "effective_mode": "MANUAL_CHARGING",
            })
            hass.states.async_set("sensor.ev_report", datetime.now(timezone.utc).isoformat())

        hass.services.async_register("select", "select_option", uncommanded_power)
        prices(hass, .25)
        await tick(c, 8)
        assert calls == [("limit", 6), ("switch", "off"), ("limit", 16)]
        charge = c.control.price_charge
        assert charge["phase"] == "parked" and not c.control.idle_blocked
        assert c.control.price_charge_audit == "price_charge_amps_exceeded"
        assert charge["retry_after"] >= int(charge["sent"] // 900 + 1) * 900
        await tick(c, 4)
        assert not any(action == "capped_start" for action, _ in calls)
        charge["retry_after"] = 0  # Simulate the next eligible quarter.
        await tick(c, 3)
        assert calls.count(("capped_start", 6)) == 1
        hass.states.async_set("sensor.hw_power", 10000, {"unit_of_measurement": "W"})
        await tick(c, 6)
        assert c.control.idle_blocked and calls.count(("switch", "off")) == 2
        assert calls.count(("capped_start", 6)) == 1
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["stop", "sustained", "higher_price", "unknown_amps"])
async def test_no_retry_after_unsafe_peak_or_changed_conditions(tmp_path, event):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .25)
        await tick(c, 4)
        if event == "sustained":
            async def no_stop(call):
                calls.append(("switch", "off"))
            hass.services.async_register("switch", "turn_off", no_stop)
        hass.states.async_set("sensor.hw_power", 7300, {"unit_of_measurement": "W"})
        await tick(c)
        charge = c.control.price_charge
        assert calls[-1] == ("switch", "off") and "retry_after" in charge
        if event == "sustained":
            charge["surge_at"] -= 12
            hass.states.async_set("sensor.hw_power", 7400, {"unit_of_measurement": "W"})
            await tick(c)
            assert c.control.idle_blocked
            return
        await tick(c, 6)
        if event == "stop":
            await c.async_preview_action("stop", vehicle, {})
        elif event == "unknown_amps":
            hass.states.async_set(CHARGING_AMPS, "unavailable")
        else:
            prices(hass, .29)
        charge["retry_after"] = 0
        await tick(c, 4)
        assert calls.count(("capped_start", 6)) == 1
        assert hass.states.get("switch.ev_charger").state == "off"
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_capped_start_is_not_cancelled_when_a_new_report_still_shows_old_amps(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        # A reduced planning power does not establish a single-phase supply.
        object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data, "power_kw": 3.68, "rolling_reduced_amps": 8}))
        prices(hass, .20)
        await tick(c, 4)
        prices(hass, .40)
        await tick(c, 4)

        async def capped_start_with_stale_amps(call):
            calls.append(("capped_start", call.data["charging_level"]))
            hass.states.async_set("switch.ev_charger", "on", context=call.context)
            hass.states.async_set("binary_sensor.ev_charging", "on")
            hass.states.async_set("sensor.hw_power", 5530, {"unit_of_measurement": "W"})
            hass.states.async_set("sensor.ev_report", datetime.now(timezone.utc).isoformat())

        hass.services.async_register("enphase_ev", "start_charging", capped_start_with_stale_amps)
        prices(hass, .25)
        await tick(c, 6)
        assert calls[-1] == ("capped_start", 8)
        assert c.control.status == "price_charging"
        assert c.control.price_charge_audit == "price_charge_amps_readback_unconfirmed"
        assert not c.control.idle_blocked
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_queued_user_takeover_survives_an_already_retired_price_charge(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .20)
        await tick(c, 4)
        prices(hass, .40)
        await tick(c, 4)
        assert c.control.price_charge["phase"] == "parked"
        async with c._lock:
            c.control._service_seen(Event("call_service", {"domain": "switch", "service": "turn_on",
                "service_data": {"entity_id": "switch.ev_charger"}}, context=Context(user_id="operator")))
            assert c.control._events[-1]["takeover"]
            await c.control._retire_price_charge("price_charge_stopped")
        await hass.async_block_till_done()
        assert c.control.price_charge_audit == "price_charge_user_took_over"
        assert not c.control._events and c.control.idle_blocked
        assert calls[-1] == ("switch", "off")
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_no_start_without_same_charger_amps_or_when_enphase_still_reports_charging(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .25)
        hass.states.async_set(CHARGING_AMPS, "unavailable", AMP_ATTRIBUTES)
        await tick(c, 3)
        assert c.control.price_charge_audit == "price_charge_amps_unavailable"
        hass.states.async_set(CHARGING_AMPS, 16, AMP_ATTRIBUTES)
        hass.states.async_set("binary_sensor.ev_charging", "on")
        before = c.store.async_save.call_count
        await tick(c, 3)
        assert not calls
        assert c.store.async_save.call_count == before
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_fallback_power_alone_does_not_prove_overcurrent(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data,
                            "fallback_power_entity": "sensor.fallback_power"}))
        prices(hass, .25)
        await tick(c, 4)
        hass.states.async_set("sensor.hw_power", "unavailable")
        hass.states.async_set("sensor.fallback_power", 11, {"unit_of_measurement": "kW"})
        await tick(c, 4)
        assert calls[-1] == ("capped_start", 6)
        assert not c.control.idle_blocked
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_unsupported_capped_start_is_reported_once_and_stops(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        async def unsupported(call):
            calls.append(("rejected_start", call.data["charging_level"]))
            raise Invalid("charging_level unsupported")

        hass.services.async_register("enphase_ev", "start_charging", unsupported)
        prices(hass, .20)
        await tick(c, 10)
        assert calls == [("mode", "Manual"), ("rejected_start", 16), ("switch", "off")]
        assert c.control.price_charge_audit == "price_charge_service_contract_unavailable"
        assert c.control.idle_blocked
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_unconfirmed_amps_restore_is_not_repeated_and_cannot_prevent_unplug_handoff(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        async def unconfirmed(call):
            calls.append(("restore", call.data["value"]))

        prices(hass, .25)
        await tick(c, 4)
        hass.services.async_register("number", "set_value", unconfirmed)
        hass.states.async_set("binary_sensor.evse_plug", "off")
        await tick(c, 6)
        assert calls[-1] == ("restore", 16)
        c.control.price_charge["restore_since"] -= FEEDBACK_TIMEOUT + 1
        await tick(c, 6)
        assert calls.count(("restore", 16)) == 1
        assert calls[-1] == ("mode", "Smart")
        assert c.control.price_charge is None
        assert c.control.price_amps_audit == {"reason": "price_charge_amps_restore_timeout",
            "entity_id": CHARGING_AMPS, "written_amps": 6, "previous_amps": 16}
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_user_current_change_yields_mode_without_overwriting_their_setting(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .25)
        await tick(c, 4)
        await hass.services.async_call("number", "set_value", {"entity_id": CHARGING_AMPS, "value": 10},
                                       blocking=True, context=Context(user_id="operator"))
        await hass.async_block_till_done()
        await tick(c, 6)
        assert calls[-3:] == [("limit", 10), ("switch", "off"), ("mode", "Smart")]
        assert float(hass.states.get(CHARGING_AMPS).state) == 10
        assert c.control.price_charge is None
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_restoring_current_waits_for_enphase_report_after_physical_stop(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        async def physical_stop_without_report(call):
            calls.append(("switch", "off"))
            hass.states.async_set("switch.ev_charger", "off", context=call.context)
            hass.states.async_set("binary_sensor.ev_charging", "off")
            hass.states.async_set("sensor.hw_power", 0, {"unit_of_measurement": "W"})
            old = datetime.now(timezone.utc) - timedelta(seconds=30)
            hass.states.async_set("sensor.ev_report", old.isoformat())

        hass.services.async_register("switch", "turn_off", physical_stop_without_report)
        prices(hass, .25)
        await tick(c, 4)
        prices(hass, .40)
        await tick(c, 4)
        assert calls[-1] == ("switch", "off")
        assert hass.states.get(CHARGING_AMPS).state == "6"
        hass.states.async_set("sensor.ev_report", datetime.now(timezone.utc).isoformat())
        await tick(c, 4)
        assert calls[-1] == ("limit", 16)
        assert c.control.price_charge["phase"] == "parked"
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_recorder_recovers_gaps_and_keeps_newest_valid_publication(tmp_path):
    hass, c, _, _ = await idle_charger(tmp_path, ai=True)
    try:
        quarter = 1_800_000_000
        end = datetime.fromtimestamp(quarter + 10, timezone.utc)
        config = {**c.entry.data, "price_attribute": "today,tomorrow"}
        sample = lambda name, value: {"time": name, "price": value}
        snapshots = [
            State("sensor.price", "0.24", {"today": [sample(quarter - 1800, .24), sample(quarter - 900, .25)]}),
            State("sensor.price", "0.24", {"today": [sample(quarter - 1800, .40), sample(quarter - 1800, .41)]}),
            State("sensor.price", "0.23", {"tomorrow": [sample(quarter - 900, -.05), sample(quarter, .23)]}),
            State("sensor.price", "unavailable", {"today": [sample(quarter - 1800, .55)]}),
        ]
        with patch("homeassistant.components.recorder.history.get_significant_states",
                   return_value={"sensor.price": snapshots}) as query:
            recovered = recorded_import_quarters(
                hass, config, "Europe/Amsterdam", end - timedelta(hours=1), end,
                {quarter - 2700, quarter - 1800, quarter - 900},
            )
        assert recovered == {quarter - 1800: .24, quarter - 900: -.05}
        assert query.call_args.kwargs["significant_changes_only"] is False
        assert query.call_args.args[3] == ["sensor.price"]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_recorder_backfill_uses_configured_window_and_preserves_live_prices(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    reloaded = None
    try:
        quarter = int(datetime.now(timezone.utc).timestamp() // 900) * 900
        hass.states.async_set("sensor.price", .40, {
            "data": [{"time": quarter - 900, "price": .35}, {"time": quarter, "price": .40}],
        })
        assert (await tick(c))["rolling_price_policy"]["known_quarters"] == 1
        saved = c._store_data()
        await c.async_shutdown()

        ready = hass.loop.create_future()
        ready.set_result(True)
        recorder = Mock(async_db_ready=ready)
        hass.data[DATA_INSTANCE] = recorder
        received = hass.loop.create_future()
        recorder.async_add_executor_job.return_value = received
        reloaded = PreviewCoordinator(hass, c.entry)
        reloaded.store.async_load = AsyncMock(return_value=saved)
        reloaded.store.async_save = AsyncMock()
        reloaded.store.async_delay_save = Mock()
        reloaded.async_request_refresh = AsyncMock()
        await reloaded.async_initialize()
        assert recorder.async_add_executor_job.call_args.args[-1] == {
            quarter - 3600, quarter - 2700, quarter - 1800,
        }
        # A newer live publication lands while the Recorder executor is reading.
        hass.states.async_set("sensor.price", .40, {"data": [
            {"time": quarter - 1800, "price": .34},
            {"time": quarter - 900, "price": .35},
            {"time": quarter, "price": .40},
        ]})
        await tick(reloaded)
        received.set_result({quarter - 3600: .31, quarter - 2700: .32, quarter - 1800: .29})
        await reloaded._price_history_task
        policy = (await tick(reloaded))["rolling_price_policy"]
        assert policy["mean_eur_kwh"] == pytest.approx((.31 + .32 + .34 + .35) / 4)
        assert policy["required_quarters"] == policy["known_quarters"] == 4
        assert policy["reason"] == "at_or_above_rolling_threshold"
        del reloaded._price_history[quarter - 3600]
        await tick(reloaded, 3)
        assert recorder.async_add_executor_job.call_count == 1
        # A later quarter may retry just the outstanding gap.
        reloaded._backfill_quarter -= 1
        await tick(reloaded)
        await reloaded._price_history_task
        assert recorder.async_add_executor_job.call_count == 2
        assert recorder.async_add_executor_job.call_args.args[-1] == {quarter - 3600}
        # An empty result must not trigger the same full scan every quarter.
        del reloaded._price_history[quarter - 2700]
        recorder.async_add_executor_job = AsyncMock(return_value={})
        await reloaded._async_backfill_price_history(1)
        await reloaded._async_backfill_price_history(1)
        assert recorder.async_add_executor_job.call_count == 1
        args = recorder.async_add_executor_job.call_args.args
        assert args[-3].timestamp() == quarter - 2700 and args[-1] == {quarter - 2700}
        del reloaded._price_history[quarter - 3600]
        await reloaded._async_backfill_price_history(1)
        assert recorder.async_add_executor_job.call_args.args[-1] == {quarter - 3600}
        reloaded._missing_until[quarter - 2700] = 0
        await reloaded._async_backfill_price_history(1)
        assert recorder.async_add_executor_job.call_count == 3
        assert recorder.async_add_executor_job.call_args.args[-1] == {quarter - 2700}
        assert not calls
    finally:
        if reloaded:
            await reloaded.async_shutdown()
        hass.data.pop(DATA_INSTANCE, None)
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("ai,baseline", [(True, "Smart"), (False, "Green")])
async def test_cable_alone_start_and_price_stop_leave_the_vehicle_limit_alone(tmp_path, ai, baseline):
    hass, c, _, calls = await idle_charger(tmp_path, ai=ai)
    try:
        hass.states.async_set("binary_sensor.tesla_cable", "unavailable")
        hass.states.async_set("sensor.tesla_soc", "unavailable")
        hass.states.async_set("number.tesla_limit", "unavailable")
        prices(hass, .20)
        result = await tick(c, 4)
        assert calls == [("mode", "Manual"), ("capped_start", 16)]
        assert result["physical"]["positive"]
        assert result["rolling_price_policy"]["mean_eur_kwh"] == pytest.approx(.30)
        assert c.sessions == {} and c.control.grant is None

        prices(hass, .30)
        await tick(c, 5)
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("switch", "off")]
        assert c.control.price_charge["phase"] == "parked"
        hass.states.async_set("binary_sensor.evse_plug", "off")
        await tick(c, 4)
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("switch", "off"), ("mode", baseline)]
        assert c.control.price_charge is None
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_missing_current_tariff_stops_owned_charging_after_restore(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .20)
        await tick(c, 3)
        stored = c._store_data()
        await c.async_shutdown()
        c = PreviewCoordinator(hass, c.entry)
        c.store.async_load = AsyncMock(return_value=stored)
        c.store.async_save = AsyncMock()
        c.store.async_delay_save = Mock()
        c.async_request_refresh = AsyncMock()
        await c.async_initialize()
        assert c.control.price_charge["phase"] == "charging"
        hass.states.async_set("sensor.price", "unavailable")
        result = await tick(c, 5)
        assert result["rolling_price_policy"]["current_eur_kwh"] is None
        assert result["rolling_price_policy"]["mean_eur_kwh"] == pytest.approx(.30)
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("switch", "off")]
        assert c.control.price_charge["phase"] == "parked"
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_cheap_price_grants_no_authority_while_the_master_is_off_or_legacy_is_on(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .20)
        await c.control.set_enabled(False)
        await tick(c, 3)
        assert not calls
        await c.control.set_enabled(True)
        hass.states.async_set("input_boolean.legacy_master", "on")
        await tick(c, 3)
        assert not calls
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_new_price_between_mode_confirmation_and_dispatch_cancels_the_start(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .20)
        await tick(c)
        assert calls == [("mode", "Manual")]

        async def change_price_on_persist(stored):
            operation = stored["control"]["price_charge"]
            if operation and operation["phase"] == "charging":
                prices(hass, .40)

        c.store.async_save.side_effect = change_price_on_persist
        await tick(c, 5)
        assert calls == [("mode", "Manual"), ("switch", "off")]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_power_dropout", [False, True])
async def test_manual_stop_blocks_automatic_restart_until_the_next_connection(tmp_path, with_power_dropout):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 3)
        await c.async_preview_action("stop", vehicle, {})
        await tick(c, 4)
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("switch", "off")]
        assert c.control.idle_blocked
        assert c.control.price_charge["phase"] == "parked"
        if with_power_dropout:
            hass.states.async_set("sensor.hw_power", "unavailable")
        hass.states.async_set("binary_sensor.evse_plug", "off")
        await tick(c, 2)
        assert not c.control.idle_blocked
        assert calls[-1] == ("mode", "Smart")
        hass.states.async_set("sensor.hw_power", 0, {"unit_of_measurement": "W"})
        hass.states.async_set("binary_sensor.evse_plug", "on")
        await tick(c, 3)
        assert calls[-1] == ("capped_start", 16)
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_external_stop_remains_effective_if_manual_mode_acknowledges_late(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        async def unconfirmed_mode(call):
            calls.append(("mode", call.data["option"]))
            hass.states.async_set("sensor.ev_feedback", "Smart", {
                "requested_mode": "MANUAL_CHARGING", "preferred_mode": "SMART_CHARGING",
                "effective_mode": "SMART_CHARGING",
            })

        hass.services.async_register("select", "select_option", unconfirmed_mode)
        prices(hass, .18)
        await tick(c)
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.ev_charger"},
                                       blocking=True, context=Context(user_id="manual-operator"))
        await hass.async_block_till_done()
        assert c.control.idle_blocked
        assert c.control.price_charge is not None
        hass.states.async_set("select.ev_mode", "Manual", {"options": ["Smart", "Manual"]})
        hass.states.async_set("sensor.ev_feedback", "Manual", {
            "requested_mode": None, "preferred_mode": "MANUAL_CHARGING", "effective_mode": "MANUAL_CHARGING",
        })
        hass.states.async_set("sensor.ev_report", datetime.now(timezone.utc).isoformat())
        hass.states.async_set("switch.ev_charger", "on")
        hass.states.async_set("sensor.hw_power", 11000, {"unit_of_measurement": "W"})
        await tick(c, 4)
        assert calls == [("mode", "Manual"), ("switch", "off"), ("switch", "off")]
        assert c.control.price_charge["phase"] == "parked"
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_external_switch_on_does_not_abandon_an_owned_price_charge(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 3)
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.ev_charger"}, blocking=True)
        await hass.async_block_till_done()
        assert c.control.price_charge is not None
        prices(hass, .40)
        await tick(c, 4)
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("switch", "on"), ("switch", "off")]
        assert c.control.price_charge["phase"] == "parked"
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_loss_of_cable_readback_stops_the_outlet_and_retains_mode_cleanup(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 3)
        hass.states.async_set("binary_sensor.evse_plug", "unavailable")
        prices(hass, .40)
        await tick(c, 4)
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("switch", "off")]
        assert c.control.price_charge["phase"] == "parked"
        hass.states.async_set("binary_sensor.evse_plug", "off")
        await tick(c, 4)
        assert calls[-1] == ("mode", "Smart")
        assert c.control.price_charge is None
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_configuration_unload_returns_the_outlet_to_its_baseline(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 3)
        await c.control.prepare_unload()
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("switch", "off"), ("mode", "Smart")]
        assert c.control.price_charge is None
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_stop_during_mode_handoff_remains_effective_when_cable_readback_drops(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 3)
        object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data, "rolling_price_hours": 0}))
        await tick(c, 2)
        assert c.control.price_charge["phase"] == "handoff"
        await c.async_preview_action("stop", vehicle, {})
        hass.states.async_set("binary_sensor.evse_plug", "unavailable")
        await tick(c, 3)
        assert c.control.price_charge["phase"] == "parked"
        assert calls[-2:] == [("mode", "Smart"), ("switch", "off")]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("from_home_assistant", [True, False])
async def test_manual_restart_after_parked_stop_is_not_overridden(tmp_path, from_home_assistant):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 3)
        await c.async_preview_action("stop", vehicle, {})
        await tick(c, 4)
        assert c.control.price_charge["phase"] == "parked"
        hass.states.async_set("sensor.hw_power", "unavailable")
        await tick(c, 4)
        assert calls.count(("switch", "off")) == 1

        if from_home_assistant:
            await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.ev_charger"},
                                           blocking=True, context=Context(user_id="manual-operator"))
            await hass.async_block_till_done()
        else:
            hass.states.async_set("switch.ev_charger", "on")
            hass.states.async_set("sensor.hw_power", 11000, {"unit_of_measurement": "W"})
        await tick(c, 5)
        if from_home_assistant:
            assert c.control.price_charge is None
        else:
            assert c.control.price_charge["return_only"]
        assert calls.count(("switch", "off")) == 1
        assert hass.states.get("switch.ev_charger").state == "on"
        hass.states.async_set("binary_sensor.evse_plug", "off")
        await tick(c, 2)
        assert ("mode", "Smart") not in calls
        hass.states.async_set("switch.ev_charger", "off")
        hass.states.async_set("binary_sensor.ev_charging", "off")
        hass.states.async_set("sensor.hw_power", 4, {"unit_of_measurement": "W"})
        await tick(c, 4)
        assert calls.count(("mode", "Smart")) == (0 if from_home_assistant else 1)
        assert c.control.price_charge is None
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_unconfirmed_price_handoff_cannot_indefinitely_block_a_departure_request(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 3)
        operation = c.control.price_charge
        operation["phase"] = "handoff"
        await c.async_preview_action("start", vehicle, {"target_range_km": 225, "departure": "now"})
        await tick(c)
        operation["cleanup_since"] -= FEEDBACK_TIMEOUT + 1
        await tick(c, 4)
        assert c.control.price_charge is None
        assert c.control.price_charge_audit == "price_charge_cleanup_unconfirmed"
        assert c.control.owns(vehicle)
        assert c.control.owned_manual
        assert calls.count(("mode", "Manual")) == 2
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_explicit_departure_request_takes_priority_over_cheap_charging(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .20)
        await tick(c, 3)
        await c.async_preview_action("start", vehicle, {"target_range_km": 225, "departure": "now"})
        await tick(c, 8)
        assert calls[:4] == [("mode", "Manual"), ("capped_start", 16), ("switch", "off"), ("mode", "Smart")]
        assert c.control.price_charge is None
        assert c.control.owns(vehicle)
        assert c.sessions[vehicle].target_km == 225
    finally:
        await close(hass, c)
