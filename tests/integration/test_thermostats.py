"""Thermostats without presets, that cool, take a range, or are out of reach."""
from datetime import datetime, timedelta, timezone

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from conftest import DOMAIN, STORAGE_KEY, Thermostat, add_thermostats, advance, schedule_zone

MONDAY = datetime(2026, 11, 23, tzinfo=timezone.utc)
HEATING = [
    {"time": "07:00", "temperature": 20},
    {"time": "09:00", "temperature": 16},
    {"time": "17:00", "temperature": 20.5},
]


def at(hours):
    return MONDAY + timedelta(hours=hours)


def sensor(hass, key, zone_id="t"):
    return hass.states.get(f"sensor.hestia_{zone_id}_{key}")


async def start(hass, freezer, thermostat, slots, hours=8, **data):
    await add_thermostats(hass, thermostat)
    freezer.move_to(at(hours))
    entry = await schedule_zone(hass, slots, **data)
    return entry


async def set_holiday(hass):
    await hass.services.async_call(DOMAIN, "set_holiday", {"until_text": "3d"}, blocking=True)
    await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# Thermostats without presets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("options", "modes", "expected", "label"), [
    ({}, ("off", "heat"), 12.0, "12.0°C"),
    ({"mode": "cool"}, ("off", "cool"), 30.0, "12.0–30.0°C"),
    ({"mode": "heat_cool", "ranged": True, "single": False},
     ("off", "heat_cool"), (12.0, 30.0), "12.0–30.0°C"),
    # Presets, but not the Away that is Holiday mode's default.
    ({"presets": ["eco"]}, ("off", "heat"), 12.0, "12.0°C"),
])
async def test_holiday_without_the_away_preset(
    hass, freezer, hass_ws_client, options, modes, expected, label
):
    thermostat = Thermostat(modes=modes, **options)
    await start(hass, freezer, thermostat, HEATING)
    await set_holiday(hass)
    assert thermostat.calls[-1] == expected
    assert sensor(hass, "schedule").state == label

    zone = hass.data[DOMAIN].coordinators["t"].to_api()
    assert zone["preset_modes"] == options.get("presets", [])
    assert zone["holiday_target"]["preset"] is None
    with pytest.raises(ServiceValidationError, match="not supported"):
        await hass.services.async_call(DOMAIN, "set_zone_schedule", {
            "zone_id": "t", "day": "mon", "slots": [{"time": "07:00", "preset": "home"}],
        }, blocking=True)


# ---------------------------------------------------------------------------
# Cooling and ranges
# ---------------------------------------------------------------------------


async def test_cooling_starts_early_and_learns_its_own_rate(hass, freezer):
    thermostat = Thermostat(mode="cool", room=27.0)
    slots = [{"time": "09:00", "temperature": 28}, {"time": "17:00", "temperature": 24}]
    await start(hass, freezer, thermostat, slots, hours=8)
    await advance(hass, freezer, at(9))
    assert thermostat.calls[-1] == 28

    # 27 → 24 °C at 1 °C/h with the 10 % margin: 198 min before 17:00.
    begin = at(17) - timedelta(minutes=198)
    preheat = sensor(hass, "next_pre_heat")
    assert (preheat.state, preheat.attributes["mode"]) == (begin.isoformat(), "cool")
    await advance(hass, freezer, begin)
    assert thermostat.calls[-1] == 24
    assert sensor(hass, "pre_heat").state == "precooling"

    freezer.move_to(begin + timedelta(minutes=90))
    thermostat.report(room=24.2)
    await hass.async_block_till_done()
    zone = hass.data[DOMAIN].store.zones["t"]
    assert (len(zone.thermal.history), len(zone.cooling.history)) == (0, 1)
    assert zone.thermal.base_heat_rate == 1.0
    # 2.8 °C in 90 min = 1.87 °C/h, averaged with the initial 1.0.
    assert zone.cooling.base_heat_rate == pytest.approx(1.43, abs=0.01)
    [marker] = zone.preheat_markers["mon"].values()
    assert (marker.cooling, marker.completed) == (True, True)
    assert sensor(hass, "base_heat_rate").attributes["cooling_history_count"] == 1


async def test_a_higher_cooling_target_is_never_applied_early(hass, freezer):
    thermostat = Thermostat(mode="cool", room=22.0)
    slots = [{"time": "09:00", "temperature": 21}, {"time": "17:00", "temperature": 25}]
    await start(hass, freezer, thermostat, slots, hours=10)
    assert sensor(hass, "next_pre_heat").state == "unknown"
    thermostat.calls.clear()
    thermostat.report(room=24.8)
    await advance(hass, freezer, at(16.9))
    assert thermostat.calls == []
    assert hass.data[DOMAIN].store.zones["t"].thermal.base_heat_rate == 1.0


async def test_switching_from_heating_to_cooling_ends_the_preheat(hass, freezer):
    thermostat = Thermostat(room=18.0)
    await start(hass, freezer, thermostat, HEATING, hours=10)
    await advance(hass, freezer, at(16))
    assert sensor(hass, "pre_heat").state == "preheating"
    thermostat.report(mode="cool")
    await hass.async_block_till_done()
    assert sensor(hass, "pre_heat").state != "preheating"
    zone = hass.data[DOMAIN].store.zones["t"]
    assert (zone.thermal.history, zone.cooling.history) == ([], [])


RANGED = [
    {"time": "07:00", "temperature": 20, "temperature_high": 25},
    {"time": "09:00", "temperature": 16},
    {"time": "17:00", "temperature": 20, "temperature_high": 24},
]


@pytest.mark.parametrize("single", [False, True])
async def test_range_thermostat(hass, freezer, single):
    """Both limits are set; one that the slot leaves out stays where it is."""
    thermostat = Thermostat(mode="heat_cool", ranged=True, single=single, room=21.0)
    await start(hass, freezer, thermostat, RANGED)
    assert thermostat.calls == [(20, 25)]
    assert sensor(hass, "schedule").state == "20.0–25.0°C"
    await advance(hass, freezer, at(9))
    assert thermostat.calls[-1] == (16, 25)
    await advance(hass, freezer, at(12))
    assert sensor(hass, "next_pre_heat").state == "unknown"

    # Too warm: cooling to 24 starts before 17:00.
    thermostat.report(room=26.0)
    await hass.async_block_till_done()
    assert sensor(hass, "pre_heat").attributes["mode"] == "cool"
    # Too cold: heating to 20 does.
    thermostat.report(room=18.0)
    await hass.async_block_till_done()
    preheat = sensor(hass, "next_pre_heat")
    assert (preheat.attributes["mode"], preheat.state) == (
        "heat", (at(17) - timedelta(minutes=132)).isoformat()
    )
    await advance(hass, freezer, at(17))
    assert thermostat.calls[-1] == (20, 24)


@pytest.mark.parametrize(("mode", "expected"), [("heat", 20), ("cool", 24)])
async def test_slot_with_two_temperatures_on_a_single_target_thermostat(
    hass, freezer, mode, expected
):
    thermostat = Thermostat(mode=mode, room=22.0)
    await start(hass, freezer, thermostat, RANGED, hours=18)
    assert thermostat.calls[-1] == expected


async def test_automatic_mode_with_one_target_does_not_cool_early(hass, freezer):
    """A lower target is a setback there, not a wish for cooling."""
    thermostat = Thermostat(mode="heat_cool", room=21.0)
    await start(hass, freezer, thermostat, HEATING, hours=8)
    assert sensor(hass, "next_pre_heat").state == "unknown"


async def test_two_temperatures_are_validated_and_stored(hass, freezer, hass_storage):
    await start(hass, freezer, Thermostat(mode="heat_cool", ranged=True), RANGED)
    for slot, message in (
        ({"temperature": 22, "temperature_high": 20}, "below temperature"),
        ({"preset": "home", "temperature_high": 20}, "not supported"),
        ({"temperature": 20, "temperature_high": "x"}, "Invalid temperature_high"),
    ):
        with pytest.raises(ServiceValidationError, match=message):
            await hass.services.async_call(DOMAIN, "set_zone_schedule", {
                "zone_id": "t", "day": "mon", "slots": [{"time": "07:00", **slot}],
            }, blocking=True)
    store = hass.data[DOMAIN].store
    await store.async_save()
    [zone] = hass_storage[STORAGE_KEY]["data"]["zones"]
    assert type(store.zones["t"]).from_dict(zone).days == store.zones["t"].days
    assert zone["days"]["mon"][0]["temperature_high"] == 25


async def test_presets_have_a_temperature_for_heating_and_one_for_cooling(hass, freezer):
    thermostat = Thermostat(presets=["home", "away"], room=22.0)
    await start(hass, freezer, thermostat, [{"time": "07:00", "preset": "home"}])
    thermal = hass.data[DOMAIN].thermal
    thermostat.set(target_temperature=20.0)
    thermostat.report()
    await hass.async_block_till_done()
    thermostat.set(target_temperature=25.0)
    thermostat.report(mode="cool")
    await hass.async_block_till_done()
    assert thermal.resolve_preset_temp("t", "home", "heat") == 20.0
    assert thermal.resolve_preset_temp("t", "home", "cool") == 25.0

    for mode, temperature in (("heat", 19), ("cool", 26)):
        await hass.services.async_call(DOMAIN, "set_preset_temperature", {
            "zone_id": "t", "preset": "away", "temperature": temperature, "mode": mode,
        }, blocking=True)
        assert thermal.resolve_preset_temp("t", "away", mode) == temperature


# ---------------------------------------------------------------------------
# Thermostats that do not take a command
# ---------------------------------------------------------------------------


async def test_a_change_missed_while_offline_is_applied_on_return(hass, freezer):
    thermostat = Thermostat(room=21.0)
    await start(hass, freezer, thermostat, HEATING)
    thermostat.calls.clear()
    thermostat.report(available=False)
    await advance(hass, freezer, at(9))
    assert thermostat.calls == []
    assert sensor(hass, "schedule").attributes["applied"] is False

    # An edit in the meantime does not lose it.
    await hass.services.async_call(DOMAIN, "set_zone_schedule", {
        "zone_id": "t", "day": "wed", "slots": HEATING,
    }, blocking=True)
    freezer.move_to(at(9.5))
    thermostat.report(available=True)
    await hass.async_block_till_done()
    assert thermostat.calls == [16]
    assert sensor(hass, "schedule").attributes["applied"] is True


async def test_only_the_latest_change_is_applied_on_return(hass, freezer):
    thermostat = Thermostat(room=21.0)
    await start(hass, freezer, thermostat, HEATING)
    thermostat.calls.clear()
    thermostat.report(available=False)
    await advance(hass, freezer, at(9))
    await advance(hass, freezer, at(17))
    freezer.move_to(at(18))
    thermostat.report(available=True)
    await hass.async_block_till_done()
    async_fire_time_changed(hass, at(18.1))
    await hass.async_block_till_done()
    assert thermostat.calls == [20.5]


async def test_a_failed_command_is_repeated(hass, freezer, caplog):
    thermostat = Thermostat(room=21.0)
    await start(hass, freezer, thermostat, HEATING)
    thermostat.calls.clear()
    for error in (HomeAssistantError("no answer"), TimeoutError("late")):
        thermostat.error = error
        await advance(hass, freezer, at(9) if isinstance(error, HomeAssistantError)
                      else at(9) + timedelta(seconds=61))
        assert sensor(hass, "schedule").attributes["applied"] is False
    assert caplog.text.count("trying again") >= 1
    thermostat.error = None
    await advance(hass, freezer, at(9) + timedelta(seconds=125))
    assert thermostat.calls == [16]
    # The rest of the day was never held up.
    await advance(hass, freezer, at(17))
    assert thermostat.calls[-1] == 20.5


async def test_a_refused_command_is_reported_and_not_repeated(hass, freezer, caplog):
    thermostat = Thermostat(room=21.0)  # accepts 7–35 °C
    await start(hass, freezer, thermostat, [
        {"time": "07:00", "temperature": 20}, {"time": "09:00", "temperature": 5},
    ])
    await advance(hass, freezer, at(9))
    assert sensor(hass, "schedule").attributes["applied"] is False
    await advance(hass, freezer, at(9.1))
    assert caplog.text.count("the thermostat refused 5.0°C") == 1


async def test_a_change_still_open_at_shutdown_is_applied_after_the_restart(
    hass, freezer, hass_storage
):
    thermostat = Thermostat(room=21.0)
    await start(hass, freezer, thermostat, HEATING)
    thermostat.report(available=False)
    await advance(hass, freezer, at(9))
    hub = hass.data[DOMAIN]
    freezer.move_to(at(10))
    assert hub.engine.unapplied_zones() == ["t"]
    await hub.store.async_set_shutdown_time(at(10).isoformat(), hub.engine.unapplied_zones())
    assert hass_storage[STORAGE_KEY]["data"]["unapplied_zones"] == ["t"]

    # The same hub starts again, as after a restart.
    await hub.engine.async_stop()
    hub.engine._timers["t"]._command = None
    thermostat.calls.clear()
    thermostat.report(available=True)
    await hub.engine.async_start()
    await hass.async_block_till_done()
    assert thermostat.calls == [16]


async def test_holiday_set_while_the_thermostat_is_still_starting(hass, freezer):
    """Which target it can take is only known once it has reported its presets."""
    freezer.move_to(at(8))
    await schedule_zone(hass, HEATING)
    await set_holiday(hass)
    assert sensor(hass, "schedule").state == "away"
    thermostat = Thermostat(modes=("off", "heat"))
    await add_thermostats(hass, thermostat)
    await advance(hass, freezer, at(8.05))  # its actions may be registered last
    assert thermostat.calls == [12.0]
    assert sensor(hass, "schedule").state == "12.0°C"
