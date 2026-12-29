"""Move zones from the single version 1 config entry into one entry per zone.

Version 1 kept every zone in one entry *and* in .storage.  Its entry becomes the
first zone's entry; the others are queued in the store and imported by
async_import_legacy_zones.  A zone stays queued (and persisted) until its own
entry has been set up, so an interrupted migration resumes at the next start.
Schedules, learned data, entity IDs and history are kept.
"""
from __future__ import annotations

import logging

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import ATTR_ZONE_ID, ATTR_ZONE_NAME, CONF_ZONES, DOMAIN
from .store import ScheduleStorage, async_get_registry

_LOGGER = logging.getLogger(__name__)


async def async_migrate_v1_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Turn the version 1 entry into the first zone's entry."""
    store = await async_get_registry(hass)
    for conf in entry.options.get(CONF_ZONES, entry.data.get(CONF_ZONES, [])):
        store.async_add_legacy_zone(conf)

    legacy = store.legacy_zones
    if not legacy:
        _LOGGER.warning("Removing the Hestia Scheduler entry: it contains no zones")
        hass.async_create_task(hass.config_entries.async_remove(entry.entry_id))
        return False

    # Persist the queue before the version 1 entry, its other source, is gone.
    await store.async_save()
    zone_id, conf = next(iter(legacy.items()))
    hass.config_entries.async_update_entry(
        entry,
        title=conf[ATTR_ZONE_NAME],
        unique_id=zone_id,
        data={ATTR_ZONE_ID: zone_id, **_without_name(conf)},
        options={},
        version=2,
    )
    _LOGGER.info(
        "Migrated to one config entry per zone (%s)", ", ".join(legacy)
    )
    return True


@callback
def async_import_legacy_zones(hass: HomeAssistant, store: ScheduleStorage) -> None:
    """Create a config entry for each zone still queued."""
    for zone_id, conf in store.legacy_zones.items():
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_IMPORT},
                data={ATTR_ZONE_ID: zone_id, **conf},
            )
        )


@callback
def async_zone_device(
    hass: HomeAssistant, entry: ConfigEntry, zone_id: str
) -> dr.DeviceEntry | None:
    """Return the zone's device if ``entry`` owns it."""
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if (DOMAIN, zone_id) in device.identifiers:
            return device
    return None


@callback
def async_adopt_registry_entries(
    hass: HomeAssistant, entry: ConfigEntry, zone_id: str
) -> None:
    """Move a zone's device and entities from the version 1 entry to its own."""
    dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
    for old_entry in hass.config_entries.async_entries(DOMAIN):
        if old_entry.entry_id == entry.entry_id:
            continue
        device = async_zone_device(hass, old_entry, zone_id)
        if device is None:
            continue

        single_owner = hasattr(dev_reg, "async_get_device_by_identifier")
        if not single_owner:  # before Home Assistant 2026.10
            dev_reg.async_update_device(device.id, add_config_entry_id=entry.entry_id)
        # Entities first: they are deleted with their entry's claim to the device.
        for entity in er.async_entries_for_device(
            ent_reg, device.id, include_disabled_entities=True
        ):
            if entity.config_entry_id == old_entry.entry_id:
                ent_reg.async_update_entity(
                    entity.entity_id, config_entry_id=entry.entry_id
                )
        if single_owner:
            dev_reg.async_update_device(device.id, new_config_entry_id=entry.entry_id)
        else:
            dev_reg.async_update_device(
                device.id, remove_config_entry_id=old_entry.entry_id
            )


def _without_name(conf: dict) -> dict:
    return {key: value for key, value in conf.items() if key != ATTR_ZONE_NAME}
