"""State shared by all zones: storage, thermal model, MQTT and the engine."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import homeassistant.util.dt as dt_util
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.start import async_at_started
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, ISSUE_MQTT_REQUIRED, MQTT_HELP_URL
from .mqtt_handler import MqttHandler, mqtt_entries
from .scheduler_engine import SchedulerEngine
from .store import ScheduleStorage
from .thermal_model import ThermalModel

if TYPE_CHECKING:
    from .coordinator import HestiaZoneCoordinator

_LOGGER = logging.getLogger(__name__)


class HestiaHub:
    """Created once per Home Assistant run; active while any zone is loaded."""

    def __init__(self, hass: HomeAssistant, store: ScheduleStorage) -> None:
        self.hass = hass
        self.store = store
        self.thermal = ThermalModel(hass, store)
        self.mqtt = MqttHandler(hass, store, self.thermal)
        self.engine = SchedulerEngine(hass, store, self.thermal, self.mqtt)
        self.coordinators: dict[str, HestiaZoneCoordinator] = {}
        self._lock = asyncio.Lock()
        self._unsubs: list = []

    async def async_attach(self, coordinator: HestiaZoneCoordinator) -> None:
        """Add a zone.  The first one brings up MQTT and the engine."""
        async with self._lock:
            first = not self.coordinators
            if first:
                self.mqtt.async_setup(
                    on_connected=self._async_on_mqtt_connected,
                    on_configured=self.async_check_mqtt,
                )
            self.mqtt.async_add_zone(coordinator.zone_id)
            self.coordinators[coordinator.zone_id] = coordinator
            self.async_check_mqtt()
            if first:
                self._start()

    async def async_detach(self, zone_id: str) -> None:
        """Remove a zone.  The last one shuts MQTT and the engine down."""
        async with self._lock:
            self.coordinators.pop(zone_id, None)
            await self.engine.async_remove_zone(zone_id)
            self.mqtt.async_remove_zone(zone_id)
            self.async_check_mqtt()
            if not self.coordinators:
                for unsub in self._unsubs:
                    unsub()
                self._unsubs = []
                await self.engine.async_stop()
                self.mqtt.async_unload()
            elif self.engine.started:
                await self.mqtt.async_publish_state()

    @callback
    def _async_on_mqtt_connected(self) -> None:
        """Send the retained state again: the broker may have lost it."""
        if self.engine.started:
            self.hass.async_create_task(self.mqtt.async_publish_state())

    @callback
    def async_check_mqtt(self) -> None:
        """Raise a repair issue while a zone has notifications but no MQTT."""
        zones = [
            zone.name for coordinator in self.ordered_coordinators()
            if (zone := self.store.zones[coordinator.zone_id]).enabled
            and any(slot.preemptable for slots in zone.days.values() for slot in slots)
        ]
        if not zones or mqtt_entries(self.hass):
            ir.async_delete_issue(self.hass, DOMAIN, ISSUE_MQTT_REQUIRED)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_MQTT_REQUIRED,
            is_fixable=False,
            learn_more_url=MQTT_HELP_URL,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_MQTT_REQUIRED,
            translation_placeholders={"zones": ", ".join(zones)},
        )

    def _start(self) -> None:
        # Scheduling (with restart recovery) begins only once HA has started.
        # At boot the climate entities may not exist yet, so pre-heats would be
        # planned without a temperature.
        async def _async_start_engine(_hass: HomeAssistant) -> None:
            await self.engine.async_start()
            await self.mqtt.async_publish_state()

        async def _async_store_shutdown_time(_event: Event) -> None:
            await self.store.async_set_shutdown_time(
                dt_util.utcnow().isoformat(), self.engine.unapplied_zones()
            )

        self._unsubs = [
            async_at_started(self.hass, _async_start_engine),
            self.hass.bus.async_listen(
                EVENT_HOMEASSISTANT_STOP, _async_store_shutdown_time
            ),
        ]

    def ordered_coordinators(self) -> list[HestiaZoneCoordinator]:
        """Return the loaded zones in stored order (the card's tab order)."""
        return [
            self.coordinators[zone_id]
            for zone_id in self.store.zones
            if zone_id in self.coordinators
        ]


DATA_HUB: HassKey[HestiaHub] = HassKey(DOMAIN)
