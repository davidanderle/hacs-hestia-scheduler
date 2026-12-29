"""Hestia Scheduler integration: one config entry per heating zone."""
from __future__ import annotations

from pathlib import Path

from homeassistant.components.http import StaticPathConfig
from homeassistant.components.mqtt import async_wait_for_mqtt_client
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_BASE_HEAT_RATE,
    ATTR_CLIMATE_ENTITY,
    ATTR_OUTSIDE_TEMP_ENTITY,
    ATTR_ZONE_ID,
    DEFAULT_HEAT_RATE_UNDERFLOOR,
    DOMAIN,
    SIGNAL_ZONES_UPDATED,
)
from .coordinator import HestiaConfigEntry, HestiaZoneCoordinator
from .hub import DATA_HUB, HestiaHub
from .migration import (
    async_adopt_registry_entries,
    async_import_legacy_zones,
    async_migrate_v1_entry,
)
from .services import async_register_services
from .store import async_get_registry
from .websockets import async_register_websockets

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.SENSOR]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up what all zones share."""
    hass.data[DATA_HUB] = HestiaHub(hass, await async_get_registry(hass))
    async_register_services(hass)
    async_register_websockets(hass)
    await hass.http.async_register_static_paths(
        [StaticPathConfig(f"/{DOMAIN}", str(Path(__file__).parent / "www"), False)]
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HestiaConfigEntry) -> bool:
    """Set up one heating zone."""
    if not await async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady("The MQTT integration is not available")

    hub = hass.data[DATA_HUB]
    zone_id = entry.data[ATTR_ZONE_ID]
    settings = {**entry.data, **entry.options}
    hub.store.async_claim_zone(
        zone_id,
        name=entry.title,
        climate_entity=settings[ATTR_CLIMATE_ENTITY],
        outside_temp_entity=settings.get(ATTR_OUTSIDE_TEMP_ENTITY),
        base_heat_rate=settings.get(ATTR_BASE_HEAT_RATE, DEFAULT_HEAT_RATE_UNDERFLOOR),
    )
    async_adopt_registry_entries(hass, entry, zone_id)

    coordinator = entry.runtime_data = HestiaZoneCoordinator(hass, entry, hub)
    await hub.async_attach(coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    # Before Home Assistant has started this is a no-op; the engine then starts
    # all zones together, with restart recovery.
    await hub.engine.async_start_zone(zone_id)
    coordinator.async_publish()
    if hub.engine.started:
        await hub.mqtt.async_publish_state()

    async_import_legacy_zones(hass, hub.store)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HestiaConfigEntry) -> bool:
    """Unload one heating zone."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    zone_id = entry.runtime_data.zone_id
    await hass.data[DATA_HUB].async_detach(zone_id)
    async_dispatcher_send(hass, SIGNAL_ZONES_UPDATED, zone_id)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete a removed zone's schedule and learned data."""
    store = await async_get_registry(hass)
    if zone_id := entry.data.get(ATTR_ZONE_ID):
        store.async_delete_zone(zone_id)
    if not store.zones:
        await store.async_delete()


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entries."""
    if entry.version == 1:
        return await async_migrate_v1_entry(hass, entry)
    return entry.version == 2


async def _async_reload_entry(hass: HomeAssistant, entry: HestiaConfigEntry) -> None:
    """Apply a changed name or changed options."""
    await hass.config_entries.async_reload(entry.entry_id)
