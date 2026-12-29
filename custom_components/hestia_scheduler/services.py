"""Services of the Hestia Scheduler integration."""
from __future__ import annotations

from dataclasses import replace
import logging

import voluptuous as vol

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)

from .const import (
    ATTR_ZONE_ID,
    COOL,
    DEFAULT_COOL_RATE,
    DEFAULT_HEAT_RATE_UNDERFLOOR,
    DEFAULT_LOSS_FACTOR,
    DOMAIN,
    HEAT,
    SERVICE_CLEAR_HEAT_HISTORY,
    SERVICE_CLEAR_HOLIDAY,
    SERVICE_DISABLE_ZONE,
    SERVICE_ENABLE_ZONE,
    SERVICE_REMOVE_PRESET_TEMPERATURE,
    SERVICE_RENAME_ZONE,
    SERVICE_RESET_THERMAL_PARAMETERS,
    SERVICE_SET_HOLIDAY,
    SERVICE_SET_PRESET_TEMPERATURE,
    SERVICE_SET_THERMAL_PARAMETERS,
    SERVICE_SET_ZONE_HOLIDAY_TARGET,
    SERVICE_SET_ZONE_SCHEDULE,
    SERVICE_SKIP_NEXT_TRANSITION,
    WEEKDAYS,
)
from .coordinator import HestiaZoneCoordinator
from .hub import DATA_HUB
from .migration import async_zone_device
from .store import normalise_zone_id
from .thermal_model import (
    BASE_RATE_MAX,
    BASE_RATE_MIN,
    LOSS_FACTOR_MAX,
    LOSS_FACTOR_MIN,
)

_LOGGER = logging.getLogger(__name__)

ZONE_SCHEMA = vol.Schema({vol.Required("zone_id"): cv.string})


@callback
def async_register_services(hass: HomeAssistant) -> None:
    """Register all services."""

    def _zone(call: ServiceCall) -> HestiaZoneCoordinator:
        zone_id = call.data["zone_id"]
        coordinator = hass.data[DATA_HUB].coordinators.get(zone_id)
        if coordinator is None:
            raise ServiceValidationError(f"Zone {zone_id!r} not found")
        return coordinator

    async def _set_schedule(call: ServiceCall) -> None:
        zone = _zone(call)
        try:
            await zone.async_set_schedule(call.data["day"], call.data["slots"])
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def _enable_zone(call: ServiceCall) -> None:
        await _zone(call).async_set_enabled(True)

    async def _disable_zone(call: ServiceCall) -> None:
        await _zone(call).async_set_enabled(False)

    async def _skip_next(call: ServiceCall) -> None:
        zone = _zone(call)
        await zone.hub.engine.async_skip_next_transition(zone.zone_id)

    async def _rename_zone(call: ServiceCall) -> None:
        await _async_rename_zone(hass, call.data["zone_id"], call.data["new_zone_id"])

    async def _set_holiday(call: ServiceCall) -> dict:
        if "until" in call.data:
            payload = {"until": call.data["until"]}
        elif "until_text" in call.data:
            payload = {"text": call.data["until_text"]}
        else:
            raise ServiceValidationError("Provide either until or until_text")
        try:
            until = await hass.data[DATA_HUB].engine.async_handle_holiday_request(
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

    async def _clear_holiday(call: ServiceCall) -> None:
        await hass.data[DATA_HUB].engine.async_clear_holiday()

    async def _set_zone_holiday_target(call: ServiceCall) -> None:
        zone = _zone(call)
        try:
            await zone.async_set_holiday_target(
                preset=call.data.get("preset"),
                temperature=call.data.get("temperature"),
                temperature_high=call.data.get("temperature_high"),
            )
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err

    async def _set_thermal_parameters(call: ServiceCall) -> None:
        changes = {
            key: call.data[key]
            for key in ("base_heat_rate", "loss_factor")
            if key in call.data
        }
        if not changes:
            raise ServiceValidationError(
                "Provide base_heat_rate, loss_factor, or both"
            )
        zone = _zone(call)
        _update_thermal(zone, call.data["mode"], changes)
        zone.async_publish()

    async def _reset_thermal_parameters(call: ServiceCall) -> None:
        zone = _zone(call)
        for mode, rate in (
            (HEAT, DEFAULT_HEAT_RATE_UNDERFLOOR), (COOL, DEFAULT_COOL_RATE)
        ):
            _update_thermal(zone, mode, {
                "base_heat_rate": rate, "loss_factor": DEFAULT_LOSS_FACTOR,
            })
        zone.async_publish()

    def _update_thermal(zone: HestiaZoneCoordinator, mode: str, changes: dict) -> None:
        store = zone.hub.store
        params = store.zones[zone.zone_id].thermal_for(mode)
        store.async_update_thermal_params(
            zone.zone_id, replace(params, **changes), mode
        )

    async def _clear_heat_history(call: ServiceCall) -> None:
        zone = _zone(call)
        zone.hub.store.async_clear_heat_history(zone.zone_id)
        zone.async_publish()

    async def _set_preset_temperature(call: ServiceCall) -> None:
        zone = _zone(call)
        try:
            zone.hub.thermal.validate_preset(zone.zone_id, call.data["preset"])
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        zone.hub.thermal.set_preset_temperature(
            zone.zone_id, call.data["preset"], call.data["temperature"],
            call.data["mode"],
        )
        zone.async_publish()

    async def _remove_preset_temperature(call: ServiceCall) -> None:
        zone, preset = _zone(call), call.data["preset"]
        if not zone.hub.thermal.remove_preset_temperature(
            zone.zone_id, preset, call.data["mode"]
        ):
            raise ServiceValidationError(
                f"Zone {zone.zone_id!r} has no stored temperature for preset {preset!r}"
            )
        zone.async_publish()

    def _between(low: float, high: float) -> vol.All:
        return vol.All(vol.Coerce(float), vol.Range(min=low, max=high))

    mode_field = {vol.Optional("mode", default=HEAT): vol.In((HEAT, COOL))}

    for service, handler, schema in (
        (SERVICE_SET_ZONE_SCHEDULE, _set_schedule, ZONE_SCHEMA.extend({
            vol.Required("day"): vol.In(WEEKDAYS),
            vol.Required("slots"): list,
        })),
        (SERVICE_ENABLE_ZONE, _enable_zone, ZONE_SCHEMA),
        (SERVICE_DISABLE_ZONE, _disable_zone, ZONE_SCHEMA),
        (SERVICE_SKIP_NEXT_TRANSITION, _skip_next, ZONE_SCHEMA),
        (SERVICE_RENAME_ZONE, _rename_zone, ZONE_SCHEMA.extend({
            vol.Required("new_zone_id"): cv.string,
        })),
        (SERVICE_CLEAR_HOLIDAY, _clear_holiday, vol.Schema({})),
        (SERVICE_SET_ZONE_HOLIDAY_TARGET, _set_zone_holiday_target, vol.All(
            ZONE_SCHEMA.extend({
                vol.Exclusive("preset", "holiday_target"): cv.string,
                vol.Exclusive("temperature", "holiday_target"): vol.Coerce(float),
                vol.Optional("temperature_high"): vol.Coerce(float),
            }),
            cv.has_at_least_one_key("preset", "temperature"),
        )),
        (SERVICE_SET_THERMAL_PARAMETERS, _set_thermal_parameters, ZONE_SCHEMA.extend({
            **mode_field,
            vol.Optional("base_heat_rate"): _between(BASE_RATE_MIN, BASE_RATE_MAX),
            vol.Optional("loss_factor"): _between(LOSS_FACTOR_MIN, LOSS_FACTOR_MAX),
        })),
        (SERVICE_RESET_THERMAL_PARAMETERS, _reset_thermal_parameters, ZONE_SCHEMA),
        (SERVICE_CLEAR_HEAT_HISTORY, _clear_heat_history, ZONE_SCHEMA),
        (SERVICE_SET_PRESET_TEMPERATURE, _set_preset_temperature, ZONE_SCHEMA.extend({
            **mode_field,
            vol.Required("preset"): cv.string,
            vol.Required("temperature"): _between(5, 30),
        })),
        (SERVICE_REMOVE_PRESET_TEMPERATURE, _remove_preset_temperature,
         ZONE_SCHEMA.extend({**mode_field, vol.Required("preset"): cv.string})),
    ):
        hass.services.async_register(DOMAIN, service, handler, schema=schema)

    hass.services.async_register(
        DOMAIN, SERVICE_SET_HOLIDAY, _set_holiday,
        schema=vol.Schema({
            vol.Exclusive("until", "holiday_until"): cv.string,
            vol.Exclusive("until_text", "holiday_until"): cv.string,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )


async def _async_rename_zone(hass: HomeAssistant, old_id: str, new_id: str) -> None:
    """Change a zone's ID in its config entry, the store and the registries.

    The ID is part of the unique IDs, so without this a changed ID would be a
    new zone without schedule, learned data and history.
    """
    store = hass.data[DATA_HUB].store
    entry = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, old_id)
    if entry is None or store.async_get_zone(old_id) is None:
        raise ServiceValidationError(f"Zone {old_id!r} not found")
    try:
        new_id = normalise_zone_id(new_id)
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    if new_id == old_id:
        return
    if store.async_get_zone(new_id) is not None:
        raise ServiceValidationError(f"Zone {new_id!r} already exists")

    was_loaded = old_id in hass.data[DATA_HUB].coordinators
    if was_loaded and not await hass.config_entries.async_unload(entry.entry_id):
        raise ServiceValidationError(f"Zone {old_id!r} could not be unloaded")

    store.async_rename_zone(old_id, new_id)
    await store.async_save()

    ent_reg = er.async_get(hass)
    prefix = f"{DOMAIN}_{old_id}_"
    for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if entity.unique_id.startswith(prefix):
            suffix = entity.unique_id.removeprefix(prefix)
            ent_reg.async_update_entity(
                entity.entity_id, new_unique_id=f"{DOMAIN}_{new_id}_{suffix}"
            )
    dev_reg = dr.async_get(hass)
    if device := async_zone_device(hass, entry, old_id):
        dev_reg.async_update_device(device.id, new_identifiers={(DOMAIN, new_id)})

    hass.config_entries.async_update_entry(
        entry, unique_id=new_id, data={**entry.data, ATTR_ZONE_ID: new_id}
    )
    _LOGGER.info("Zone %s renamed to %s", old_id, new_id)
    if was_loaded:
        await hass.config_entries.async_setup(entry.entry_id)
