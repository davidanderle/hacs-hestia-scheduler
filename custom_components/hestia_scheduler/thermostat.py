"""What a climate entity can do, and how to ask it for a slot's target.

A thermostat takes either one target temperature or a low/high range, and it
heats, cools or does both depending on its HVAC mode.  Everything that depends
on this is decided here, from the entity's current state.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.climate import (
    ATTR_PRESET_MODE,
    SERVICE_SET_PRESET_MODE,
    SERVICE_SET_TEMPERATURE,
    ClimateEntityFeature,
)
from homeassistant.const import ATTR_TEMPERATURE, STATE_UNAVAILABLE, STATE_UNKNOWN

from .const import COOL, HEAT, PRESET_NONE

if TYPE_CHECKING:
    from homeassistant.core import State

    from .store import ScheduleSlot

ATTR_LOW = "target_temp_low"
ATTR_HIGH = "target_temp_high"
# Modes in which the thermostat chooses between heating and cooling itself.
_AUTOMATIC = ("heat_cool", "auto")


def is_available(state: State | None) -> bool:
    return state is not None and state.state != STATE_UNAVAILABLE


def supported_modes(state: State | None) -> tuple[str, ...]:
    """Return whether the thermostat can HEAT, COOL or both (HEAT if unknown)."""
    hvac_modes = (state.attributes.get("hvac_modes") if state else None) or ()
    if "heat_cool" in hvac_modes:
        return HEAT, COOL
    return tuple(mode for mode in (HEAT, COOL) if mode in hvac_modes) or (HEAT,)


def active_modes(state: State | None) -> tuple[str, ...] | None:
    """Return what the thermostat may do now, or None while that is unknown."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    if state.state in (HEAT, COOL):
        return (state.state,)
    return supported_modes(state) if state.state in _AUTOMATIC else ()


def primary_mode(state: State | None) -> str:
    """Return the mode that a single target temperature belongs to."""
    if state is not None and state.state in (HEAT, COOL):
        return state.state
    return supported_modes(state)[0]


def observed_targets(state: State) -> dict[str, float]:
    """Return the temperatures the thermostat is set to, by mode."""
    single = _number(state.attributes.get(ATTR_TEMPERATURE))
    if single is not None:
        return {primary_mode(state): single}
    targets = {
        HEAT: _number(state.attributes.get(ATTR_LOW)),
        COOL: _number(state.attributes.get(ATTR_HIGH)),
    }
    return {mode: value for mode, value in targets.items() if value is not None}


def current_setting(
    state: State | None,
) -> tuple[float | None, float | None, str | None]:
    """Return (temperature, high temperature, preset) for undoing a change."""
    if state is None:
        return None, None, None
    attrs = state.attributes
    preset = attrs.get(ATTR_PRESET_MODE)
    if (temperature := attrs.get(ATTR_TEMPERATURE)) is not None:
        high = None
    else:
        temperature, high = attrs.get(ATTR_LOW), attrs.get(ATTR_HIGH)
    return temperature, high, None if preset == PRESET_NONE else preset


def slot_targets(state: State | None, slot: ScheduleSlot) -> dict[str, float]:
    """Return the room temperature a temperature slot aims for, by mode.

    With a single target in an automatic mode only heating is included: a lower
    target is far more often a setback than a request to cool.
    """
    data = _temperature_data(state, slot)
    if ATTR_TEMPERATURE in data:
        return {primary_mode(state): data[ATTR_TEMPERATURE]}
    targets = {HEAT: data[ATTR_LOW]}
    if slot.temperature_high is not None or state.state == COOL:
        targets[COOL] = data[ATTR_HIGH]
    return targets


def slot_command(state: State | None, slot: ScheduleSlot) -> tuple[str, dict[str, Any]]:
    """Return the climate service and its data that apply a slot."""
    if slot.preset is not None:
        return SERVICE_SET_PRESET_MODE, {ATTR_PRESET_MODE: slot.preset}
    return SERVICE_SET_TEMPERATURE, _temperature_data(state, slot)


def _temperature_data(state: State | None, slot: ScheduleSlot) -> dict[str, float]:
    low, high = slot.temperature, slot.temperature_high
    if not _takes_range(state, slot):
        cooling = primary_mode(state) == COOL
        return {ATTR_TEMPERATURE: high if cooling and high is not None else low}
    if high is None and state.state == COOL:
        high = low
    if high is None:
        # The slot says nothing about cooling: leave that limit where it is.
        high = _number(state.attributes.get(ATTR_HIGH))
        if high is None:
            high = _number(state.attributes.get("max_temp"))
    return {ATTR_LOW: low, ATTR_HIGH: low if high is None else max(low, high)}


def _takes_range(state: State | None, slot: ScheduleSlot) -> bool:
    if state is None:
        return False
    features = state.attributes.get("supported_features") or 0
    if not features & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE:
        return False
    if not features & ClimateEntityFeature.TARGET_TEMPERATURE:
        return True
    # It takes both.  Only an automatic mode uses a range, and some
    # thermostats keep a single target even then.
    return state.state in _AUTOMATIC and (
        slot.temperature_high is not None
        or state.attributes.get(ATTR_TEMPERATURE) is None
    )


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None
