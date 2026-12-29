"""Sensors of a heating zone, all fed by the zone's coordinator."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.dt as dt_util

from .const import DOMAIN
from .coordinator import HestiaConfigEntry, HestiaZoneCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HestiaConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the zone's sensors."""
    async_add_entities(
        sensor(entry.runtime_data)
        for sensor in (
            HestiaScheduleSensor,
            HestiaPreHeatSensor,
            HestiaNextPreHeatSensor,
            HestiaBaseHeatRateSensor,
            HestiaLossFactorSensor,
        )
    )


def _local_iso(value: datetime | None) -> str | None:
    return dt_util.as_local(value).isoformat() if value is not None else None


def _rounded(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None


class _HestiaSensor(CoordinatorEntity[HestiaZoneCoordinator], SensorEntity):
    """Base class; ``_key`` is the unique ID suffix."""

    _attr_has_entity_name = True
    _key: str

    def __init__(self, coordinator: HestiaZoneCoordinator) -> None:
        super().__init__(coordinator)
        zone_id = coordinator.zone_id
        self._attr_translation_key = self._key
        self._attr_unique_id = f"{DOMAIN}_{zone_id}_{self._key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, zone_id)},
            name=f"Hestia {coordinator.data.zone.name}",
            manufacturer="Hestia Scheduler",
            model="Heating Zone",
        )


class HestiaScheduleSensor(_HestiaSensor):
    """The active preset or temperature."""

    _key = "schedule"
    _attr_icon = "mdi:calendar-clock"

    @property
    def native_value(self) -> str:
        data = self.coordinator.data
        if not data.zone.enabled:
            return "disabled"
        if data.active_slot is None:
            return "idle"
        return data.active_slot.preset or f"{data.active_slot.temperature}°C"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        attrs = {
            "zone_id": data.zone.zone_id,
            "enabled": data.zone.enabled,
            "holiday_active": data.holiday["active"],
            "holiday_until": data.holiday.get("until"),
            "holiday_target": data.holiday.get("target"),
        }
        if not data.zone.enabled:
            return attrs
        attrs["preheating"] = data.preheating
        if data.next_slot is not None:
            attrs["next_preset"] = data.next_slot.preset
            attrs["next_temperature"] = data.next_slot.temperature
            attrs["next_time"] = data.next_slot.time
            attrs["next_transition"] = _local_iso(data.next_transition_dt)
        return attrs


class HestiaPreHeatSensor(_HestiaSensor):
    """What the pre-heat is doing, and the inputs of the current estimate."""

    _key = "preheat"
    # These follow the room and outside temperature, so recording them would
    # add an attribute row to the database for almost every reading.
    _unrecorded_attributes = frozenset({
        "current_room_temp",
        "outside_temp",
        "adjusted_heat_rate_c_hr",
        "temp_delta",
        "lead_minutes",
    })

    @property
    def native_value(self) -> str:
        data = self.coordinator.data
        if not data.zone.enabled:
            return "disabled"
        if data.preheating:
            return "preheating"
        return "scheduled" if data.lead_minutes else "idle"

    @property
    def icon(self) -> str:
        return {
            "preheating": "mdi:radiator",
            "scheduled": "mdi:radiator-off",
        }.get(self.native_value, "mdi:radiator-disabled")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        if not data.zone.enabled:
            return {"zone_id": data.zone.zone_id}
        delta = None
        if data.target_temp is not None and data.current_temp is not None:
            delta = data.target_temp - data.current_temp
        return {
            "zone_id": data.zone.zone_id,
            "target_slot_time": data.target_slot.time if data.target_slot else None,
            "resolved_target_temp": data.target_temp,
            "current_room_temp": _rounded(data.current_temp),
            "temp_delta": _rounded(delta),
            "outside_temp": _rounded(data.outside_temp),
            "adjusted_heat_rate_c_hr": round(data.adjusted_heat_rate, 4),
            "lead_minutes": data.lead_minutes,
            "preheat_started_at": _local_iso(data.preheat_started_at),
            "preheat_start_room_temp": data.preheat_start_temp,
        }


class HestiaNextPreHeatSensor(_HestiaSensor):
    """Start of the running or next planned pre-heat.

    Unknown when no pre-heat is planned, the zone is disabled, or the room
    temperature needed to plan one is not available yet.
    """

    _key = "next_preheat"
    _attr_icon = "mdi:radiator"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> datetime | None:
        preheat = self.coordinator.data.next_preheat
        return preheat.start if preheat else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        preheat = self.coordinator.data.next_preheat
        if preheat is None:
            return {"active": False}
        return {
            "active": preheat.active,
            "target_slot_time": preheat.slot.time,
            "target_preset": preheat.slot.preset,
            "target_temperature": preheat.slot.temperature,
            "target_transition": _local_iso(preheat.target_dt),
            "lead_minutes": preheat.lead_minutes,
            "holiday_return": preheat.holiday_return,
        }


class HestiaBaseHeatRateSensor(_HestiaSensor):
    """Learned heat-up rate at the reference outside temperature."""

    _key = "base_heat_rate"
    _attr_icon = "mdi:thermometer-chevron-up"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "°C/h"

    @property
    def native_value(self) -> float:
        return round(self.coordinator.data.zone.thermal.base_heat_rate, 4)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        history = self.coordinator.data.zone.thermal.history
        last = history[-1] if history else None
        return {
            "history_count": len(history),
            "last_event_at": last.timestamp if last else None,
            "last_event_completed": last.completed if last else None,
        }


class HestiaLossFactorSensor(_HestiaSensor):
    """Learned fractional heat-rate loss per °C below the reference."""

    _key = "loss_factor"
    _attr_icon = "mdi:snowflake-thermometer"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float:
        return round(self.coordinator.data.zone.thermal.loss_factor, 5)
