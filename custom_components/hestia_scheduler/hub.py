"""State shared by all zones: storage, thermal model, MQTT and the engine."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import homeassistant.util.dt as dt_util
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.start import async_at_started
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN
from .mqtt_handler import MqttHandler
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
        self.mqtt = MqttHandler(hass, store)
        self.engine = SchedulerEngine(hass, store, self.thermal, self.mqtt)
        self.coordinators: dict[str, HestiaZoneCoordinator] = {}
        self._lock = asyncio.Lock()
        self._unsubs: list = []

    async def async_attach(self, coordinator: HestiaZoneCoordinator) -> None:
        """Add a zone.  The first one brings up MQTT and the engine."""
        async with self._lock:
            first = not self.coordinators
            if first:
                await self.mqtt.async_setup()
            await self.mqtt.async_subscribe_zone(coordinator.zone_id)
            self.coordinators[coordinator.zone_id] = coordinator
            if first:
                self._start()

    async def async_detach(self, zone_id: str) -> None:
        """Remove a zone.  The last one shuts MQTT and the engine down."""
        async with self._lock:
            self.coordinators.pop(zone_id, None)
            await self.engine.async_remove_zone(zone_id)
            self.mqtt.async_unsubscribe_zone(zone_id)
            if not self.coordinators:
                for unsub in self._unsubs:
                    unsub()
                self._unsubs = []
                await self.engine.async_stop()
                self.mqtt.async_unload()
            elif self.engine.started:
                await self.mqtt.async_publish_state()

    def _start(self) -> None:
        # Scheduling (with restart recovery) begins only once HA has started.
        # At boot the PID climate entities may not exist yet, so slot service
        # calls would be dropped and pre-heats planned without a temperature.
        async def _async_start_engine(_hass: HomeAssistant) -> None:
            await self.engine.async_start()
            await self.mqtt.async_publish_state()

        async def _async_store_shutdown_time(_event: Event) -> None:
            await self.store.async_set_shutdown_time(dt_util.utcnow().isoformat())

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
