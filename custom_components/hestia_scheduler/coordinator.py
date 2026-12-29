"""Push coordinator: one per zone, and so one per config entry."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    ATTR_CLIMATE_ENTITY,
    ATTR_DAYS,
    ATTR_ENABLED,
    ATTR_HOLIDAY_TARGET,
    ATTR_PREHEAT_MARKERS,
    ATTR_PRESET_TEMPERATURES,
    ATTR_SLOT_OVERRIDES,
    ATTR_ZONE_ID,
    ATTR_ZONE_NAME,
    COOL,
    DOMAIN,
    HEAT,
    SIGNAL_ZONES_UPDATED,
    WEEKDAYS,
)
from .scheduler_engine import ZoneSnapshot
from .thermostat import supported_modes

if TYPE_CHECKING:
    from .hub import HestiaHub

_LOGGER = logging.getLogger(__name__)

type HestiaConfigEntry = ConfigEntry[HestiaZoneCoordinator]


class HestiaZoneCoordinator(DataUpdateCoordinator[ZoneSnapshot]):
    """Publishes a zone's state to its sensors and the card, and edits the zone.

    Nothing is polled: the zone's timer calls async_publish on every change.
    """

    config_entry: HestiaConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: HestiaConfigEntry, hub: HestiaHub
    ) -> None:
        self.zone_id: str = entry.data[ATTR_ZONE_ID]
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {self.zone_id}"
        )
        self.hub = hub
        self.timer = hub.engine.async_add_zone(self.zone_id, self.async_publish)
        self.data = self.timer.snapshot()

    async def _async_update_data(self) -> ZoneSnapshot:
        """Serve homeassistant.update_entity; normal updates are pushed."""
        return self.timer.snapshot()

    @callback
    def async_publish(self, card: bool = True) -> None:
        """Update the sensors and, if ``card``, make open cards reload."""
        snapshot = self.timer.snapshot()
        if snapshot is None:  # the zone was just deleted
            return
        self.async_set_updated_data(snapshot)
        if card:
            async_dispatcher_send(self.hass, SIGNAL_ZONES_UPDATED, self.zone_id)

    # ------------------------------------------------------------------
    # Card API
    # ------------------------------------------------------------------

    def to_api(self) -> dict[str, Any]:
        """Return the zone as the card sees it."""
        zone = self.hub.store.zones[self.zone_id]
        thermal = self.hub.thermal
        modes = supported_modes(thermal.climate_state(zone.zone_id))
        return {
            ATTR_ZONE_ID: zone.zone_id,
            ATTR_ZONE_NAME: zone.name,
            ATTR_CLIMATE_ENTITY: zone.climate_entity,
            ATTR_ENABLED: zone.enabled,
            ATTR_DAYS: {
                day: [slot.to_dict() for slot in zone.days.get(day, [])]
                for day in WEEKDAYS
            },
            "current_temperature": thermal.get_current_temp(zone.zone_id),
            ATTR_SLOT_OVERRIDES: zone.slot_overrides,
            ATTR_PREHEAT_MARKERS: {
                day: {time: marker.to_dict() for time, marker in markers.items()}
                for day, markers in zone.preheat_markers.items()
            },
            ATTR_HOLIDAY_TARGET: thermal.holiday_target(zone).to_dict(),
            ATTR_PRESET_TEMPERATURES: thermal.get_preset_cache(zone.zone_id),
            "preset_modes": thermal.preset_modes(zone.zone_id),
            "can_heat": HEAT in modes,
            "can_cool": COOL in modes,
            # Which of a slot's two temperatures counts now.
            "cooling": thermal.primary_mode(zone.zone_id) == COOL,
            "holiday": self.timer.holiday_state(),
        }

    # ------------------------------------------------------------------
    # Edits (WebSocket API and services)
    # ------------------------------------------------------------------

    async def async_set_schedule(self, day: str, slots: list[dict]) -> None:
        """Replace one day's slots.  Raises ValueError on invalid slots."""
        for slot in slots:
            if isinstance(slot, dict):
                self.hub.thermal.validate_preset(self.zone_id, slot.get("preset"))
        self.hub.store.async_update_zone_schedule(self.zone_id, day, slots)
        await self._async_apply()

    async def async_set_enabled(self, enabled: bool) -> None:
        self.hub.store.async_set_zone_enabled(self.zone_id, enabled)
        await self._async_apply()

    async def async_set_holiday_target(
        self,
        *,
        preset: str | None = None,
        temperature: float | None = None,
        temperature_high: float | None = None,
    ) -> None:
        """Set the zone's Holiday mode target.  Raises ValueError if invalid."""
        self.hub.thermal.validate_preset(self.zone_id, preset)
        self.hub.store.async_set_zone_holiday_target(
            self.zone_id,
            preset=preset,
            temperature=temperature,
            temperature_high=temperature_high,
        )
        await self._async_apply(force_apply=True)

    async def _async_apply(self, *, force_apply: bool = False) -> None:
        """Let the engine act on an edit, then tell everyone about it."""
        await self.hub.engine.async_reload_zone(self.zone_id, force_apply=force_apply)
        self.async_publish()
        self.hub.async_check_mqtt()
        await self.hub.mqtt.async_publish_state()
