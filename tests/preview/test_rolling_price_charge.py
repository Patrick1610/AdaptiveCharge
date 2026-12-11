"""Published price quarters and cable-only Enphase control."""

from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, patch

import pytest

from homeassistant.core import Context, State
from homeassistant.helpers.recorder import DATA_INSTANCE

from custom_components.adaptive_charge_preview.control import FEEDBACK_TIMEOUT
from custom_components.adaptive_charge_preview.coordinator import PreviewCoordinator
from custom_components.adaptive_charge_preview.core.economics import quarter_imports, rolling_import_policy
from custom_components.adaptive_charge_preview.core.models import Tariff
from custom_components.adaptive_charge_preview.price_history import recorded_import_quarters

from .test_control import close, controlled, tick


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
    return hass, coordinator, vehicle, calls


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
        assert policy["reason"] == "at_or_above_rolling_mean"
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
        assert calls == [("mode", "Manual"), ("switch", "on")]
        assert result["physical"]["positive"]
        assert result["rolling_price_policy"]["mean_eur_kwh"] == pytest.approx(.30)
        assert c.sessions == {} and c.control.grant is None

        prices(hass, .30)
        await tick(c, 5)
        assert calls == [("mode", "Manual"), ("switch", "on"), ("switch", "off"), ("mode", baseline)]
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
        assert calls == [("mode", "Manual"), ("switch", "on"), ("switch", "off"), ("mode", "Smart")]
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
        assert calls == [("mode", "Manual"), ("switch", "off"), ("mode", "Smart")]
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
        assert calls == [("mode", "Manual"), ("switch", "on"), ("switch", "off")]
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
        assert calls[-1] == ("switch", "on")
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
        assert calls == [("mode", "Manual"), ("switch", "on"), ("switch", "on"), ("switch", "off"), ("mode", "Smart")]
        assert c.control.price_charge is None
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
        assert calls == [("mode", "Manual"), ("switch", "on"), ("switch", "off")]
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
        assert calls == [("mode", "Manual"), ("switch", "on"), ("switch", "off"), ("mode", "Smart")]
        assert c.control.price_charge is None
    finally:
        await close(hass, c)


@pytest.mark.asyncio
async def test_stop_during_mode_handoff_remains_effective_when_cable_readback_drops(tmp_path):
    hass, c, vehicle, calls = await idle_charger(tmp_path, ai=True)
    try:
        prices(hass, .18)
        await tick(c, 3)
        prices(hass, .40)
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
        assert c.control.price_charge is None
        assert calls.count(("switch", "off")) == 1
        assert hass.states.get("switch.ev_charger").state == "on"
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
        assert calls[:4] == [("mode", "Manual"), ("switch", "on"), ("switch", "off"), ("mode", "Smart")]
        assert c.control.price_charge is None
        assert c.control.owns(vehicle)
        assert c.sessions[vehicle].target_km == 225
    finally:
        await close(hass, c)
