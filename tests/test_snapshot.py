"""What the sensors are given (ZoneTimer.snapshot) and the startup re-plan.

Reuses the narrow Home Assistant stubs from test_preheat_learning.
"""

from __future__ import annotations

import asyncio

import pytest

from test_preheat_learning import FakeState, modules, set_now  # noqa: F401
from test_preheat_lookahead import EVENING, at, build


@pytest.fixture
def armed(modules, monkeypatch):
    times = []
    monkeypatch.setattr(
        modules["scheduler_engine"],
        "async_track_point_in_time",
        lambda _hass, _cb, when: times.append(when) or (lambda: None),
    )
    return times


def test_startup_without_room_temp_plans_after_first_report(modules, armed):
    slots = [
        {"time": "12:00", "preset": "eco"},
        {"time": "17:00", "preset": "home"},
    ]
    set_now(modules, at(12, 30))
    hass, _store, timer = build(modules, slots)
    # Boot: thermostat exists but reports neither room nor preset temps.
    hass.states.values["climate.bedroom"] = FakeState()
    timer.thermal._preset_temp_cache.clear()
    asyncio.run(timer._async_schedule_next())

    snapshot = timer.snapshot()
    assert timer.plan is None
    assert snapshot.lead_minutes is None
    assert snapshot.next_preheat is None

    # First real report: 18 °C room, Home = 20 °C → 120 min at 1 °C/h × 1.10.
    hass.states.values["climate.bedroom"] = FakeState(
        current_temperature=18.0, home_temp=20.0, eco_temp=16.0,
        preset_modes=["none", "home", "eco"],
    )
    armed.clear()
    published = []
    timer._on_update = published.append
    timer._on_temp_state_change(None)

    assert armed == [at(14, 48)]
    assert published == [True]
    snapshot = timer.snapshot()
    assert snapshot.lead_minutes == 132
    assert snapshot.next_preheat.start == at(14, 48)

    # A repeated identical report does not re-arm, and only refreshes the
    # sensors, not the card.
    armed.clear()
    published.clear()
    timer._on_temp_state_change(None)
    assert armed == []
    assert published == [False]


def test_lead_is_zero_only_once_inputs_are_known(modules):
    set_now(modules, at(12, 30))
    _hass, _store, timer = build(modules, EVENING, room=21.0)
    asyncio.run(timer._async_schedule_next())

    snapshot = timer.snapshot()
    assert snapshot.lead_minutes == 0
    assert snapshot.next_preheat is None


def test_next_preheat_planned_running_and_following(modules):
    set_now(modules, at(12, 30))
    _hass, store, timer = build(modules, EVENING)  # room 15 °C, 1 °C/h
    timer.active_slot = store.async_get_zone("bedroom").days["mon"][0]
    asyncio.run(timer._async_schedule_next())

    # Planned: 17:00 Home (20 °C) is capped to a 240 min lead → 13:00.
    preheat = timer.snapshot().next_preheat
    assert preheat.active is False
    assert (preheat.start, preheat.slot.time, preheat.target_dt, preheat.lead_minutes) == (
        at(13), "17:00", at(17), 240,
    )
    assert timer.snapshot().target_temp == 20.0

    # Running: starts late at 13:30 and keeps that start through the
    # intermediate 16:00 slot, which re-plans the timer.
    set_now(modules, at(13, 30))
    asyncio.run(timer._async_schedule_next())
    set_now(modules, at(16))
    sixteen = store.async_get_zone("bedroom").days["mon"][1]
    asyncio.run(timer._async_on_transition(sixteen, at(16)))
    preheat = timer.snapshot().next_preheat
    assert (preheat.start, preheat.active, preheat.lead_minutes) == (at(13, 30), True, 210)

    # Target slot reached (short of target, learning continues): the sensor
    # moves on to the 22:00 slot's planned start.
    set_now(modules, at(17))
    seventeen = store.async_get_zone("bedroom").days["mon"][2]
    asyncio.run(timer._async_on_transition(seventeen, at(17)))
    snapshot = timer.snapshot()
    assert snapshot.preheating is True
    assert (snapshot.next_preheat.active, snapshot.next_preheat.slot.time) == (False, "22:00")
    assert snapshot.next_preheat.start == timer.plan.start


def test_skipping_the_next_transition_withdraws_its_planned_preheat(modules):
    set_now(modules, at(12, 30))
    _hass, _store, timer = build(modules, EVENING)
    asyncio.run(timer._async_schedule_next())
    assert timer.snapshot().next_preheat is not None

    asyncio.run(timer.async_request_skip_next())

    assert timer.snapshot().next_preheat is None


def test_preset_attributes_win_over_a_hand_adjusted_target(modules):
    set_now(modules, at(12, 30))
    hass, _store, timer = build(modules, EVENING, presets={"home": 19.0})
    # Home is configured as 20 °C, but someone turned the wall thermostat up.
    hass.states.values["climate.bedroom"] = FakeState(
        current_temperature=18.0, preset_modes=["none", "home", "reading"],
        preset_mode="home", temperature=23.0, home_temp=20.0, reading_temp=21.5,
    )
    timer._on_temp_state_change(None)

    assert timer.thermal.resolve_preset_temp("bedroom", "home") == 20.0
    # Presets are whatever the thermostat offers, not a fixed list.
    assert timer.thermal.resolve_preset_temp("bedroom", "reading") == 21.5
    assert timer.thermal.preset_modes("bedroom") == ["home", "reading"]
    with pytest.raises(ValueError, match="'boost' is not supported"):
        timer.thermal.validate_preset("bedroom", "boost")
