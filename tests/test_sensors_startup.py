"""Next pre-heat / learning diagnostic sensors and the startup re-plan.

Reuses the narrow Home Assistant stubs from test_preheat_learning and adds the
few sensor-platform names sensor.py imports.
"""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

from test_preheat_learning import COMPONENT, FakeState, _load, modules, set_now  # noqa: F401
from test_preheat_lookahead import EVENING, at, build


class _SensorEntity:
    hass = None

    def async_on_remove(self, _func):
        pass

    def async_write_ha_state(self):
        self.writes = getattr(self, "writes", 0) + 1


@pytest.fixture(scope="module")
def sensor(modules):
    comp_sensor = types.ModuleType("homeassistant.components.sensor")
    comp_sensor.SensorEntity = _SensorEntity
    comp_sensor.SensorDeviceClass = types.SimpleNamespace(TIMESTAMP="timestamp")
    comp_sensor.SensorStateClass = types.SimpleNamespace(MEASUREMENT="measurement")
    config_entries = types.ModuleType("homeassistant.config_entries")
    config_entries.ConfigEntry = object
    entity_platform = types.ModuleType("homeassistant.helpers.entity_platform")
    entity_platform.AddEntitiesCallback = object
    sys.modules.update({
        "homeassistant.components.sensor": comp_sensor,
        "homeassistant.config_entries": config_entries,
        "homeassistant.helpers.entity_platform": entity_platform,
    })
    sys.modules["homeassistant.const"].EntityCategory = types.SimpleNamespace(
        DIAGNOSTIC="diagnostic"
    )
    sys.modules["homeassistant.helpers.event"].async_call_later = (
        lambda *_a, **_k: (lambda: None)
    )
    sys.modules["homeassistant.helpers.dispatcher"].async_dispatcher_connect = (
        lambda *_a, **_k: (lambda: None)
    )
    return _load("hestia_test_component.sensor", COMPONENT / "sensor.py")


class FakeEngine:
    def __init__(self, timer):
        self.timer = timer

    def get_zone_timer(self, zone_id):
        return self.timer if zone_id == self.timer.zone_id else None


def attach(sensor_module, cls, hass, store, timer):
    hass.data = {
        "hestia_scheduler": {
            "store": store,
            "engine": FakeEngine(timer),
            "thermal": timer.thermal,
        }
    }
    entity = cls(hass, "bedroom", "Bedroom")
    entity.hass = hass
    entity._update_state()
    return entity


@pytest.fixture
def dispatched(modules, monkeypatch):
    sent = []
    recorder = lambda _hass, event, zone_id: sent.append((event, zone_id))  # noqa: E731
    monkeypatch.setattr(modules["scheduler_engine"], "async_dispatcher_send", recorder)
    monkeypatch.setattr(modules["thermal_model"], "async_dispatcher_send", recorder)
    return sent


@pytest.fixture
def armed(modules, monkeypatch):
    times = []
    monkeypatch.setattr(
        modules["scheduler_engine"],
        "async_track_point_in_time",
        lambda _hass, _cb, when: times.append(when) or (lambda: None),
    )
    return times


# ---------------------------------------------------------------------------
# Startup re-plan (Change 4)
# ---------------------------------------------------------------------------


def test_startup_without_room_temp_plans_after_first_report(
    modules, sensor, dispatched, armed
):
    slots = [
        {"time": "12:00", "preset": "eco"},
        {"time": "17:00", "preset": "home"},
    ]
    set_now(modules, at(12, 30))
    hass, store, timer = build(modules, slots)
    # Boot: thermostat exists but reports neither room nor preset temps.
    hass.states.values["climate.bedroom"] = FakeState()
    timer.thermal._preset_temp_cache.clear()
    asyncio.run(timer._async_schedule_next())

    assert timer.preheat_dt is None
    assert timer.plan_inputs_ready is False
    preheat = attach(sensor, sensor.HestiaPreHeatSensor, hass, store, timer)
    nxt = attach(sensor, sensor.HestiaNextPreHeatSensor, hass, store, timer)
    assert preheat._attr_extra_state_attributes["lead_minutes"] is None
    assert nxt._attr_native_value is None

    # First real report: 18 °C room, Home = 20 °C → 120 min at 1 °C/h.
    hass.states.values["climate.bedroom"] = FakeState(
        current_temperature=18.0, home_temp=20.0, eco_temp=16.0
    )
    armed.clear()
    dispatched.clear()
    timer._on_temp_state_change(None)

    assert armed == [at(15)]
    assert timer.preheat_dt == at(15)
    assert ("hestia_scheduler_preheat_update", "bedroom") in dispatched
    preheat._update_state()
    nxt._update_state()
    assert preheat._attr_extra_state_attributes["lead_minutes"] == 120
    assert nxt._attr_native_value == at(15)

    # A repeated identical report neither re-arms nor re-dispatches.
    armed.clear()
    dispatched.clear()
    timer._on_temp_state_change(None)
    assert armed == []
    assert dispatched == []


def test_lead_is_zero_only_once_inputs_are_known(modules, sensor):
    set_now(modules, at(12, 30))
    hass, store, timer = build(modules, EVENING, room=21.0)
    asyncio.run(timer._async_schedule_next())

    preheat = attach(sensor, sensor.HestiaPreHeatSensor, hass, store, timer)
    assert timer.plan_inputs_ready is True
    assert preheat._attr_extra_state_attributes["lead_minutes"] == 0


# ---------------------------------------------------------------------------
# Next pre-heat sensor (Change 2)
# ---------------------------------------------------------------------------


def test_next_preheat_planned_running_and_following(modules, sensor):
    set_now(modules, at(12, 30))
    hass, store, timer = build(modules, EVENING)  # room 15 °C, 1 °C/h
    timer.active_slot = store.async_get_zone("bedroom").days["mon"][0]
    asyncio.run(timer._async_schedule_next())
    entity = attach(sensor, sensor.HestiaNextPreHeatSensor, hass, store, timer)

    # Planned: 17:00 Home (20 °C) is capped to a 240 min lead → 13:00.
    assert entity._attr_native_value == at(13)
    attrs = entity._attr_extra_state_attributes
    assert attrs["active"] is False
    assert (attrs["target_slot_time"], attrs["lead_minutes"]) == ("17:00", 240)
    assert attrs["target_temperature"] == 20.0
    assert attrs["resolved_target_temp"] == 20.0
    assert attrs["holiday_return"] is False
    assert attrs["target_transition"] == at(17).isoformat()

    # Running: starts late at 13:30 and keeps that start through the
    # intermediate 16:00 slot, which re-plans the timer.
    set_now(modules, at(13, 30))
    asyncio.run(timer._async_schedule_next())
    set_now(modules, at(16))
    sixteen = store.async_get_zone("bedroom").days["mon"][1]
    asyncio.run(timer._async_on_transition(sixteen, at(16)))
    entity._update_state()
    assert entity._attr_native_value == at(13, 30)
    assert entity._attr_extra_state_attributes["active"] is True
    assert entity._attr_extra_state_attributes["lead_minutes"] == 210

    # Target slot reached (short of target, learning continues): the sensor
    # moves on to the 22:00 slot's planned start.
    set_now(modules, at(17))
    seventeen = store.async_get_zone("bedroom").days["mon"][2]
    asyncio.run(timer._async_on_transition(seventeen, at(17)))
    entity._update_state()
    assert timer.preheating is True
    assert entity._attr_extra_state_attributes["active"] is False
    assert entity._attr_extra_state_attributes["target_slot_time"] == "22:00"
    assert entity._attr_native_value == timer.preheat_dt


def test_next_preheat_unknown_when_none_needed(modules, sensor):
    set_now(modules, at(12, 30))
    hass, store, timer = build(modules, EVENING, room=21.0)
    asyncio.run(timer._async_schedule_next())
    entity = attach(sensor, sensor.HestiaNextPreHeatSensor, hass, store, timer)

    assert entity._attr_native_value is None
    assert entity._attr_extra_state_attributes == {"active": False}


# ---------------------------------------------------------------------------
# Learning diagnostic sensors (Change 3)
# ---------------------------------------------------------------------------


def test_learning_sensors_follow_learning_and_service_changes(
    modules, sensor, dispatched
):
    from dataclasses import replace

    set_now(modules, at(12))
    hass, store, timer = build(modules, EVENING)
    rate = attach(sensor, sensor.HestiaBaseHeatRateSensor, hass, store, timer)
    loss = attach(sensor, sensor.HestiaLossFactorSensor, hass, store, timer)
    assert sensor._HestiaThermalSensor._events == (
        "hestia_scheduler_zone_updated", "hestia_scheduler_thermal_updated",
    )
    assert (rate._attr_native_value, loss._attr_native_value) == (1.0, 0.03)
    assert rate._attr_extra_state_attributes["history_count"] == 0

    # Learning: 2 °C in 60 min = 2 °C/h, EMA alpha 0.5 with one event.
    timer.thermal.record_heat_event("bedroom", 16.0, 18.0, 10.0, 60.0)
    assert ("hestia_scheduler_thermal_updated", "bedroom") in dispatched
    rate._on_event("bedroom")
    assert rate._attr_native_value == 1.5
    assert rate._attr_extra_state_attributes["history_count"] == 1
    assert rate._attr_extra_state_attributes["last_event_completed"] is True
    assert rate.writes == 1

    # Shortfall correction: 1 of 4 °C missing → -15 % cap.
    dispatched.clear()
    timer.thermal.apply_shortfall_correction("bedroom", 1.0, 4.0)
    assert dispatched == [("hestia_scheduler_thermal_updated", "bedroom")]
    rate._on_event("bedroom")
    assert rate._attr_native_value == 1.275

    # set_thermal_parameters / clear_heat_history write the store, then
    # dispatch EVENT_ZONE_UPDATED, which the sensors subscribe to.
    zone = store.async_get_zone("bedroom")
    store.async_update_thermal_params(
        "bedroom", replace(zone.thermal, base_heat_rate=0.8, loss_factor=0.05)
    )
    store.async_clear_heat_history("bedroom")
    rate._on_event("bedroom")
    loss._on_event("bedroom")
    loss._on_event("other_zone")
    assert (rate._attr_native_value, loss._attr_native_value) == (0.8, 0.05)
    assert rate._attr_extra_state_attributes["history_count"] == 0
    assert loss.writes == 1
