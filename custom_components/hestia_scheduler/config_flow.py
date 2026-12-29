"""Config flow for Hestia Scheduler: one entry per heating zone."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
)

from .const import (
    ATTR_BASE_HEAT_RATE,
    ATTR_CLIMATE_ENTITY,
    ATTR_OUTSIDE_TEMP_ENTITY,
    ATTR_ZONE_ID,
    ATTR_ZONE_NAME,
    DEFAULT_HEAT_RATE_UNDERFLOOR,
    DOMAIN,
)
from .mqtt_handler import mqtt_entries
from .store import normalise_zone_id
from .thermal_model import BASE_RATE_MAX, BASE_RATE_MIN

ENTITIES_SCHEMA = vol.Schema({
    vol.Required(ATTR_CLIMATE_ENTITY): EntitySelector(
        EntitySelectorConfig(domain=CLIMATE_DOMAIN)
    ),
    vol.Optional(ATTR_OUTSIDE_TEMP_ENTITY): EntitySelector(
        EntitySelectorConfig(domain="sensor")
    ),
})

ZONE_SCHEMA = vol.Schema({
    vol.Required(ATTR_ZONE_NAME): TextSelector(),
    vol.Required(ATTR_ZONE_ID): TextSelector(),
    **ENTITIES_SCHEMA.schema,
    vol.Required(
        ATTR_BASE_HEAT_RATE, default=DEFAULT_HEAT_RATE_UNDERFLOOR
    ): NumberSelector(
        NumberSelectorConfig(
            min=BASE_RATE_MIN, max=BASE_RATE_MAX, step=0.05,
            mode=NumberSelectorMode.BOX,
        )
    ),
})


class HestiaSchedulerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add a heating zone."""

    VERSION = 2

    _mqtt_checked = False

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HestiaSchedulerOptionsFlow:
        return HestiaSchedulerOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if not self._mqtt_checked and not self._async_current_entries():
            self._mqtt_checked = True
            if not mqtt_entries(self.hass):
                return await self.async_step_no_mqtt()

        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                zone_id = normalise_zone_id(user_input[ATTR_ZONE_ID])
            except ValueError:
                errors[ATTR_ZONE_ID] = "invalid_zone_id"
            else:
                await self.async_set_unique_id(zone_id, raise_on_progress=False)
                if self.hass.config_entries.async_entry_for_domain_unique_id(
                    DOMAIN, zone_id
                ):
                    errors[ATTR_ZONE_ID] = "zone_id_exists"
                else:
                    return self._create_entry({**user_input, ATTR_ZONE_ID: zone_id})
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(ZONE_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_no_mqtt(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Before the first zone: say what does not work without MQTT."""
        if user_input is not None:
            return await self.async_step_user()
        return self.async_show_form(step_id="no_mqtt")

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """Create an entry for a zone from the former single entry."""
        await self.async_set_unique_id(import_data[ATTR_ZONE_ID])
        self._abort_if_unique_id_configured()
        return self._create_entry(import_data)

    def _create_entry(self, zone: dict[str, Any]) -> ConfigFlowResult:
        data = dict(zone)
        return self.async_create_entry(title=data.pop(ATTR_ZONE_NAME), data=data)


class HestiaSchedulerOptionsFlow(OptionsFlow):
    """Change a zone's entities.  The name is changed with the entry's Rename."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            # An explicit None, so a cleared sensor overrides the entry's data.
            return self.async_create_entry(
                data={ATTR_OUTSIDE_TEMP_ENTITY: None, **user_input}
            )
        current = {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(ENTITIES_SCHEMA, current),
        )
