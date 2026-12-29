"""Planning and learning when the thermostat cools, or does both.

Reuses the narrow Home Assistant stubs from test_preheat_learning.
"""

from __future__ import annotations

import asyncio

import pytest

from test_preheat_learning import FakeHass, FakeState, make_store, modules, set_now  # noqa: F401
from test_preheat_lookahead import Slot, at, build, climate_targets, resolve

BOTH = {"hvac_modes": ["off", "heat", "cool", "heat_cool"], "supported_features": 2}


def cooling_zone(modules, slots, *, room, mode="cool", **attributes):
    hass, store, timer = build(modules, slots)
    hass.states.values["climate.bedroom"] = FakeState(
        mode, current_temperature=room, **attributes
    )
    return hass, store, timer


def test_lookahead_precools_through_a_warmer_slot(modules):
    set_now(modules, at(12, 30))
    hass, store, timer = cooling_zone(modules, [
        {"time": "12:00", "temperature": 28.0},
        {"time": "16:00", "temperature": 26.0},
        {"time": "17:00", "temperature": 22.0},
    ], room=25.0)
    asyncio.run(timer._async_schedule_next())

    # 25 → 22 °C at the initial 1 °C/h takes 198 min: starts before 16:00.
    assert (timer.plan.mode, timer.plan.start) == ("cool", at(13, 42))

    set_now(modules, at(13, 42))
    asyncio.run(timer._async_start_preheat(timer.plan))
    set_now(modules, at(16))
    asyncio.run(timer._async_on_transition(store.zones["bedroom"].days["mon"][1], at(16)))
    assert climate_targets(hass) == [22.0]
    assert timer.active_slot.time == "16:00"


def test_lookahead_does_not_mix_heating_and_cooling(modules):
    """Cooling for 17:00 takes longest, but the 16:00 slot asks for heat first."""
    set_now(modules, at(12))
    _hass, _store, timer = cooling_zone(modules, [
        {"time": "10:00", "temperature": 16.0, "temperature_high": 28.0},
        {"time": "16:00", "temperature": 19.0, "temperature_high": 28.0},
        {"time": "17:00", "temperature": 10.0, "temperature_high": 14.0},
    ], room=18.0, mode="heat_cool", **BOTH)
    asyncio.run(timer._async_schedule_next())
    assert (timer.plan.mode, timer.plan.slot.time) == ("heat", "16:00")


@pytest.mark.parametrize(("scheduled", "expected"), [
    (Slot("16:00", temperature=28.0), "home"),   # a setback: come home to Home
    (Slot("16:00", temperature=22.0), None),     # cooler than Home already
])
def test_holiday_return_is_the_cooler_target_while_cooling(modules, scheduled, expected):
    result = modules["holiday"].holiday_return_slot(
        scheduled, "15:30", resolve({"home": 25.0}), cooling=True
    )
    assert (result.preset, result.time) == (expected, "15:30")


def test_cooling_rate_falls_when_it_is_hotter_outside(modules):
    store = make_store(modules["store"])
    thermal = modules["thermal_model"].ThermalModel(FakeHass(), store)

    def lead(outside):
        return thermal.estimate_lead_minutes("bedroom", 26.0, 24.0, outside, mode="cool")

    assert lead(None) == lead(25.0) == 132
    assert lead(35.0) > lead(25.0) > lead(20.0)
    assert thermal.estimate_lead_minutes("bedroom", 23.0, 24.0, 25.0, mode="cool") == 0

    # True behaviour: 1.5 °C/h at 25 °C outside, 4 % less per extra degree.
    for i in range(14):
        outside = (22.0, 34.0, 26.0, 30.0, 38.0)[i % 5]
        rate = 1.5 * (1 - 0.04 * (outside - 25.0))
        assert thermal.record_heat_event(
            "bedroom", 26.0, 24.0, outside, 2 / rate * 60, mode="cool"
        ).accepted
    zone = store.async_get_zone("bedroom")
    assert zone.cooling.loss_factor == pytest.approx(0.04, abs=0.005)
    assert zone.cooling.base_heat_rate == pytest.approx(1.5, rel=0.05)
    assert (zone.thermal.base_heat_rate, zone.thermal.history) == (1.0, [])
    # A room that warms up is no cooling sample.
    assert not thermal.record_heat_event(
        "bedroom", 24.0, 26.0, 30.0, 60, mode="cool"
    ).accepted
