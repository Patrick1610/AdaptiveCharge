"""Published price quarters and cable-only Enphase control."""

from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, patch

import pytest

from homeassistant.core import Context, Event, State
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.recorder import DATA_INSTANCE
from voluptuous import Invalid

from custom_components.adaptive_charge_preview.button import ResumePriceButton
from custom_components.adaptive_charge_preview.control import FEEDBACK_TIMEOUT
from custom_components.adaptive_charge_preview.coordinator import PreviewCoordinator
from custom_components.adaptive_charge_preview.core.economics import quarter_imports, rolling_import_policy
from custom_components.adaptive_charge_preview.core.models import Tariff
from custom_components.adaptive_charge_preview.sensor import price_plan_state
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
    (.40, .40, 0), (.40, .39, 0), (.40, .360001, 0), (.40, .36, 16), (.40, .359, 16), (.40, .28, 16), (.40, .279, 16),
    (-.04, -.04, 16), (-.04, -.05, 16), (-.04, -.044, 16), (-.04, -.052, 16), (-.04, -.053, 16), (0, -.01, 16),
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
@pytest.mark.parametrize("ceiling", [10, 16])
async def test_selected_quarters_use_the_existing_ceiling_and_stop_between_slots(tmp_path, ceiling):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        hass.states.async_set(CHARGING_AMPS, ceiling, AMP_ATTRIBUTES)
        prices(hass, .25)
        await tick(c, 4)
        assert calls == [("mode", "Manual"), ("capped_start", ceiling)]
        prices(hass, .40)
        await tick(c, 5)
        assert calls[-1] == ("switch", "off")
        assert c.control.price_charge["phase"] == "parked"
        prices(hass, .20)
        await tick(c, 4)
        prices(hass, .24)
        await tick(c, 6)
        assert calls[-2:] == [("switch", "off"), ("capped_start", ceiling)]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_restart_replaces_the_old_eight_amp_lease_with_full_power(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .25)
        with patch("custom_components.adaptive_charge_preview.core.economics.MAX_ROLLING_CHARGE_AMPS", 8):
            await tick(c, 4)
        assert calls[-1] == ("capped_start", 8)
        stored = c._store_data()
        await c.async_shutdown()
        c = PreviewCoordinator(hass, c.entry)
        c.store.async_load = AsyncMock(return_value=stored)
        c.store.async_save = AsyncMock()
        c.store.async_delay_save = Mock()
        c.async_request_refresh = AsyncMock()
        await c.async_initialize()
        result = await tick(c, 8)
        assert calls[-3:] == [("switch", "off"), ("limit", 16), ("capped_start", 16)]
        assert "reduced_amps" not in result["rolling_price_policy"]
        assert c.control.price_charge["amps"] == 16 and not c.sessions
    finally:
        await close(hass, c)


@pytest.fixture
def legacy_cap(monkeypatch):
    """Keep exercising capped Enphase dispatch and restoration for older leases."""
    monkeypatch.setattr("custom_components.adaptive_charge_preview.core.economics.MAX_ROLLING_CHARGE_AMPS", 6)


@pytest.mark.asyncio
@pytest.mark.usefixtures("legacy_cap")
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
@pytest.mark.usefixtures("legacy_cap")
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
        object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data, "power_kw": 3.68}))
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
        with patch("custom_components.adaptive_charge_preview.core.economics.MAX_ROLLING_CHARGE_AMPS", 8):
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
@pytest.mark.usefixtures("legacy_cap")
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
@pytest.mark.usefixtures("legacy_cap")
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
@pytest.mark.usefixtures("legacy_cap")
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
@pytest.mark.usefixtures("legacy_cap")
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


def ranked(prices, *, used=0, mean=.40, strategy="conservative"):
    """Start late in the evening with seven complete days of earlier rates."""
    q = int(datetime(2026, 12, 26, 22, 30, tzinfo=timezone.utc).timestamp())
    return rolling_import_policy({q + i * 900: p for i, p in enumerate(prices)},
                                 {t: mean for t in range(q - 604800, q, 900)}, q + 100, 168, used=used, strategy=strategy)


@pytest.mark.parametrize("price,count", [(.361, 0), (.36, 4), (.35, 4), (.28, 8), (.27, 8),
                                          (.20, 16), (.19, 16)])
def test_rank_limits_inclusive_discount_and_ties(price, count):
    plan = ranked([price] * 96)
    assert plan["tier"] == count
    assert len(plan["quarters"]) == count
    assert [s["start"] for s in plan["quarters"]] == [plan["quarter_end"] + (i-1)*900 for i in range(count)]
    assert plan["requested_amps"] == (16 if count else 0)


def test_sort_across_midnight_no_adjacency_no_expensive_fill():
    plan = ranked([.29, .41, .32, .21, .5, .26, .9, .23, .6, .22])
    assert not plan["eligible"] and plan["requested_amps"] == 0
    assert [s["rank"] for s in plan["quarters"]] == [1, 4, 3, 2]
    assert [s["price_eur_kwh"] for s in plan["quarters"]] == [.21, .26, .23, .22]
    assert len(ranked([.12] * 7 + [.32] * 22)["quarters"]) == 4
    assert len(ranked([.12] * 15 + [.23] * 22)["quarters"]) == 8
    assert len(ranked([.34, .4, .45])["quarters"]) == 1
    assert len(ranked([-.07] * 18, mean=-.04)["quarters"]) == 18


def test_spent_places_are_not_refilled_and_no_hours_are_invented():
    for rate, total in ((.33, 4), (.24, 8), (.14, 16)):
        for spent in range(total + 1):
            assert len(ranked([rate] * 48, used=spent)["quarters"]) == total - spent
    assert len(ranked([.14] * 40, used=4)["quarters"]) == 12
    plan = ranked([float("nan"), .33, .42, .34])
    assert not plan["eligible"] and plan["current_eur_kwh"] is None
    assert [s["price_eur_kwh"] for s in plan["quarters"]] == [.33, .34]


@pytest.mark.asyncio
async def test_auto_plan_shows_cheaper_future_while_stopped_and_start_overrides(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        q = int(datetime.now(timezone.utc).timestamp() // 900) * 900
        data = [{"time": q + i*900, "price": .30 if i < 0 else .25 if i == 0 else .23} for i in range(-4, 9)]
        hass.states.async_set("sensor.price", .25, {"data": data})
        result = await tick(c, 3)
        assert price_plan_state(result) == "scheduled"
        assert not calls and not c._price_grants
        assert result["rolling_price_policy"]["quarters"][0]["start"] == q+900
        c.control.block_idle_for_connection(price_stop=True)
        prices(hass, .20)
        result = await tick(c, 3)
        assert price_plan_state(result) == "stopped"
        assert result["rolling_price_policy"]["eligible"] and not calls and not c._price_grants
        await c.async_preview_action("start", vehicle, {"target_range_km": 225, "departure": "now"})
        result = await tick(c, 8)
        assert price_plan_state(result) == "request"
        assert c.control.owns(vehicle) and not c._price_grants
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_grants_persist_once_until_new_complete_publication(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .25)
        result = await tick(c, 5)
        assert price_plan_state(result) == "charging"
        q = result["rolling_price_policy"]["quarter_end"] - 900
        assert c._price_grants == {q: q+1800}
        stored = c._store_data()
        await c.async_shutdown()
        c = PreviewCoordinator(hass, c.entry)
        c.store.async_load = AsyncMock(return_value=stored)
        c.store.async_save = AsyncMock()
        c.store.async_delay_save = Mock()
        c.async_request_refresh = AsyncMock()
        await c.async_initialize()
        assert c._price_grants == {q: q+1800}
        assert c.rolling_policy(q)["used_quarters"] == 0
        assert c.rolling_policy(q+900, [])["used_quarters"] == 1
        assert c.rolling_policy(q+1800, [])["used_quarters"] == 1
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_dashboard_template_renders_even_when_stop_prevents_charging(tmp_path):
    from homeassistant.helpers.template import Template
    from tools.preview_dashboard import PRICE_PLAN
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .25)
        c.control.block_idle_for_connection(price_stop=True)
        result = await tick(c, 2)
        card = Template(PRICE_PLAN["content"], hass)
        assert "Wacht op de prijsplanning" in card.async_render()
        hass.states.async_set("sensor.enphase_automatische_laadplanning", price_plan_state(result),
                              result["rolling_price_policy"])
        rendered = card.async_render()
        assert "Start opdracht" in rendered and "Alleen ter informatie" in rendered
        assert "2 kwartieren" in rendered and rendered.count("25,00") == 2
        assert not calls
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_stopped_outlet_survives_restart_then_releases_to_a_vehicle_request(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 4)
        await c.async_preview_action("stop", vehicle, {})
        await tick(c, 4)
        assert c.control.price_charge["phase"] == "parked"
        stored = c._store_data()
        await c.async_shutdown()
        c = PreviewCoordinator(hass, c.entry)
        c.store.async_load = AsyncMock(return_value=stored)
        c.store.async_save = AsyncMock()
        c.store.async_delay_save = Mock()
        c.async_request_refresh = AsyncMock()
        await c.async_initialize()
        before = list(calls)
        result = await tick(c, 5)
        assert price_plan_state(result) == "stopped" and result["rolling_price_policy"]["quarters"]
        assert calls == before
        await c.async_preview_action("start", vehicle, {"target_range_km": 225, "departure": "now"})
        result = await tick(c, 8)
        assert c.control.owns(vehicle) and c.control.owned_manual
        assert price_plan_state(result) == "request" and c.control.price_charge is None
        assert not c.control.idle_blocked
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_later_publication_displaces_current_before_dispatch(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .25)
        q = int(datetime.now(timezone.utc).timestamp() // 900) * 900

        async def publish_during_save(stored):
            operation = stored["control"]["price_charge"]
            if operation and operation["phase"] == "manual":
                assert stored["price_grants"] == {str(q): q + 1800}
                data = [{"time": q + i*900, "price": .30 if i < 0 else .25 if i == 0 else .23} for i in range(-4, 9)]
                hass.states.async_set("sensor.price", .25, {"data": data})

        c.store.async_save.side_effect = publish_during_save
        result = await tick(c, 4)
        assert not calls and not c._price_grants
        assert price_plan_state(result) == "scheduled"
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_no_car_still_displays_full_horizon_without_using_places(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        hass.states.async_set("binary_sensor.evse_plug", "off")
        prices(hass, .17)
        result = await tick(c, 4)
        assert price_plan_state(result) == "disconnected"
        assert len(result["rolling_price_policy"]["quarters"]) == 2
        assert not calls and not c._price_grants
    finally:
        await close(hass, c)


def test_dst_repeated_hour_uses_distinct_real_quarters():
    q = int(datetime(2026, 10, 25, 0, 0, tzinfo=timezone.utc).timestamp())
    history = {i: .40 for i in range(q-604800, q, 900)}
    live = {q + i*900: .23 for i in range(8)}
    plan = rolling_import_policy(live, history, q, 168)
    assert [s["start"] for s in plan["quarters"]] == list(live)
    assert plan["known_quarters"] == 672 and plan["tier"] == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", ["b1", "b2", "current"])
async def test_resume_parked_stop_waits_for_selected_quarter_across_restart(tmp_path, legacy):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 4)
        await c.async_preview_action("stop", vehicle, {})
        await tick(c, 4)
        stored = c._store_data()
        assert stored["control"]["price_pause_origin"] == "user"
        if legacy != "current":
            del stored["control"]["price_pause_origin"]
        if legacy == "b2":
            stored["control"]["price_user_stop"] = True
        await c.async_shutdown()
        hass.states.async_set("binary_sensor.evse_plug", "unavailable")
        hass.states.async_set("binary_sensor.evse_plug", "on")
        c = PreviewCoordinator(hass, c.entry)
        c.store.async_load = AsyncMock(return_value=stored)
        c.store.async_save = AsyncMock()
        c.store.async_delay_save = Mock()
        c.async_request_refresh = AsyncMock()
        await c.async_initialize()
        before = list(calls)
        assert price_plan_state(await tick(c, 4)) == "stopped"
        assert before == calls and c.control.price_resume_blocker() is None
        prices(hass, .40)
        await ResumePriceButton(c).async_press()
        assert not c.store.async_save.call_args.args[0]["control"]["idle_blocked"]
        assert price_plan_state(await tick(c, 3)) == "no_slots"
        assert c.control.price_resume_blocker() == "price_resume_no_user_pause" and calls == before
        assert c.generation == stored["generation"] and not c.sessions
        assert c._store_data()["price_grants"] == stored["price_grants"]
        assert c.control.price_charge["baseline"] == "Smart"
        prices(hass, .18)
        assert price_plan_state(await tick(c, 4)) == "charging"
        assert calls == before + [("capped_start", 16)]
        await c.async_preview_action("stop", vehicle, {})
        assert price_plan_state(await tick(c, 4)) == "stopped"
        assert calls == before + [("capped_start", 16), ("switch", "off")]
        hass.states.async_set("binary_sensor.evse_plug", "off")
        await tick(c, 4)
        assert calls[-1] == ("mode", "Smart")
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe", ["busy", "master", "unknown", "power", "charging", "foreign", "fault", "technical"])
async def test_resume_never_overrides_an_unsafe_or_unconfirmed_stop(tmp_path, unsafe):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        if unsafe == "technical":
            c.control.block_idle_for_connection(price_stop=True)
        await c.async_preview_action("stop", vehicle, {})
        if unsafe == "busy":
            async with c._lock:
                with pytest.raises(ValueError, match="price_resume_busy"):
                    await c.async_resume_price()
            return
        if unsafe == "master":
            await c.async_set_control_enabled(False)
        elif unsafe == "unknown":
            hass.states.async_set("binary_sensor.evse_plug", "unavailable")
        elif unsafe == "power":
            hass.states.async_set("sensor.hw_power", 5000, {"unit_of_measurement": "W"})
        elif unsafe == "charging":
            hass.states.async_set("binary_sensor.ev_charging", "on")
        elif unsafe == "foreign":
            hass.states.async_set("input_boolean.legacy_master", "on")
        elif unsafe == "fault":
            c.control.fault = "actuator_feedback_timeout"
        with pytest.raises(ValueError, match="price_resume_"):
            await c.async_resume_price()
        assert c.control.idle_blocked and not calls and not c.sessions
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_resume_before_first_slot_preserves_newer_vehicle_request(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        q = int(datetime.now(timezone.utc).timestamp() // 900) * 900
        data = [{"time": q + n*900, "price": .30 if n < 0 else .18 if n == 0 else .14}
                for n in range(-4, 17)]
        hass.states.async_set("sensor.price", .18, {"data": data})
        await c.async_preview_action("stop", vehicle, {})
        assert price_plan_state(await tick(c, 2)) == "stopped"
        await c.async_resume_price()
        result = await tick(c, 3)
        assert price_plan_state(result) == "scheduled"
        assert len(result["rolling_price_policy"]["quarters"]) == 16
        assert not calls and not c._price_grants and not c.sessions
        await c.async_preview_action("start", vehicle, {"target_range_km": 225, "departure": "now"})
        with pytest.raises(ValueError, match="price_resume_no_user_pause"):
            await c.async_resume_price()
        assert price_plan_state(await tick(c, 5)) == "request"
        assert c.control.owns(vehicle)
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_external_stop_resume_survives_write_failure_and_never_ignores_takeover(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 4)
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.ev_charger"},
                                       blocking=True, context=Context(user_id="manual-operator"))
        await hass.async_block_till_done()
        result = await tick(c, 4)
        assert price_plan_state(result) == "stopped" and result["price_resume_available"]
        before = list(calls)
        with patch.object(c.store, "async_save", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                await c.async_resume_price()
        result = await tick(c, 3)
        assert price_plan_state(result) == "stopped" and result["price_resume_available"]
        assert calls == before and c.control.price_charge["keep_stopped"]
        await hass.services.async_call("select", "select_option", {"entity_id": "select.ev_mode", "option": "Smart"},
                                       blocking=True, context=Context(user_id="manual-operator"))
        await hass.async_block_till_done()
        result = await tick(c, 3)
        assert result["price_resume_blocker"] == "price_resume_no_user_pause"
        with pytest.raises(ValueError, match="price_resume_no_user_pause"):
            await c.async_resume_price()
        assert calls == before + [("mode", "Smart")]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_resume_releases_only_clean_legacy_stop(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 4)
        await c.async_preview_action("stop", vehicle, {})
        await tick(c, 3)
        saved = c.control.as_dict()
        del saved["price_pause_origin"]
        saved["price_charge_audit"] = "price_charge_amps_exceeded"
        c.control.restore(saved)
        before = list(calls)
        with pytest.raises(ValueError, match="price_resume_no_user_pause"):
            await c.async_resume_price()
        result = await tick(c, 3)
        assert not result["price_resume_available"] and price_plan_state(result) == "stopped"
        assert calls == before
    finally:
        await close(hass, c)


def restored_handoff(c):
    """Simulate a b2 store after a completed mode return and late amps report."""
    data = c.control.as_dict()
    data.pop("price_pause_origin")
    data.update(idle_blocked=True, green_interrupt=True, price_user_stop=False, price_charge=None,
                price_charge_audit="price_charge_baseline_restored", price_amps_audit={
                    "reason": "price_charge_amps_restore_timeout", "entity_id": CHARGING_AMPS,
                    "written_amps": 6, "previous_amps": 16})
    return data


@pytest.mark.asyncio
async def test_resume_after_legacy_smart_handoff_needs_fresh_idle_and_original_amps(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        c.control.restore(restored_handoff(c))
        assert c.control.as_dict()["price_pause_origin"] == "legacy_handoff"
        c.control.restore(c.control.as_dict())
        before = c.generation
        q = int(datetime.now(timezone.utc).timestamp() // 900) * 900
        data = [{"time": q + n*900, "price": .306 if n < 0 else .178 if n == 0 else .139}
                for n in range(-4, 17)]
        hass.states.async_set("sensor.price", .178, {"data": data})
        hass.states.async_set(CHARGING_AMPS, 6, AMP_ATTRIBUTES)
        assert price_plan_state(await tick(c, 3)) == "stopped"
        with pytest.raises(ValueError, match="price_resume_waiting_for_handoff"):
            await c.async_resume_price()
        hass.states.async_set(CHARGING_AMPS, 16, AMP_ATTRIBUTES)
        result = await tick(c, 2)
        assert result["price_resume_available"] and price_plan_state(result) == "stopped"
        assert not calls and not c.sessions
        with patch.object(c.store, "async_save", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                await c.async_resume_price()
        assert c.control.as_dict()["price_pause_origin"] == "legacy_handoff" and c.control.idle_blocked
        await ResumePriceButton(c).async_press()
        result = await tick(c, 3)
        assert price_plan_state(result) == "scheduled" and len(result["rolling_price_policy"]["quarters"]) == 16
        assert not calls and not c.sessions and not c._price_grants and c.generation == before
        assert c.control.as_dict()["price_pause_origin"] is None
        prices(hass, .14)
        assert price_plan_state(await tick(c, 4)) == "charging"
        assert calls == [("mode", "Manual"), ("capped_start", 16)]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["wrong_charger", "missing_audit", "fault", "newer_stop", "manual", "active_power"])
async def test_legacy_handoff_cannot_override_newer_or_unproven_control(tmp_path, reason):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        data = restored_handoff(c)
        if reason == "wrong_charger":
            data["price_amps_audit"]["entity_id"] = "number.other"
        elif reason == "missing_audit":
            data["price_amps_audit"] = None
        elif reason == "fault":
            data["price_charge_audit"] = "price_charge_amps_exceeded"
        elif reason == "manual":
            hass.states.async_set("select.ev_mode", "Manual", {"options": ["Smart", "Manual"]})
        elif reason == "active_power":
            hass.states.async_set("sensor.hw_power", 5000, {"unit_of_measurement": "W"})
        c.control.restore(data)
        if reason == "newer_stop":
            c.control.block_idle_for_connection(price_stop=True)
            c.control.restore(c.control.as_dict())
        prices(hass, .14)
        with pytest.raises(ValueError, match="price_resume_"):
            await c.async_resume_price()
        assert price_plan_state(await tick(c, 3)) == "stopped" and not calls
    finally:
        await close(hass, c)


@pytest.mark.parametrize("strategy,limits", [
    ("conservative", (4, 8, 16)), ("balanced", (8, 12, 16)), ("active", (12, 20, 32)),
])
def test_each_strategy_ranks_once_with_independent_negative_prices(strategy, limits):
    for price, limit in zip((.36, .28, .20), limits, strict=True):
        for used in range(limit + 1):
            plan = ranked([.41, price, -.001] * 40, strategy=strategy, used=used)
            slots = plan["quarters"]
            assert len(slots) == 40 + limit - used
            assert plan["negative_quarters"] == 40
            assert sorted(slot["rank"] for slot in slots) == list(range(1, len(slots)+1))
            assert [slot["start"] for slot in slots] == sorted(set(slot["start"] for slot in slots))
            assert [slot["price_eur_kwh"] for slot in slots if slot["rank"] > 40] == [price] * (limit-used)
            assert not plan["eligible"]
    assert len(ranked([.32] * 2, strategy=strategy)["quarters"]) == 2
    assert len(ranked([.28] * (limits[1]-1), strategy=strategy)["quarters"]) == limits[0]
    assert len(ranked([.20] * (limits[2]-1), strategy=strategy)["quarters"]) == limits[1]
    assert ranked([0], used=limits[-1], strategy=strategy)["requested_amps"] == 0
    assert ranked([-.01], used=limits[-1], strategy=strategy)["requested_amps"] == 16
    assert not ranked([0], mean=0, strategy=strategy)["eligible"]


@pytest.mark.asyncio
@pytest.mark.parametrize("date,quarters", [("2026-03-29", 92), ("2026-10-25", 100), ("2026-12-28", 96)])
async def test_new_publication_not_midnight_correction_or_replay_refreshes_budget(tmp_path, date, quarters):
    from zoneinfo import ZoneInfo
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        await hass.config.async_update(time_zone="Europe/Amsterdam")
        midnight = int(datetime.fromisoformat(date).replace(tzinfo=ZoneInfo("Europe/Amsterdam")).timestamp())
        now = midnight - 8 * 3600
        today = [Tariff(t, t+900, .3, 0, 0) for t in range(midnight-86400, midnight, 900)]
        new = [Tariff(t, t+900, .1, 0, 0) for t in range(midnight, midnight+quarters*900, 900)]
        assert c.rolling_policy(now, today)["publication_end"] == midnight
        c._price_grants = {now-i*900: midnight for i in range(1, 5)}
        assert c.rolling_policy(now, today + new[:7] + new[8:])["used_quarters"] == 4
        plan = c.rolling_policy(now, today + new)
        assert plan["publication_end"] == midnight + quarters*900
        assert plan["used_quarters"] == 0 and len(plan["quarters"]) == 16
        c._price_grants[now] = plan["published_until"]
        corrected = new.copy()
        corrected[0] = Tariff(midnight, midnight+900, .19, 0, 0)
        for feed in (today, [], today + new, today + corrected, new):
            again = c.rolling_policy(now+900, feed)
            assert again["used_quarters"] == 1 and again["publication_end"] == plan["publication_end"]
        assert c.rolling_policy(midnight, new)["used_quarters"] == 1
        assert not calls
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_upgrade_switch_restart_preserve_stop_and_spent_allowance(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        q = int(datetime.now(timezone.utc).timestamp() // 900) * 900
        prices(hass, .18)
        await c.async_preview_action("stop", vehicle, {})
        stored = c._store_data()
        for key in ("price_enabled", "price_strategy", "price_publication"):
            stored.pop(key)
        stored["price_grants"] = {str(q - i*900): q+1800 for i in range(1, 5)}
        await c.async_shutdown()
        c = PreviewCoordinator(hass, c.entry)
        c.store.async_load = AsyncMock(return_value=stored)
        c.store.async_save = AsyncMock()
        c.store.async_delay_save = Mock()
        await c.async_initialize()
        assert c.price_strategy == "conservative"
        for option in ("balanced", "active", "conservative"):
            await c.async_set_price_options(strategy=option)
            assert c.rolling_policy(q)["used_quarters"] == 4
            assert c._store_data()["price_strategy"] == option
            assert price_plan_state(c.data) == "stopped"
        with pytest.raises(ValueError):
            await c.async_set_price_options(strategy="invalid")
        await c.async_set_price_options(enabled=False)
        await c.async_set_price_options(enabled=True)
        assert c.control.idle_blocked and not calls and not c.sessions
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_negative_price_with_no_history_never_bypasses_master_or_stop(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        q = int(datetime.now(timezone.utc).timestamp() // 900) * 900
        c._price_grants = {q-i*900: q+900 for i in range(1, 17)}
        hass.states.async_set("sensor.price", -.01, {"data": [{"time": q, "price": -.01}]})
        await c.control.set_enabled(False)
        assert price_plan_state(await tick(c, 2)) == "master_off"
        await c.control.set_enabled(True)
        await c.async_set_price_options(enabled=False)
        assert price_plan_state(await tick(c, 2)) == "disabled" and not calls
        await c.async_set_price_options(enabled=True)
        result = await tick(c, 4)
        assert result["rolling_price_policy"]["mean_eur_kwh"] is None
        assert price_plan_state(result) == "charging"
        assert calls == [("mode", "Manual"), ("capped_start", 16)] and q not in c._price_grants
        await c.async_preview_action("stop", vehicle, {})
        assert price_plan_state(await tick(c, 5)) == "stopped"
        assert calls[-1] == ("switch", "off") and len(c._price_grants) == 16
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_unavailable_mode_keeps_plan_visible_and_does_not_spend_quarters(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .10)
        before = hass.states.get("select.ev_mode")
        hass.states.async_set("select.ev_mode", "unavailable")
        result = await tick(c, 3)
        assert price_plan_state(result) == "check_charger" and result["rolling_price_policy"]["quarters"]
        assert not calls and not c._price_grants
        hass.states.async_set("select.ev_mode", before.state, before.attributes)
        assert price_plan_state(await tick(c, 4)) == "charging"
        assert len(c._price_grants) == 1
        await c.async_set_price_options(enabled=False)
        await tick(c, 5)
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("switch", "off"), ("mode", "Smart")]
        assert c.control.enabled and not c.control.price_charge
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_strategy_switch_neither_targets_charger_nor_commits_on_failed_save(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        assert not c.control._targets({"entity_id": "select.test_price_strategy", "device_id": None,
                                       "area_id": None, "label_id": None}, "switch.ev_charger")
        previous = c.price_strategy
        with patch.object(c.store, "async_save", side_effect=OSError("test")):
            with pytest.raises(OSError):
                await c.async_set_price_options(strategy="active", enabled=False)
        assert c.price_strategy == previous and c.price_enabled and not calls
    finally:
        await close(hass, c)


def test_first_partial_day_establishes_a_baseline_without_creating_an_extra_reset():
    from custom_components.adaptive_charge_preview.core.economics import published_price_day
    q = int(datetime(2026, 12, 27, 16, tzinfo=timezone.utc).timestamp())
    midnight = q + 8*3600
    partial = {q: .20}
    assert published_price_day({}, q, "UTC", None) is None
    assert published_price_day(partial, q, "UTC", None) == midnight
    tomorrow = {t: .20 for t in range(midnight, midnight+86400, 900)}
    assert published_price_day(tomorrow, q, "UTC", midnight) == midnight+86400


@pytest.mark.asyncio
async def test_switch_off_does_not_arm_green_pause_on_unowned_charging(tmp_path):
    from .test_economics import idle_setup
    hass, c, _, calls, _ = await idle_setup(tmp_path)
    try:
        object.__setattr__(c.entry, "data", MappingProxyType({**c.entry.data, "rolling_price_hours": 168}))
        await c.async_set_price_options(enabled=False)
        result = await tick(c, 4)
        assert not result["economic_policy"]["enabled"] and not result["economic_policy"]["pause"]
        assert not calls and not c.control.green_hold
        assert hass.states.get("switch.ev_charger").state == "on"
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("price,offset", [(-999, 0), (-1, 0), (-.03, -900)])
async def test_invalid_or_expired_negative_feed_cannot_start(tmp_path, price, offset):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        q = int(datetime.now(timezone.utc).timestamp() // 900) * 900
        c._price_history[q] = -.05  # Even a cached negative quote cannot authorise a write.
        hass.states.async_set("sensor.price", price, {"data": [{"time": q+offset, "price": price}]})
        result = await tick(c, 4)
        policy = result["rolling_price_policy"]
        assert not calls and not c._price_grants and not policy["eligible"]
        assert policy["requested_amps"] == 0 and not policy["quarters"]
        assert price_plan_state(result) == "waiting_data"
        assert not ranked([-999] * 96)["requested_amps"]
    finally:
        await close(hass, c)


def smart_readback(hass, effective: str | None) -> None:
    """Simulate an Enphase cloud update without a Home Assistant service call."""
    hass.states.async_set("select.ev_mode", "Smart", {"options": ["Smart", "Manual"]})
    hass.states.async_set("sensor.ev_feedback", "SMART_CHARGING", {
        "requested_mode": None, "preferred_mode": "SMART_CHARGING", "effective_mode": effective,
    })
    hass.states.async_set("sensor.ev_report", datetime.now(timezone.utc).isoformat())


@pytest.mark.asyncio
@pytest.mark.parametrize("effective", ["MANUAL_CHARGING", None])
async def test_smart_preference_keeps_price_stop_until_effective_takeover(tmp_path, effective):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .15)
        await tick(c, 4)
        smart_readback(hass, effective)
        result = await tick(c, 3)
        assert result["physical"]["positive"] and result["control_status"] == "price_charging"
        assert not c.control.idle_blocked
        assert calls == [("mode", "Manual"), ("capped_start", 16)]

        prices(hass, .40)
        result = await tick(c, 5)
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("switch", "off")]
        assert not result["physical"]["positive"]
        assert c.control.price_charge["phase"] == "parked"
        assert not c.control.idle_blocked

        prices(hass, .15)
        await tick(c, 4)
        assert calls[-2:] == [("mode", "Manual"), ("capped_start", 16)]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_effective_smart_takeover_releases_price_control_without_a_stop(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .15)
        await tick(c, 4)
        smart_readback(hass, "SMART_CHARGING")
        await tick(c, 2)
        prices(hass, .40)
        await tick(c, 3)
        assert c.control.price_charge is None and c.control.idle_blocked
        assert c.control.price_charge_audit == "price_charge_external_mode_confirmed"
        assert calls == [("mode", "Manual"), ("capped_start", 16)]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_smart_preference_during_stop_survives_reload_without_duplicate_start(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .15)
        await tick(c, 4)
        stored = c._store_data()
        await c.async_shutdown()
        smart_readback(hass, "MANUAL_CHARGING")
        c = PreviewCoordinator(hass, c.entry)
        c.store.async_load = AsyncMock(return_value=stored)
        c.store.async_save = AsyncMock()
        c.store.async_delay_save = Mock()
        c.async_request_refresh = AsyncMock()
        await c.async_initialize()
        assert c.control.price_charge["phase"] == "charging"
        prices(hass, .40)
        await tick(c)
        assert c.control.price_charge["phase"] == "stopping"
        await tick(c, 3)
        assert c.control.price_charge["phase"] == "parked"
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("switch", "off")]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_stale_smart_snapshot_cannot_revoke_a_newer_manual_selection(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .15)
        await tick(c, 4)
        charge = c.control.price_charge
        charge["started"] = charge["manual_sent"] - 30
        smart_readback(hass, "SMART_CHARGING")
        hass.states.async_set("sensor.ev_report", charge["manual_sent"] - 10)
        await tick(c, 3)
        assert c.control.price_charge is charge and not c.control.idle_blocked
        smart_readback(hass, "SMART_CHARGING")
        await tick(c, 2)
        assert c.control.price_charge is None and c.control.idle_blocked
        assert calls == [("mode", "Manual"), ("capped_start", 16)]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_user_smart_command_takes_precedence_even_while_effective_mode_lags(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .15)
        await tick(c, 4)

        async def change_preference(call):
            calls.append(("mode", call.data["option"]))
            smart_readback(hass, "MANUAL_CHARGING")

        hass.services.async_register("select", "select_option", change_preference)
        await hass.services.async_call("select", "select_option", {"entity_id": "select.ev_mode", "option": "Smart"},
                                       blocking=True, context=Context(user_id="operator"))
        await hass.async_block_till_done()
        await tick(c, 3)
        prices(hass, .40)
        await tick(c, 3)
        assert calls == [("mode", "Manual"), ("capped_start", 16), ("mode", "Smart")]
        assert c.control.idle_blocked and c.control.price_charge is None
    finally:
        await close(hass, c)


def released_price_stop(c):
    """Previous release yielded after an unrequested start, then saw Smart again."""
    q = int(datetime.now(timezone.utc).timestamp() // 900) * 900
    c._price_grants.setdefault(q - 900, q + 86400)
    stored = c.control.as_dict()
    stored.update(idle_blocked=True, green_interrupt=True, price_pause_origin=None,
                  price_charge=None, price_charge_audit="price_charge_mode_cleanup_relinquished",
                  fault="external_mode_command_requires_new_start")
    return stored


@pytest.mark.asyncio
async def test_resume_released_price_stop_after_update_and_only_run_selected_quarters(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        # A retired vehicle request is distinct from the charger price budget.
        await c.async_preview_action("start", vehicle, {"target_range_km": 225, "departure": "now"})
        c.sessions[vehicle].stop("physical_charger_unplug_edge")
        c.sessions[vehicle].started_at -= 7200
        c.control.grant["ai_detached"] = True
        c.control.restore(released_price_stop(c))
        c.control.restore(c.control.as_dict())
        prices(hass, .40)
        generation, grants = c.generation, dict(c._price_grants)
        result = await tick(c, 4)
        assert price_plan_state(result) == "stopped" and result["price_resume_available"]
        assert not calls
        await ResumePriceButton(c).async_press()
        assert price_plan_state(await tick(c, 3)) == "no_slots"
        assert not calls and c.generation == generation and c._price_grants == grants
        assert c.sessions[vehicle].terminal
        for count in (1, 2):
            prices(hass, .15)
            assert price_plan_state(await tick(c, 5)) == "charging"
            prices(hass, .40)
            assert price_plan_state(await tick(c, 4)) == "no_slots"
            assert calls.count(("capped_start", 16)) == calls.count(("switch", "off")) == count
        assert c.sessions[vehicle].terminal and not c.control.idle_blocked
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe", ["active", "unknown", "power", "foreign", "fault", "manual",
                                    "stale", "newer_stop", "missing_amps", "changed_amps"])
async def test_released_price_resume_never_takes_over_unsafe_charger(tmp_path, unsafe):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        c.control.restore(released_price_stop(c))
        if unsafe == "active":
            hass.states.async_set("binary_sensor.ev_charging", "on")
        elif unsafe == "unknown":
            hass.states.async_set("binary_sensor.evse_plug", "unavailable")
        elif unsafe == "power":
            hass.states.async_set("sensor.hw_power", 10000, {"unit_of_measurement": "W"})
        elif unsafe == "foreign":
            hass.states.async_set("input_boolean.legacy_master", "on")
        elif unsafe == "fault":
            c.control.fault = "actuator_feedback_timeout"
        elif unsafe == "manual":
            smart_readback(hass, "MANUAL_CHARGING")
        elif unsafe == "stale":
            hass.states.async_set("sensor.ev_report", "2020-01-01T00:00:00Z")
        elif unsafe == "newer_stop":
            c.control.block_idle_for_connection(price_stop=True)
            c.control.restore(c.control.as_dict())
        elif unsafe == "missing_amps":
            hass.states.async_set(CHARGING_AMPS, "unavailable")
        elif unsafe == "changed_amps":
            c.control.price_amps_audit = restored_handoff(c)["price_amps_audit"]
            hass.states.async_set(CHARGING_AMPS, 6, AMP_ATTRIBUTES)
        prices(hass, .15)
        assert not (await tick(c, 3))["price_resume_available"]
        with pytest.raises(ValueError, match="price_resume_"):
            await c.async_resume_price()
        assert c.control.idle_blocked and not calls
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("handoff", [False, True])
async def test_unsolicited_restart_after_price_stop_waits_for_confirmed_idle_and_resume(tmp_path, handoff):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .15)
        await tick(c, 4)
        prices(hass, .40)
        await tick(c, 4)
        before = list(calls)
        assert before[-1] == ("switch", "off")
        hass.states.async_set("sensor.hw_power", 10400, {"unit_of_measurement": "W"})
        await tick(c, 2)
        hass.states.async_set("switch.ev_charger", "on")
        hass.states.async_set("binary_sensor.ev_charging", "on")
        prices(hass, .15)
        result = await tick(c, 3)
        assert not result["price_resume_available"] and result["idle_green_blocked"]
        assert result["control_status"] == "price_charge_restarted_after_confirmed_stop"
        if handoff:
            smart_readback(hass, "GREEN_CHARGING")
        hass.states.async_set("switch.ev_charger", "off")
        hass.states.async_set("sensor.hw_power", 6, {"unit_of_measurement": "W"})
        assert not (await tick(c, 3))["price_resume_available"]
        hass.states.async_set("binary_sensor.ev_charging", "off")
        hass.states.async_set("sensor.ev_report", datetime.now(timezone.utc).isoformat())
        assert (await tick(c, 3))["price_resume_available"]
        assert calls == before
        await c.async_resume_price()
        assert price_plan_state(await tick(c, 4)) == "charging"
        assert calls.count(("capped_start", 16)) == 2
        prices(hass, .40)
        await tick(c, 4)
        assert calls.count(("switch", "off")) == 2
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_resume_recovery_commit_failure_preserves_pause_and_used_quarters(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        # Two already used quarters stay spent across the full coordinator reload.
        q = int(datetime.now(timezone.utc).timestamp() // 900) * 900
        c._price_grants = {q - 1800: q + 86400, q - 900: q + 86400}
        stored = c._store_data()
        stored["control"] = released_price_stop(c)
        stored["control"]["price_amps_audit"] = restored_handoff(c)["price_amps_audit"]
        await c.async_shutdown()
        c = PreviewCoordinator(hass, c.entry)
        c.store.async_load = AsyncMock(return_value=stored)
        c.store.async_save = AsyncMock()
        c.store.async_delay_save = Mock()
        c.async_request_refresh = AsyncMock()
        await c.async_initialize()
        data = [{"time": q + i * 900, "price": .30 if i < 0 else .28 if i == 0 else .16}
                for i in range(-4, 14)]
        hass.states.async_set("sensor.price", .28, {"data": data})
        hass.states.async_set("sensor.ev_report", (datetime.now(timezone.utc)-timedelta(minutes=3)).isoformat())
        assert (await tick(c, 2))["price_resume_blocker"] == "price_resume_waiting_for_handoff"
        smart_readback(hass, "GREEN_CHARGING")
        result = await tick(c, 2)
        assert not calls and result["price_resume_available"]
        prior = c.control.as_dict()
        with patch.object(c.store, "async_save", side_effect=OSError("disk full")):
            with pytest.raises(OSError):
                await c.async_resume_price()
        assert c.control.as_dict() == prior and not calls
        await c.async_resume_price()
        result = await tick(c, 3)
        policy = result["rolling_price_policy"]
        assert price_plan_state(result) == "scheduled" and not calls
        assert policy["used_quarters"] == 2 and policy["tier"] == 12
        assert len(policy["quarters"]) == 10 and policy["quarters"][0]["start"] == q + 900
        assert c._store_data()["price_grants"] == stored["price_grants"]
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["operator_stop", "manual_override", "unplug"])
async def test_new_operator_or_unplug_supersedes_recovery_after_unexpected_power(tmp_path, action):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .15)
        await tick(c, 4)
        prices(hass, .40)
        await tick(c, 4)
        hass.states.async_set("sensor.hw_power", 10400, {"unit_of_measurement": "W"})
        await tick(c, 2)
        assert c.control.price_charge["return_only"]
        hass.states.async_set("sensor.hw_power", 6, {"unit_of_measurement": "W"})
        hass.states.async_set("sensor.ev_report", datetime.now(timezone.utc).isoformat())
        assert (await tick(c, 2))["price_resume_available"]
        if action == "operator_stop":
            hass.states.async_set("binary_sensor.ev_charging", "on")
            await c.async_preview_action("stop", vehicle, {})
        elif action == "manual_override":
            await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.ev_charger"},
                                           blocking=True, context=Context(user_id="operator"))
            await hass.async_block_till_done()
        else:
            hass.states.async_set("binary_sensor.evse_plug", "off")
            hass.states.async_set("sensor.hw_power", 4, {"unit_of_measurement": "W"})
        result = await tick(c, 4)
        assert not result["price_resume_available"]
        assert calls.count(("capped_start", 16)) == 1
        if action == "operator_stop":
            hass.states.async_set("binary_sensor.ev_charging", "off")
            hass.states.async_set("sensor.ev_report", datetime.now(timezone.utc).isoformat())
            assert (await tick(c, 2))["price_resume_available"]
            prices(hass, .15)
            assert price_plan_state(await tick(c, 2)) == "stopped"
            await c.async_resume_price()
            assert price_plan_state(await tick(c, 4)) == "charging"
            return
        if action == "unplug":
            assert not c.control.idle_blocked
            assert calls[-1] == ("mode", "Smart")
        else:
            assert c.control.idle_blocked
            assert ("mode", "Smart") not in calls
    finally:
        await close(hass, c)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["vehicle_disconnected", "later_request", "no_price_proof"])
async def test_sticky_b2_audit_cannot_promote_a_later_cable_block(tmp_path, reason):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        await c.async_preview_action("start", vehicle, {"target_range_km": 225, "departure": "now"})
        request = c.sessions[vehicle]
        request.stop("vehicle_disconnected" if reason == "vehicle_disconnected" else "explicit_preview_stop")
        c.control.attachment_ended(request.started_at + 1, charger_unplugged=False)
        assert c.control.price_charge_audit == "price_charge_attachment_protection"
        saved = released_price_stop(c)
        if reason != "later_request":
            request.started_at -= 7200
        if reason == "no_price_proof":
            c._price_grants.clear()
        c.control.restore(saved)
        assert c.control.price_resume_blocker() == "price_resume_no_user_pause"
        c._price_grants[int(datetime.now(timezone.utc).timestamp())] = 1
        c.control.restore(c.control.as_dict())
        assert not (await tick(c, 2))["price_resume_available"]
        assert not calls
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_ambiguous_mode_cannot_turn_unexpected_power_into_resumable_stop(tmp_path):
    hass, c, _, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .15)
        await tick(c, 4)
        prices(hass, .40)
        await tick(c, 4)
        smart_readback(hass, "MANUAL_CHARGING")
        hass.states.async_set("sensor.hw_power", 10400, {"unit_of_measurement": "W"})
        await tick(c, 2)
        smart_readback(hass, "GREEN_CHARGING")
        hass.states.async_set("sensor.hw_power", 6, {"unit_of_measurement": "W"})
        assert (await tick(c, 3))["price_resume_blocker"] == "price_resume_no_user_pause"
        assert calls.count(("capped_start", 16)) == 1
    finally:
        await close(hass, c)
