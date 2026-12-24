"""Hestia Scheduler integration."""
from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, HomeAssistant, SupportsResponse, callback, Event
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
import homeassistant.util.dt as dt_util

from .const import (
    DOMAIN,
    CONF_ZONES,
    ATTR_ZONE_ID,
    ATTR_ZONE_NAME,
    ATTR_CLIMATE_ENTITY,
    ATTR_OUTSIDE_TEMP_ENTITY,
    ATTR_BASE_HEAT_RATE,
    SERVICE_SET_ZONE_SCHEDULE,
    SERVICE_ENABLE_ZONE,
    SERVICE_DISABLE_ZONE,
    SERVICE_SKIP_NEXT_TRANSITION,
    SERVICE_RENAME_ZONE,
    SERVICE_SET_HOLIDAY,
    SERVICE_CLEAR_HOLIDAY,
    SERVICE_SET_ZONE_HOLIDAY_TARGET,
    SERVICE_SET_THERMAL_PARAMETERS,
    SERVICE_RESET_THERMAL_PARAMETERS,
    SERVICE_CLEAR_HEAT_HISTORY,
    SERVICE_SET_PRESET_TEMPERATURE,
    SERVICE_REMOVE_PRESET_TEMPERATURE,
    DEFAULT_HEAT_RATE_UNDERFLOOR,
    DEFAULT_LOSS_FACTOR,
    VALID_PRESETS,
    WEEKDAYS,
    EVENT_ZONE_UPDATED,
)
from .store import async_get_registry
from .coordinator import HestiaSchedulerCoordinator
from .thermal_model import ThermalModel
from .mqtt_handler import MqttHandler
from .scheduler_engine import SchedulerEngine
from .websockets import async_register_websockets

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = ["sensor"]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Hestia Scheduler from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Load storage
    store = await async_get_registry(hass)

    # Ensure zones from config entry are present in storage
    for zone_conf in entry.data.get(CONF_ZONES, []):
        zone_id = zone_conf[ATTR_ZONE_ID]
        if not store.async_get_zone(zone_id):
            _LOGGER.info("Creating zone %s from config entry", zone_id)
            store.async_create_zone({
                ATTR_ZONE_ID: zone_id,
                ATTR_ZONE_NAME: zone_conf[ATTR_ZONE_NAME],
                ATTR_CLIMATE_ENTITY: zone_conf[ATTR_CLIMATE_ENTITY],
                "outside_temp_entity": zone_conf.get(ATTR_OUTSIDE_TEMP_ENTITY),
                "thermal": {
                    "base_heat_rate": zone_conf.get(ATTR_BASE_HEAT_RATE, 0.5),
                    "outside_temp_entity": zone_conf.get(ATTR_OUTSIDE_TEMP_ENTITY),
                },
            })

    # Instantiate subsystems
    coordinator = HestiaSchedulerCoordinator(hass, store)
    thermal = ThermalModel(hass, store)
    mqtt = MqttHandler(hass, store)
    engine = SchedulerEngine(hass, store, thermal, mqtt)

    coordinator.set_engine(engine)
    coordinator.set_mqtt(mqtt)

    hass.data[DOMAIN] = {
        "coordinator": coordinator,
        "store": store,
        "thermal": thermal,
        "mqtt": mqtt,
        "engine": engine,
    }

    # Register options flow
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # Subscribe to MQTT topics
    await mqtt.async_setup()

    # Start scheduler (with restart recovery) only once HA has fully started.
    # At boot the PID climate entities may not exist yet: the slot service
    # call was silently dropped, the preset cache came up empty and the
    # pre-heat lead was computed without a room temperature.
    async def _async_start_engine(_event: Event | None = None) -> None:
        if hass.data.get(DOMAIN, {}).get("engine") is not engine:
            return  # entry was unloaded / reloaded before HA finished starting
        await engine.async_start()
        await mqtt.async_publish_state()
        for zone in store.async_get_all_zones():
            async_dispatcher_send(hass, EVENT_ZONE_UPDATED, zone.zone_id)

    if hass.state == CoreState.running:
        await _async_start_engine()
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _async_start_engine)

    # Register services
    _async_register_services(hass)

    # Register WebSocket API
    await async_register_websockets(hass)

    # Serve the frontend card JS
    await _async_serve_frontend(hass)

    # Forward platform setup (creates sensor entities per zone)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Store shutdown timestamp on HA stop
    async def _handle_stop(_event: Event) -> None:
        await store.async_set_shutdown_time(dt_util.utcnow().isoformat())
        _LOGGER.debug("Hestia Scheduler: shutdown timestamp stored")

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _handle_stop)

    _LOGGER.debug("Hestia Scheduler setup complete")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    data = hass.data.get(DOMAIN, {})
    engine: SchedulerEngine | None = data.get("engine")
    mqtt: MqttHandler | None = data.get("mqtt")

    if engine:
        await engine.async_stop()
    if mqtt:
        await mqtt.async_unload()

    hass.data.pop(DOMAIN, None)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove all stored data."""
    store = await async_get_registry(hass)
    await store.async_delete()


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options flow updates (zone add/remove/edit).

    The OptionsFlow stores its result in entry.options, but async_setup_entry
    reads from entry.data.  Merge options back into data before reloading so
    newly added zones are picked up by the store.

    async_setup_entry only *creates* zones that are missing from the store, so
    removals and outside-sensor edits must be pushed into the store here,
    otherwise a "removed" zone keeps being scheduled and an edited outside
    sensor is silently ignored.
    """
    new_zones = entry.options.get(CONF_ZONES)
    if new_zones is not None:
        old_ids = {z[ATTR_ZONE_ID] for z in entry.data.get(CONF_ZONES, [])}
        await _async_sync_store_with_zones(hass, old_ids, new_zones)
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_ZONES: new_zones}
        )
    await hass.config_entries.async_reload(entry.entry_id)


async def _async_sync_store_with_zones(
    hass: HomeAssistant, old_ids: set[str], new_zones: list[dict]
) -> None:
    """Apply config-entry zone removals / outside-sensor edits to the store."""
    from dataclasses import replace

    store = await async_get_registry(hass)
    new_ids = {z[ATTR_ZONE_ID] for z in new_zones}

    # Only zones that came from the config entry are removed here; zones
    # created through the WebSocket API are never touched.  Timers are torn
    # down by the reload that follows.
    for zone_id in old_ids - new_ids:
        if store.async_delete_zone(zone_id):
            _LOGGER.info("Zone %s removed via options", zone_id)

    for zone_conf in new_zones:
        zone = store.async_get_zone(zone_conf[ATTR_ZONE_ID])
        if zone is None or ATTR_OUTSIDE_TEMP_ENTITY not in zone_conf:
            continue
        outside = zone_conf.get(ATTR_OUTSIDE_TEMP_ENTITY) or None
        if zone.thermal.outside_temp_entity != outside:
            _LOGGER.info(
                "Zone %s: outside temperature sensor %s -> %s",
                zone.zone_id, zone.thermal.outside_temp_entity, outside,
            )
            store.async_update_thermal_params(
                zone.zone_id, replace(zone.thermal, outside_temp_entity=outside)
            )


# ---------------------------------------------------------------------------
# Services
# ---------------------------------------------------------------------------

@callback
def _async_register_services(hass: HomeAssistant) -> None:
    import voluptuous as vol
    from homeassistant.helpers import config_validation as cv

    def _get_coordinator():
        return hass.data[DOMAIN]["coordinator"]

    def _get_zone_or_error(zone_id: str):
        store = hass.data[DOMAIN]["store"]
        zone = store.async_get_zone(zone_id)
        if zone is None:
            raise ServiceValidationError(f"Zone {zone_id!r} not found")
        return store, zone

    def _publish_zone_update(zone_id: str) -> None:
        async_dispatcher_send(hass, EVENT_ZONE_UPDATED, zone_id)

    async def _svc_set_schedule(call) -> None:
        coordinator = _get_coordinator()
        coordinator.async_update_zone_schedule(
            zone_id=call.data["zone_id"],
            day=call.data["day"],
            slots=call.data["slots"],
        )

    async def _svc_enable_zone(call) -> None:
        _get_coordinator().async_update_zone(call.data["zone_id"], {"enabled": True})

    async def _svc_disable_zone(call) -> None:
        _get_coordinator().async_update_zone(call.data["zone_id"], {"enabled": False})

    async def _svc_skip_next(call) -> None:
        engine: SchedulerEngine = hass.data[DOMAIN]["engine"]
        await engine.async_skip_next_transition(call.data["zone_id"])

    async def _svc_rename_zone(call) -> None:
        await _async_rename_zone(hass, call.data["zone_id"], call.data["new_zone_id"])

    async def _svc_set_holiday(call) -> dict:
        engine: SchedulerEngine = hass.data[DOMAIN]["engine"]
        if "until" not in call.data and "until_text" not in call.data:
            raise ServiceValidationError("Provide either until or until_text")
        payload = {
            key: call.data[key]
            for key in ("until", "until_text")
            if key in call.data
        }
        if "until_text" in payload:
            payload["text"] = payload.pop("until_text")
        try:
            until = await engine.async_handle_holiday_request(
                payload, source="service"
            )
        except ValueError as err:
            raise ServiceValidationError(
                f"Invalid Holiday return date/time: {err}"
            ) from err
        return {
            "ok": True,
            "until": until.isoformat() if until else None,
            "error": None,
        }

    async def _svc_clear_holiday(call) -> None:
        engine: SchedulerEngine = hass.data[DOMAIN]["engine"]
        await engine.async_clear_holiday()

    async def _svc_set_zone_holiday_target(call) -> None:
        if "preset" not in call.data and "temperature" not in call.data:
            raise ServiceValidationError("Provide either preset or temperature")
        coordinator = _get_coordinator()
        try:
            coordinator.async_set_zone_holiday_target(
                call.data["zone_id"],
                preset=call.data.get("preset"),
                temperature=call.data.get("temperature"),
            )
        except (KeyError, ValueError) as err:
            raise ServiceValidationError(str(err)) from err

    async def _svc_set_thermal_parameters(call) -> None:
        from dataclasses import replace

        zone_id = call.data["zone_id"]
        store, zone = _get_zone_or_error(zone_id)
        if "base_heat_rate" not in call.data and "loss_factor" not in call.data:
            raise ServiceValidationError(
                "Provide base_heat_rate, loss_factor, or both"
            )
        base_rate = call.data.get("base_heat_rate", zone.thermal.base_heat_rate)
        loss_factor = call.data.get("loss_factor", zone.thermal.loss_factor)
        if not 0.05 <= base_rate <= 5.0:
            raise ServiceValidationError(
                "base_heat_rate must be between 0.05 and 5.0 °C/hr"
            )
        if not 0.005 <= loss_factor <= 0.1:
            raise ServiceValidationError(
                "loss_factor must be between 0.005 and 0.1"
            )
        store.async_update_thermal_params(
            zone_id,
            replace(
                zone.thermal,
                base_heat_rate=float(base_rate),
                loss_factor=float(loss_factor),
            ),
        )
        _publish_zone_update(zone_id)

    async def _svc_reset_thermal_parameters(call) -> None:
        from dataclasses import replace

        zone_id = call.data["zone_id"]
        store, zone = _get_zone_or_error(zone_id)
        store.async_update_thermal_params(
            zone_id,
            replace(
                zone.thermal,
                base_heat_rate=DEFAULT_HEAT_RATE_UNDERFLOOR,
                loss_factor=DEFAULT_LOSS_FACTOR,
            ),
        )
        _publish_zone_update(zone_id)

    async def _svc_clear_heat_history(call) -> None:
        zone_id = call.data["zone_id"]
        store, _zone = _get_zone_or_error(zone_id)
        store.async_clear_heat_history(zone_id)
        _publish_zone_update(zone_id)

    async def _svc_set_preset_temperature(call) -> None:
        zone_id = call.data["zone_id"]
        _store, _zone = _get_zone_or_error(zone_id)
        temperature = call.data["temperature"]
        if not 5.0 <= temperature <= 30.0:
            raise ServiceValidationError(
                "temperature must be between 5 and 30 °C"
            )
        thermal: ThermalModel = hass.data[DOMAIN]["thermal"]
        thermal.set_preset_temperature(
            zone_id, call.data["preset"], float(temperature)
        )
        _publish_zone_update(zone_id)

    async def _svc_remove_preset_temperature(call) -> None:
        zone_id = call.data["zone_id"]
        _store, _zone = _get_zone_or_error(zone_id)
        thermal: ThermalModel = hass.data[DOMAIN]["thermal"]
        preset = call.data["preset"]
        if not thermal.remove_preset_temperature(zone_id, preset):
            raise ServiceValidationError(
                f"Zone {zone_id!r} has no stored temperature for preset {preset!r}"
            )
        _publish_zone_update(zone_id)

    hass.services.async_register(
        DOMAIN, SERVICE_SET_ZONE_SCHEDULE, _svc_set_schedule,
        schema=vol.Schema({
            vol.Required("zone_id"): cv.string,
            vol.Required("day"): vol.In(WEEKDAYS),
            vol.Required("slots"): list,
        }),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_ENABLE_ZONE, _svc_enable_zone,
        schema=vol.Schema({vol.Required("zone_id"): cv.string}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_DISABLE_ZONE, _svc_disable_zone,
        schema=vol.Schema({vol.Required("zone_id"): cv.string}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SKIP_NEXT_TRANSITION, _svc_skip_next,
        schema=vol.Schema({vol.Required("zone_id"): cv.string}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_RENAME_ZONE, _svc_rename_zone,
        schema=vol.Schema({
            vol.Required("zone_id"): cv.string,
            vol.Required("new_zone_id"): cv.string,
        }),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_HOLIDAY, _svc_set_holiday,
        schema=vol.Schema({
            vol.Exclusive("until", "holiday_until"): cv.string,
            vol.Exclusive("until_text", "holiday_until"): cv.string,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CLEAR_HOLIDAY, _svc_clear_holiday,
        schema=vol.Schema({}),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_ZONE_HOLIDAY_TARGET, _svc_set_zone_holiday_target,
        schema=vol.Schema({
            vol.Required("zone_id"): cv.string,
            vol.Exclusive("preset", "holiday_target"): vol.In(VALID_PRESETS),
            vol.Exclusive("temperature", "holiday_target"): vol.Coerce(float),
        }),
    )
    zone_schema = {vol.Required("zone_id"): cv.string}
    hass.services.async_register(
        DOMAIN, SERVICE_SET_THERMAL_PARAMETERS, _svc_set_thermal_parameters,
        schema=vol.Schema({
            vol.Required("zone_id"): cv.string,
            vol.Optional("base_heat_rate"): vol.Coerce(float),
            vol.Optional("loss_factor"): vol.Coerce(float),
        }),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_RESET_THERMAL_PARAMETERS, _svc_reset_thermal_parameters,
        schema=vol.Schema(zone_schema),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CLEAR_HEAT_HISTORY, _svc_clear_heat_history,
        schema=vol.Schema(zone_schema),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_PRESET_TEMPERATURE, _svc_set_preset_temperature,
        schema=vol.Schema({
            vol.Required("zone_id"): cv.string,
            vol.Required("preset"): vol.In(VALID_PRESETS),
            vol.Required("temperature"): vol.Coerce(float),
        }),
    )
    hass.services.async_register(
        DOMAIN, SERVICE_REMOVE_PRESET_TEMPERATURE, _svc_remove_preset_temperature,
        schema=vol.Schema({
            vol.Required("zone_id"): cv.string,
            vol.Required("preset"): vol.In(VALID_PRESETS),
        }),
    )
    _LOGGER.debug("Hestia Scheduler services registered")


async def _async_rename_zone(hass: HomeAssistant, old_id: str, new_id: str) -> None:
    """Change a zone's ID everywhere it is persisted.

    The ID is the key of the zone in the schedule store, in the config entry
    (data and options), and in the unique IDs of the zone's sensors and the
    identifiers of its device.  Renaming through the options flow would be
    seen as "remove zone + add zone" and lose the schedule and learned
    thermal data, so all of them are moved together here.
    """
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import device_registry as dr, entity_registry as er

    # Same normalisation as the config flow.
    new_id = new_id.strip().lower().replace(" ", "_")
    store = hass.data[DOMAIN]["store"]

    if store.async_get_zone(old_id) is None:
        raise ServiceValidationError(f"Zone {old_id!r} not found")
    if not new_id or any(c in new_id for c in "/+#"):
        # The ID is a level in the MQTT topics (hestia/scheduler/<id>/...).
        raise ServiceValidationError(
            f"Invalid zone ID {new_id!r}: must not be empty or contain '/', '+' or '#'"
        )
    if new_id == old_id:
        return
    if store.async_get_zone(new_id) is not None:
        raise ServiceValidationError(f"Zone {new_id!r} already exists")

    # 1. Schedule store (persisted immediately, before anything can reload).
    store.async_rename_zone(old_id, new_id)
    await store.async_save()

    # 2. Entity / device registries, so the sensors keep their entity_ids,
    #    history and customisations instead of being recreated.
    ent_reg = er.async_get(hass)
    for suffix in (
        "schedule", "preheat", "next_preheat", "base_heat_rate", "loss_factor",
    ):
        entity_id = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{old_id}_{suffix}"
        )
        if entity_id:
            ent_reg.async_update_entity(
                entity_id, new_unique_id=f"{DOMAIN}_{new_id}_{suffix}"
            )
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_device(identifiers={(DOMAIN, old_id)})
    if device:
        dev_reg.async_update_device(device.id, new_identifiers={(DOMAIN, new_id)})

    # 3. Config entry.  Zones created in the options flow / config flow are
    #    listed in entry.data and/or entry.options and would otherwise be
    #    re-created under the old ID on the next start.
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        return
    entry = entries[0]
    data, options = dict(entry.data), dict(entry.options)
    changed = False
    for conf in (data, options):
        zones = conf.get(CONF_ZONES)
        if not zones:
            continue
        renamed = [
            {**z, ATTR_ZONE_ID: new_id} if z.get(ATTR_ZONE_ID) == old_id else z
            for z in zones
        ]
        if renamed != zones:
            conf[CONF_ZONES] = renamed
            changed = True

    _LOGGER.info("Zone %s renamed to %s", old_id, new_id)

    # Updating the entry makes the update listener reload it; otherwise
    # reload explicitly so timers, MQTT subscriptions and sensors pick up
    # the new ID.
    if not (changed and hass.config_entries.async_update_entry(
        entry, data=data, options=options
    )):
        await hass.config_entries.async_reload(entry.entry_id)


# ---------------------------------------------------------------------------
# Frontend (serve built JS card)
# ---------------------------------------------------------------------------

async def _async_serve_frontend(hass: HomeAssistant) -> None:
    """Serve the Lovelace card JS from the www/ subdirectory."""
    from homeassistant.components.http import StaticPathConfig

    www_path = Path(__file__).parent / "www"
    if not www_path.exists():
        _LOGGER.warning(
            "Frontend www/ directory not found at %s. Build the card first.", www_path
        )
        return

    await hass.http.async_register_static_paths(
        [StaticPathConfig(f"/{DOMAIN}", str(www_path), False)]
    )

    _async_ensure_lovelace_resource(hass)


@callback
def _async_ensure_lovelace_resource(hass: HomeAssistant) -> None:
    """Add the card JS to Lovelace resources if not already present."""
    url = f"/{DOMAIN}/hestia-schedule-card.js"
    try:
        lovelace = hass.data.get("lovelace")
        if lovelace is None:
            return
        resources = hass.data.get("lovelace_resources")
        if resources is None:
            return
        existing = [r.get("url") for r in resources.async_items()]
        if url not in existing:
            hass.async_create_task(
                resources.async_create_item({"res_type": "module", "url": url})
            )
            _LOGGER.info("Added Hestia Scheduler card as Lovelace resource: %s", url)
    except Exception as err:
        _LOGGER.debug("Could not auto-register Lovelace resource: %s", err)
