"""Unit tests for continued pre-heat learning and persisted markers.

The repository's small unit suite intentionally avoids installing all of Home
Assistant.  These tests load the integration modules with narrow HA API stubs
and exercise the real store, thermal model and ZoneTimer methods.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import enum
import importlib.util
from pathlib import Path
import sys
import types

import pytest


COMPONENT = (
    Path(__file__).parents[1] / "custom_components" / "hestia_scheduler"
)


def _install_ha_stubs() -> types.ModuleType:
    homeassistant = types.ModuleType("homeassistant")
    util = types.ModuleType("homeassistant.util")
    dt = types.ModuleType("homeassistant.util.dt")
    dt.utcnow = lambda: datetime.now(timezone.utc)
    dt.as_utc = lambda value: value.astimezone(timezone.utc)
    dt.as_local = lambda value: value
    dt.parse_datetime = datetime.fromisoformat
    util.dt = dt

    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = object
    core.callback = lambda func: func

    helpers = types.ModuleType("homeassistant.helpers")
    storage = types.ModuleType("homeassistant.helpers.storage")

    class Store:
        def __init__(self, *_args, **_kwargs):
            pass

        def async_delay_save(self, *_args, **_kwargs):
            pass

    storage.Store = Store
    event = types.ModuleType("homeassistant.helpers.event")
    event.async_track_point_in_time = lambda *_a, **_k: (lambda: None)
    event.async_track_state_change_event = lambda *_a, **_k: (lambda: None)
    event.async_track_time_interval = lambda *_a, **_k: (lambda: None)
    event.async_call_later = lambda *_a, **_k: (lambda: None)

    components = types.ModuleType("homeassistant.components")
    climate = types.ModuleType("homeassistant.components.climate")
    climate.SERVICE_SET_PRESET_MODE = "set_preset_mode"
    climate.SERVICE_SET_TEMPERATURE = "set_temperature"
    climate.ATTR_PRESET_MODE = "preset_mode"
    climate.ClimateEntityFeature = enum.IntFlag(
        "ClimateEntityFeature", {"TARGET_TEMPERATURE": 1, "TARGET_TEMPERATURE_RANGE": 2}
    )
    ha_const = types.ModuleType("homeassistant.const")
    ha_const.ATTR_TEMPERATURE = "temperature"
    ha_const.STATE_UNAVAILABLE = "unavailable"
    ha_const.STATE_UNKNOWN = "unknown"
    exceptions = types.ModuleType("homeassistant.exceptions")
    exceptions.ServiceValidationError = type("ServiceValidationError", (Exception,), {})
    exceptions.ServiceNotFound = type(
        "ServiceNotFound", (exceptions.ServiceValidationError,), {}
    )

    modules = {
        "homeassistant": homeassistant,
        "homeassistant.util": util,
        "homeassistant.util.dt": dt,
        "homeassistant.core": core,
        "homeassistant.helpers": helpers,
        "homeassistant.helpers.storage": storage,
        "homeassistant.helpers.event": event,
        "homeassistant.components": components,
        "homeassistant.components.climate": climate,
        "homeassistant.const": ha_const,
        "homeassistant.exceptions": exceptions,
    }
    sys.modules.update(modules)
    return dt


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def modules():
    dt = _install_ha_stubs()
    package_name = "hestia_test_component"
    package = types.ModuleType(package_name)
    package.__path__ = [str(COMPONENT)]
    sys.modules[package_name] = package
    loaded = {"dt": dt}
    for leaf in (
        "const", "holiday", "thermostat", "store", "thermal_model", "scheduler_engine"
    ):
        loaded[leaf] = _load(
            f"{package_name}.{leaf}", COMPONENT / f"{leaf}.py"
        )
    return loaded


class FakeState:
    def __init__(self, state="heat", **attributes):
        self.state = state
        self.attributes = attributes


class FakeStates:
    def __init__(self):
        self.values = {}

    def get(self, entity_id):
        return self.values.get(entity_id)


class FakeServices:
    async def async_call(self, *_args, **_kwargs):
        return None


class FakeHass:
    def __init__(self):
        self.states = FakeStates()
        self.services = FakeServices()

    def async_create_task(self, coroutine):
        # Like Home Assistant: the task runs at once, up to its first wait.
        return asyncio.Task(
            coroutine, loop=asyncio.get_running_loop(), eager_start=True
        )


def make_store(store_module, *, base_rate=1.0):
    zone = store_module.ZoneConfig(
        zone_id="bedroom",
        name="Bedroom",
        climate_entity="climate.bedroom",
        thermal=store_module.ZoneThermalParams(
            base_heat_rate=base_rate,
            loss_factor=0.03,
        ),
        days={
            "mon": [
                store_module.ScheduleSlot("12:00", temperature=18.0),
                store_module.ScheduleSlot("17:00", temperature=20.0),
                store_module.ScheduleSlot("21:30", temperature=16.0),
            ],
        },
    )
    store = object.__new__(store_module.ScheduleStorage)
    store.zones = OrderedDict([(zone.zone_id, zone)])
    store.async_schedule_save = lambda: None
    return store


def make_timer(modules, now, *, start=18.0, target=20.0, current=19.0):
    store_module = modules["store"]
    thermal_module = modules["thermal_model"]
    scheduler = modules["scheduler_engine"]
    hass = FakeHass()
    hass.states.values["climate.bedroom"] = FakeState(
        current_temperature=current, temperature=target
    )
    store = make_store(store_module)
    thermal = thermal_module.ThermalModel(hass, store)
    timer = scheduler.ZoneTimer(hass, "bedroom", store, thermal, object())
    target_dt = now
    timer.cycle = scheduler.PreheatCycle(
        slot=store_module.ScheduleSlot("17:00", temperature=target),
        slot_dt=target_dt,
        slot_day="mon",
        started_at=target_dt - timedelta(hours=2),
        start_temp=start,
        outside_temp=10.0,
        target_temp=target,
    )
    timer.active_slot = store_module.ScheduleSlot("12:00", temperature=start)
    timer._write_preheat_marker(start, completed=False)

    async def no_op(*_args, **_kwargs):
        return None

    timer._async_apply_slot = no_op
    timer._async_schedule_next = no_op
    return hass, store, thermal, timer


def set_now(modules, value):
    modules["dt"].utcnow = lambda: value


def test_missed_target_continues_past_slot_then_completes(modules):
    target_dt = datetime(2026, 11, 23, 17, 0, tzinfo=timezone.utc)
    set_now(modules, target_dt)
    hass, store, _thermal, timer = make_timer(modules, target_dt)
    target_slot = modules["store"].ScheduleSlot("17:00", temperature=20.0)

    asyncio.run(timer._async_on_transition(target_slot, target_dt))

    # A miss no longer changes the model by itself; learning simply continues.
    assert timer.preheating is True
    assert timer.cycle.sample_open is True
    assert store.async_get_zone("bedroom").thermal.base_heat_rate == pytest.approx(1.0)

    reached_at = target_dt + timedelta(minutes=30)
    set_now(modules, reached_at)
    hass.states.values["climate.bedroom"].attributes["current_temperature"] = 19.8
    timer._check_target_reached()

    zone = store.async_get_zone("bedroom")
    assert timer.preheating is False
    assert len(zone.thermal.history) == 1
    assert zone.thermal.history[0].completed is True
    # 1.8 °C in 150 min = 0.72 °C/h, blended 50/50 with the prior 1.0.
    assert zone.thermal.base_heat_rate == pytest.approx(0.86)
    assert zone.preheat_markers["mon"]["17:00"].completed is True
    assert zone.preheat_markers["mon"]["17:00"].reached_temp == pytest.approx(19.8)


def test_incomplete_cycle_stops_and_records_actual_rise_at_next_slot(modules):
    target_dt = datetime(2026, 11, 23, 17, 0, tzinfo=timezone.utc)
    next_dt = datetime(2026, 11, 23, 21, 30, tzinfo=timezone.utc)
    set_now(modules, next_dt)
    hass, store, _thermal, timer = make_timer(
        modules, target_dt, start=18.0, target=20.0, current=19.2
    )
    sleep_slot = modules["store"].ScheduleSlot("21:30", temperature=16.0)

    asyncio.run(timer._async_on_transition(sleep_slot, next_dt))

    zone = store.async_get_zone("bedroom")
    assert timer.preheating is False
    assert len(zone.thermal.history) == 1
    event = zone.thermal.history[0]
    assert event.target_temp == pytest.approx(19.2)
    assert event.minutes_to_reach == pytest.approx(390.0)
    assert event.completed is False
    assert zone.preheat_markers["mon"]["17:00"].completed is False
    assert zone.preheat_markers["mon"]["17:00"].reached_temp == pytest.approx(19.2)


def test_small_rise_is_rejected_and_leaves_the_model_unchanged(modules):
    store = make_store(modules["store"], base_rate=1.0)
    thermal = modules["thermal_model"].ThermalModel(FakeHass(), store)

    rejected = thermal.record_heat_event(
        "bedroom", 19.2, 19.6, 10.0, 120.0, completed=False
    )
    assert rejected.accepted is False
    assert "below the 0.5°C minimum" in rejected.reason
    assert store.async_get_zone("bedroom").thermal.history == []
    assert store.async_get_zone("bedroom").thermal.base_heat_rate == pytest.approx(1.0)


def _simulate_evenings(modules, thermal, *, evenings, true_rate, true_loss, outside):
    """Closed loop: estimate lead, heat at the true rate, record what happened."""
    const = modules["const"]
    start, target = 18.0, 20.0
    lates = []
    for i in range(evenings):
        out = outside[i % len(outside)]
        lead = thermal.estimate_lead_minutes("bedroom", start, target, out)
        rate = true_rate * (1 - true_loss * (const.REF_OUTSIDE_TEMP - out))
        needed = (target - const.PREHEAT_TARGET_TOLERANCE - start) / rate * 60
        lates.append(needed - lead)
        thermal.record_heat_event(
            "bedroom", start, target - const.PREHEAT_TARGET_TOLERANCE, out, needed
        )
    return lates


@pytest.mark.parametrize("initial_rate", [0.5, 1.5])
def test_learning_converges_from_either_side_without_late_arrivals(modules, initial_rate):
    store = make_store(modules["store"], base_rate=initial_rate)
    thermal = modules["thermal_model"].ThermalModel(FakeHass(), store)

    lates = _simulate_evenings(
        modules, thermal, evenings=12, true_rate=0.8, true_loss=0.03,
        outside=[10.0],
    )

    learned = store.async_get_zone("bedroom").thermal
    assert learned.base_heat_rate == pytest.approx(0.8, rel=0.05)
    # Constant outside temperature: the slope is not identifiable and is kept.
    assert learned.loss_factor == pytest.approx(0.03)
    # Once converged, the safety margin keeps every arrival on time or early.
    assert all(late <= 0 for late in lates[3:])


def test_loss_factor_is_learned_only_from_a_spread_of_outside_temperatures(modules):
    store = make_store(modules["store"], base_rate=0.8)
    thermal = modules["thermal_model"].ThermalModel(FakeHass(), store)
    store.async_update_thermal_params(
        "bedroom", replace(store.async_get_zone("bedroom").thermal, loss_factor=0.01)
    )

    _simulate_evenings(
        modules, thermal, evenings=12, true_rate=0.8, true_loss=0.04,
        outside=[2.0, 14.0, 6.0, 10.0, -2.0, 12.0],
    )

    learned = store.async_get_zone("bedroom").thermal
    assert learned.loss_factor == pytest.approx(0.04, abs=0.005)
    assert learned.base_heat_rate == pytest.approx(0.8, rel=0.05)


def test_preheat_markers_round_trip_in_zone_storage(modules):
    store_module = modules["store"]
    zone = make_store(store_module).async_get_zone("bedroom")
    marker = store_module.PreHeatMarker(
        start_time="2026-11-23T15:20:00+00:00",
        target_slot_time="17:00",
        start_temp=18.1,
        reached_temp=19.8,
        completed=True,
    )
    zone.preheat_markers["mon"] = {"17:00": marker}

    restored = store_module.ZoneConfig.from_dict(zone.to_dict())

    assert restored.preheat_markers["mon"]["17:00"] == marker
    assert restored.to_dict()["preheat_markers"]["mon"] == {
        "17:00": {
            "start_time": "2026-11-23T15:20:00+00:00",
            "target_slot_time": "17:00",
            "start_temp": 18.1,
            "reached_temp": 19.8,
            "completed": True,
            "tracking_ended_at": None,
            "cooling": False,
        },
    }


def test_climate_off_stops_tracking_and_marks_cycle_incomplete(modules):
    now = datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc)
    set_now(modules, now)
    hass, store, _thermal, timer = make_timer(modules, now + timedelta(hours=1))
    hass.states.values["climate.bedroom"].state = "off"

    timer._on_temp_state_change(None)

    assert timer.preheating is False
    marker = store.async_get_zone("bedroom").preheat_markers["mon"]["17:00"]
    assert marker.completed is False
    assert marker.tracking_ended_at == now.isoformat()


def _marker(store_module, slot_time, minute, *, completed=False):
    return store_module.PreHeatMarker(
        start_time=f"2026-11-23T{minute}:00+00:00",
        target_slot_time=slot_time,
        start_temp=18.0,
        reached_temp=19.0,
        completed=completed,
        tracking_ended_at=(
            f"2026-11-23T{slot_time}:00+00:00" if completed else None
        ),
    )


def test_two_and_three_preheats_on_one_day_keep_separate_markers(modules):
    store_module = modules["store"]
    store = make_store(store_module)
    slots = [
        {"time": "06:00", "temperature": 20.0},
        {"time": "12:00", "temperature": 20.5},
        {"time": "17:00", "temperature": 21.0},
    ]
    store.async_update_zone_schedule("bedroom", "mon", slots)

    store.async_set_preheat_marker(
        "bedroom", "mon", _marker(store_module, "06:00", "05:15")
    )
    store.async_set_preheat_marker(
        "bedroom", "mon", _marker(store_module, "12:00", "11:00")
    )
    assert set(store.async_get_zone("bedroom").preheat_markers["mon"]) == {
        "06:00", "12:00"
    }

    store.async_set_preheat_marker(
        "bedroom", "mon", _marker(store_module, "17:00", "15:30")
    )
    assert set(store.async_get_zone("bedroom").preheat_markers["mon"]) == {
        "06:00", "12:00", "17:00"
    }


def test_target_reached_early_is_recorded_once_and_the_marker_stays_final(modules):
    target_dt = datetime(2026, 11, 23, 17, 0, tzinfo=timezone.utc)
    set_now(modules, target_dt - timedelta(minutes=20))
    _hass, store, _thermal, timer = make_timer(modules, target_dt, current=19.9)

    timer._check_target_reached()
    timer._check_target_reached()

    assert len(store.async_get_zone("bedroom").thermal.history) == 1
    # The setpoint is held until the slot begins; aborting it must not reopen
    # the finished marker.
    assert timer.preheating is True
    timer._abort_preheat()
    assert timer.preheating is False
    assert store.async_get_zone("bedroom").preheat_markers["mon"]["17:00"].completed


def test_history_expires_a_rolling_week_after_the_event(modules):
    store_module = modules["store"]
    store = make_store(store_module)
    # Two pre-heats on Monday the 23rd: 11:00 → 12:00 and 15:30 → 17:00.
    for slot_time, start in (("12:00", "11:00"), ("17:00", "15:30")):
        store.async_set_preheat_marker(
            "bedroom", "mon", _marker(store_module, slot_time, start, completed=True)
        )
    store.async_set_slot_override(
        "bedroom", "mon:21:30",
        {"at": "2026-11-23T21:30:00+00:00", "restored_preset": "home"},
    )
    next_monday = datetime(2026, 11, 30, tzinfo=timezone.utc)

    # Still inside the week: nothing happens and nothing is reported.
    assert store.async_purge_expired(next_monday + timedelta(hours=10)) == []

    # Each band goes when the clock reaches the point where it started.
    assert store.async_purge_expired(next_monday + timedelta(hours=11)) == ["bedroom"]
    assert set(store.async_get_zone("bedroom").preheat_markers["mon"]) == {"17:00"}
    assert store.async_purge_expired(next_monday + timedelta(hours=16)) == ["bedroom"]
    zone = store.async_get_zone("bedroom")
    assert zone.preheat_markers == {}
    assert set(zone.slot_overrides) == {"mon:21:30"}
    store.async_purge_expired(next_monday + timedelta(hours=22))
    assert store.async_get_zone("bedroom").slot_overrides == {}


def test_next_week_replaces_only_the_same_slot_marker(modules):
    store_module = modules["store"]
    store = make_store(store_module)
    first = _marker(store_module, "17:00", "15:30")
    other = _marker(store_module, "12:00", "11:00")
    replacement = _marker(store_module, "17:00", "16:00", completed=True)

    for marker in (first, other, replacement):
        store.async_set_preheat_marker("bedroom", "mon", marker)

    markers = store.async_get_zone("bedroom").preheat_markers["mon"]
    assert markers["17:00"] == replacement
    assert markers["12:00"] == other


def test_deleting_a_slot_prunes_only_its_marker(modules):
    store_module = modules["store"]
    store = make_store(store_module)
    store.async_set_preheat_marker(
        "bedroom", "mon", _marker(store_module, "12:00", "11:00")
    )
    store.async_set_preheat_marker(
        "bedroom", "mon", _marker(store_module, "17:00", "15:30")
    )

    store.async_update_zone_schedule(
        "bedroom",
        "mon",
        [
            {"time": "12:00", "temperature": 18.0},
            {"time": "21:30", "temperature": 16.0},
        ],
    )

    assert set(store.async_get_zone("bedroom").preheat_markers["mon"]) == {
        "12:00"
    }


def test_deleting_a_slot_prunes_only_its_override(modules):
    store = make_store(modules["store"])
    for key in ("mon:12:00", "mon:17:00", "tue:17:00"):
        store.async_set_slot_override(
            "bedroom", key, {"at": "2026-11-23T12:00:00+00:00"}
        )

    store.async_update_zone_schedule(
        "bedroom", "mon", [{"time": "12:00", "temperature": 18.0}]
    )

    assert set(store.async_get_zone("bedroom").slot_overrides) == {"mon:12:00"}


def test_legacy_weekday_marker_migrates_to_target_slot_key(modules):
    store_module = modules["store"]
    zone = make_store(store_module).async_get_zone("bedroom")
    data = zone.to_dict()
    data["preheat_markers"] = {
        "mon": {
            "start_time": "2026-11-23T15:20:00+00:00",
            "target_slot_time": "17:00",
            "start_temp": 18.1,
            "reached_temp": 19.8,
            "completed": True,
        }
    }

    restored = store_module.ZoneConfig.from_dict(data)

    assert set(restored.preheat_markers["mon"]) == {"17:00"}
    assert restored.preheat_markers["mon"]["17:00"].completed is True
    assert restored.preheat_markers["mon"]["17:00"].tracking_ended_at is None


def test_async_load_persists_legacy_marker_migration(modules):
    set_now(modules, datetime(2026, 11, 24, tzinfo=timezone.utc))
    store_module = modules["store"]
    zone_data = make_store(store_module).async_get_zone("bedroom").to_dict()
    zone_data["preheat_markers"] = {
        "mon": {
            "start_time": "2026-11-23T15:20:00+00:00",
            "target_slot_time": "17:00",
            "start_temp": 18.1,
            "reached_temp": 19.8,
            "completed": True,
        }
    }

    class FakePersistentStore:
        saved = None

        async def async_load(self):
            return {"zones": [zone_data]}

        def async_delay_save(self, data_func, _delay):
            self.saved = data_func()

    storage = store_module.ScheduleStorage(None)
    storage._store = FakePersistentStore()

    asyncio.run(storage.async_load())

    assert storage._store.saved["zones"][0]["preheat_markers"]["mon"] == {
        "17:00": {
            "start_time": "2026-11-23T15:20:00+00:00",
            "target_slot_time": "17:00",
            "start_temp": 18.1,
            "reached_temp": 19.8,
            "completed": True,
            "tracking_ended_at": None,
            "cooling": False,
        }
    }


def test_overlapping_preheat_is_recorded_before_new_one_starts(modules):
    first_target = datetime(2026, 11, 23, 17, 0, tzinfo=timezone.utc)
    overlap_at = datetime(2026, 11, 23, 20, 0, tzinfo=timezone.utc)
    set_now(modules, overlap_at)
    _hass, store, _thermal, timer = make_timer(
        modules, first_target, start=18.0, target=20.0, current=19.2
    )
    next_slot = modules["store"].ScheduleSlot("21:30", temperature=21.0)
    next_target = datetime(2026, 11, 23, 21, 30, tzinfo=timezone.utc)

    asyncio.run(timer._async_start_preheat(
        modules["scheduler_engine"].PreheatPlan(next_slot, next_target, overlap_at, 90)
    ))

    zone = store.async_get_zone("bedroom")
    assert len(zone.thermal.history) == 1
    assert zone.thermal.history[0].completed is False
    assert (
        zone.preheat_markers["mon"]["17:00"].tracking_ended_at
        == overlap_at.isoformat()
    )
    assert zone.preheat_markers["mon"]["21:30"].tracking_ended_at is None
    assert timer.cycle.slot.time == "21:30"
    assert timer.preheating is True


def test_cross_midnight_marker_is_filed_under_target_day(modules):
    store_module = modules["store"]
    scheduler = modules["scheduler_engine"]
    thermal_module = modules["thermal_model"]
    start_at = datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc)  # Sunday
    target_at = datetime(2026, 11, 23, 6, 0, tzinfo=timezone.utc)  # Monday
    set_now(modules, start_at)
    hass = FakeHass()
    hass.states.values["climate.bedroom"] = FakeState(
        current_temperature=18.0, temperature=20.0
    )
    store = make_store(store_module)
    store.async_update_zone_schedule(
        "bedroom", "mon", [{"time": "06:00", "temperature": 20.0}]
    )
    thermal = thermal_module.ThermalModel(hass, store)
    timer = scheduler.ZoneTimer(hass, "bedroom", store, thermal, object())

    asyncio.run(
        timer._async_start_preheat(scheduler.PreheatPlan(
            store_module.ScheduleSlot("06:00", temperature=20.0), target_at,
            start_at, 390,
        ))
    )

    zone = store.async_get_zone("bedroom")
    assert "sun" not in zone.preheat_markers
    assert zone.preheat_markers["mon"]["06:00"].start_time == start_at.isoformat()
