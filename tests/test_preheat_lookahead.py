"""Look-ahead pre-heat and Holiday mode return-target tests.

Reuses the narrow Home Assistant stubs from test_preheat_learning so the real
store, thermal model and ZoneTimer code is exercised.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest

from test_preheat_learning import FakeHass, FakeState, modules, set_now  # noqa: F401

MON = datetime(2026, 11, 23, tzinfo=timezone.utc)  # a Monday


def at(hour: int, minute: int = 0, day: int = 0) -> datetime:
    return MON + timedelta(days=day, hours=hour, minutes=minute)


class RecordingServices:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []

    async def async_call(self, domain, service, data, *_args, **_kwargs):
        self.calls.append((domain, service, dict(data)))


def build(modules, slots, *, room=15.0, base_rate=1.0, presets=None):
    """ZoneTimer for a zone whose Monday schedule is ``slots``."""
    store_module = modules["store"]
    hass = FakeHass()
    hass.services = RecordingServices()
    hass.states.values["climate.bedroom"] = FakeState(current_temperature=room)
    zone = store_module.ZoneConfig(
        zone_id="bedroom",
        name="Bedroom",
        climate_entity="climate.bedroom",
        thermal=store_module.ZoneThermalParams(
            base_heat_rate=base_rate,
            loss_factor=0.03,
            preset_temperatures=dict(presets or {}),
        ),
        days={"mon": [store_module.ScheduleSlot(**slot) for slot in slots]},
    )
    store = object.__new__(store_module.ScheduleStorage)
    store.zones = OrderedDict([(zone.zone_id, zone)])
    store.holiday = None
    store.async_schedule_save = lambda: None
    thermal = modules["thermal_model"].ThermalModel(hass, store)
    thermal.update_preset_cache("bedroom")
    timer = modules["scheduler_engine"].ZoneTimer(
        hass, "bedroom", store, thermal, object()
    )
    return hass, store, timer


def climate_targets(hass):
    return [
        data.get("temperature", data.get("preset_mode"))
        for _domain, _service, data in hass.services.calls
    ]


# Room 15 °C, 1 °C/h: the 16:00 slot (16 °C) needs 60 min, the 17:00 Home
# slot (20 °C) needs 300 min, capped to 240 → starts at 13:00, before 16:00.
EVENING = [
    {"time": "12:00", "temperature": 9.0},
    {"time": "16:00", "temperature": 16.0},
    {"time": "17:00", "temperature": 20.0},
    {"time": "22:00", "temperature": 18.0},
]


def test_lookahead_picks_warmer_later_slot_with_earlier_start(modules):
    set_now(modules, at(12, 30))
    _hass, store, timer = build(modules, EVENING)
    zone = store.async_get_zone("bedroom")
    next_slot, next_dt = modules["scheduler_engine"].find_next_slot(zone, at(12, 30))

    plan = timer._plan_preheat(zone, at(12, 30), next_slot, next_dt, False)

    assert (
        plan.slot.time, plan.slot_dt, plan.start, plan.lead_minutes, plan.holiday_return
    ) == ("17:00", at(17), at(13), 240, False)


def test_without_lookahead_need_plan_stays_on_next_slot(modules):
    # Room already 19.5 °C: the 17:00 slot needs only 33 min (30 min × 1.10
    # safety factor), so the 16:00 slot (no heating needed) is followed by an
    # ordinary 16:27 start.
    set_now(modules, at(12, 30))
    _hass, store, timer = build(modules, EVENING, room=19.5)
    zone = store.async_get_zone("bedroom")
    next_slot, next_dt = modules["scheduler_engine"].find_next_slot(zone, at(12, 30))

    plan = timer._plan_preheat(zone, at(12, 30), next_slot, next_dt, False)
    assert (plan.slot.time, plan.start) == ("17:00", at(16, 27))


def test_slots_beyond_the_lead_cap_window_are_not_considered(modules):
    slots = [
        {"time": "08:00", "temperature": 9.0},
        {"time": "09:00", "temperature": 9.5},
        {"time": "20:00", "temperature": 20.0},
    ]
    set_now(modules, at(8, 30))
    _hass, store, timer = build(modules, slots)
    zone = store.async_get_zone("bedroom")
    next_slot, next_dt = modules["scheduler_engine"].find_next_slot(zone, at(8, 30))

    assert timer._plan_preheat(zone, at(8, 30), next_slot, next_dt, False) is None


def test_schedule_next_starts_lookahead_preheat_and_intermediate_slot_keeps_it(modules):
    set_now(modules, at(13, 30))
    hass, store, timer = build(modules, EVENING)
    timer.active_slot = store.async_get_zone("bedroom").days["mon"][0]

    asyncio.run(timer._async_schedule_next())

    assert timer.preheating is True
    assert timer.cycle.slot.time == "17:00"
    assert climate_targets(hass) == [20.0]
    assert store.async_get_zone("bedroom").preheat_markers["mon"]["17:00"]

    # The cooler 16:00 slot arrives mid pre-heat: it must not set 16 °C.
    set_now(modules, at(16))
    sixteen = store.async_get_zone("bedroom").days["mon"][1]
    asyncio.run(timer._async_on_transition(sixteen, at(16)))

    assert climate_targets(hass) == [20.0]
    assert timer.preheating is True
    assert timer.active_slot == sixteen
    assert timer.cycle.slot_dt == at(17)
    assert timer.next_transition_dt == at(17)
    # No incomplete learning sample was cut at the intermediate slot.
    assert store.async_get_zone("bedroom").thermal.history == []


def test_skipping_intermediate_slot_does_not_revert_lookahead_preheat(modules):
    set_now(modules, at(13, 30))
    hass, store, timer = build(modules, EVENING)
    timer.active_slot = store.async_get_zone("bedroom").days["mon"][0]
    asyncio.run(timer._async_schedule_next())
    timer._manual_skip = True

    set_now(modules, at(16))
    sixteen = store.async_get_zone("bedroom").days["mon"][1]
    asyncio.run(timer._async_on_transition(sixteen, at(16)))

    assert climate_targets(hass) == [20.0]
    assert timer.preheating is True


def test_temperature_change_rearms_timer_when_none_was_set(modules):
    set_now(modules, at(12, 30))
    hass, store, timer = build(modules, EVENING, room=21.0)
    asyncio.run(timer._async_schedule_next())
    assert timer.plan is None

    hass.states.values["climate.bedroom"].attributes["current_temperature"] = 18.0
    armed = []
    modules["scheduler_engine"].async_track_point_in_time = (
        lambda _hass, _cb, when: armed.append(when) or (lambda: None)
    )
    try:
        timer._on_temp_state_change(None)
    finally:
        modules["scheduler_engine"].async_track_point_in_time = (
            lambda *_a, **_k: (lambda: None)
        )

    # 18 → 20 °C at 1 °C/h × 1.10 safety = 132 min before 17:00.
    assert armed == [at(14, 48)]
    assert timer.plan.start == at(14, 48)
    assert timer.plan.slot.time == "17:00"


def test_small_plan_moves_add_up_and_rearm_the_timer(modules, monkeypatch):
    set_now(modules, at(12, 30))
    hass, _store, timer = build(modules, EVENING, room=18.0)
    armed = []
    monkeypatch.setattr(
        modules["scheduler_engine"], "async_track_point_in_time",
        lambda _hass, _cb, when: armed.append(when) or (lambda: None),
    )
    asyncio.run(timer._async_schedule_next())
    assert at(14, 48) in armed
    armed.clear()

    # Cooling by 0.015 °C moves the start one minute earlier each time.
    for room in (17.985, 17.97, 17.955, 17.94):
        hass.states.values["climate.bedroom"].attributes["current_temperature"] = room
        timer._on_temp_state_change(None)

    # 17.94 → 20 °C needs 136 min, i.e. 14:44.  The timer may lag the estimate
    # by at most the one-minute tolerance.
    assert armed == [at(14, 46), at(14, 44)]
    assert timer.plan.start == armed[-1]


# ---------------------------------------------------------------------------
# Holiday return target
# ---------------------------------------------------------------------------


@dataclass
class Slot:
    time: str
    preset: str | None = None
    temperature: float | None = None
    temperature_high: float | None = None
    preemptable: bool = False


def resolve(presets):
    return lambda slot: (
        slot.temperature if slot.temperature is not None
        else presets.get(slot.preset)
    )


@pytest.mark.parametrize(
    ("scheduled", "expected"),
    [
        (Slot("13:00", preset="eco", preemptable=True), Slot("16:00", preset="home")),
        (Slot("13:00", temperature=18.0), Slot("16:00", preset="home")),
        (Slot("13:00", preset="comfort"), Slot("16:00", preset="comfort")),
        (Slot("13:00", temperature=21.0), Slot("16:00", temperature=21.0)),
    ],
)
def test_holiday_return_slot_is_warmer_of_scheduled_and_home(modules, scheduled, expected):
    choose = modules["holiday"].holiday_return_slot
    presets = {"home": 20.0, "eco": 9.0, "comfort": 22.0}
    assert choose(scheduled, "16:00", resolve(presets)) == expected


def test_holiday_return_slot_falls_back_when_home_temperature_unknown(modules):
    choose = modules["holiday"].holiday_return_slot
    result = choose(Slot("13:00", preset="eco"), "16:00", resolve({"eco": 9.0}))
    assert result == Slot("16:00", preset="eco")


def holiday_zone(modules):
    slots = [
        {"time": "08:00", "preset": "away"},
        {"time": "13:00", "preset": "eco"},
        {"time": "17:00", "preset": "home"},
        {"time": "22:00", "preset": "sleep"},
    ]
    presets = {"home": 20.0, "eco": 9.0, "away": 12.0, "sleep": 18.0}
    hass, store, timer = build(modules, slots, room=12.0, presets=presets)
    store.holiday = modules["store"].HolidayConfig(
        until=at(16), set_at=at(8, day=-3), source="mqtt"
    )
    return hass, store, timer


def test_holiday_return_targets_home_at_return_time(modules):
    set_now(modules, at(6))
    hass, store, timer = holiday_zone(modules)
    zone = store.async_get_zone("bedroom")

    slot, transition, is_return = timer._effective_next(zone, at(6))

    assert (slot.time, slot.preset, transition, is_return) == ("16:00", "home", at(16), True)
    # 12 → 20 °C at 1 °C/h, uncapped, with the shared 10 % safety margin: 528 min.
    plan = timer._plan_preheat(zone, at(6), slot, transition, True)
    assert plan.slot.preset == "home"
    assert plan.slot_dt == at(16)
    assert plan.lead_minutes == 528


def test_return_target_is_held_until_next_slot_across_a_reload(modules):
    set_now(modules, at(16))
    hass, store, timer = holiday_zone(modules)
    zone = store.async_get_zone("bedroom")
    slot, transition, _ = timer._effective_next(zone, at(15, 59))
    store.holiday = None  # engine expiry callback clears it 5 s later

    asyncio.run(timer._async_on_transition(slot, transition, holiday_return=True))
    assert climate_targets(hass)[-1] == "home"

    # A reload (e.g. schedule edit) at 16:30 must not drop to the 13:00 Eco slot.
    set_now(modules, at(16, 30))
    asyncio.run(timer.async_reload())
    assert "eco" not in climate_targets(hass)
    assert timer.active_slot.preset == "home"

    # After 17:00 the normal schedule owns the zone again.
    set_now(modules, at(17, 1))
    assert timer._active_return_hold(at(17, 1)) is None
