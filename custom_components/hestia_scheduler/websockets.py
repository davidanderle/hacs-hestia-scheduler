"""WebSocket API for Hestia Scheduler frontend card."""
from __future__ import annotations

import voluptuous as vol

from homeassistant.components.websocket_api import decorators, async_register_command
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import (
    ATTR_ENABLED,
    ATTR_ZONE_ID,
    DOMAIN,
    SIGNAL_ZONES_UPDATED,
    WEEKDAYS,
)
from .coordinator import HestiaZoneCoordinator
from .hub import DATA_HUB

# WebSocket message type prefixes
WS_TYPE_GET_ZONES = f"{DOMAIN}/zones"
WS_TYPE_GET_ZONE = f"{DOMAIN}/zone"
WS_TYPE_UPDATE_SCHEDULE = f"{DOMAIN}/update_schedule"
WS_TYPE_ENABLE_ZONE = f"{DOMAIN}/enable_zone"
WS_TYPE_SUBSCRIBE = f"{DOMAIN}/subscribe"
WS_TYPE_SET_HOLIDAY_TARGET = f"{DOMAIN}/set_holiday_target"
WS_TYPE_SET_HOLIDAY = f"{DOMAIN}/set_holiday"
WS_TYPE_CLEAR_HOLIDAY = f"{DOMAIN}/clear_holiday"


def _get_zone(hass: HomeAssistant, connection, msg) -> HestiaZoneCoordinator | None:
    """Return the message's zone, or send an error and return None."""
    zone = hass.data[DATA_HUB].coordinators.get(msg[ATTR_ZONE_ID])
    if zone is None:
        connection.send_error(
            msg["id"], "zone_not_found", f"Zone {msg[ATTR_ZONE_ID]!r} not found"
        )
    return zone


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

@callback
@decorators.websocket_command(
    {vol.Required("type"): WS_TYPE_GET_ZONES}
)
def ws_get_zones(hass: HomeAssistant, connection, msg) -> None:
    """Return all zones."""
    connection.send_result(
        msg["id"], [zone.to_api() for zone in hass.data[DATA_HUB].ordered_coordinators()]
    )


@callback
@decorators.websocket_command(
    {
        vol.Required("type"): WS_TYPE_GET_ZONE,
        vol.Required(ATTR_ZONE_ID): str,
    }
)
def ws_get_zone(hass: HomeAssistant, connection, msg) -> None:
    """Return a single zone."""
    if zone := _get_zone(hass, connection, msg):
        connection.send_result(msg["id"], zone.to_api())


@decorators.websocket_command(
    {
        vol.Required("type"): WS_TYPE_UPDATE_SCHEDULE,
        vol.Required(ATTR_ZONE_ID): str,
        vol.Required("day"): vol.In(WEEKDAYS),
        vol.Required("slots"): list,
    }
)
@decorators.async_response
async def ws_update_schedule(hass: HomeAssistant, connection, msg) -> None:
    """Update the schedule for one day of a zone."""
    if not (zone := _get_zone(hass, connection, msg)):
        return
    try:
        await zone.async_set_schedule(msg["day"], msg["slots"])
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_data", str(err))
        return
    connection.send_result(msg["id"], zone.to_api())


@decorators.websocket_command(
    {
        vol.Required("type"): WS_TYPE_ENABLE_ZONE,
        vol.Required(ATTR_ZONE_ID): str,
        vol.Required(ATTR_ENABLED): bool,
    }
)
@decorators.async_response
async def ws_enable_zone(hass: HomeAssistant, connection, msg) -> None:
    """Enable or disable a zone."""
    if zone := _get_zone(hass, connection, msg):
        await zone.async_set_enabled(msg[ATTR_ENABLED])
        connection.send_result(msg["id"], zone.to_api())


@decorators.websocket_command(
    {
        vol.Required("type"): WS_TYPE_SET_HOLIDAY_TARGET,
        vol.Required(ATTR_ZONE_ID): str,
        vol.Exclusive("preset", "target"): str,
        vol.Exclusive("temperature", "target"): vol.Coerce(float),
        vol.Optional("temperature_high"): vol.Any(None, vol.Coerce(float)),
    }
)
@decorators.async_response
async def ws_set_holiday_target(hass: HomeAssistant, connection, msg) -> None:
    """Update one zone's Holiday mode preset/temperature."""
    if not (zone := _get_zone(hass, connection, msg)):
        return
    try:
        await zone.async_set_holiday_target(
            preset=msg.get("preset"),
            temperature=msg.get("temperature"),
            temperature_high=msg.get("temperature_high"),
        )
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_data", str(err))
        return
    connection.send_result(msg["id"], zone.to_api())


@decorators.websocket_command(
    {
        vol.Required("type"): WS_TYPE_SET_HOLIDAY,
        vol.Exclusive("until", "holiday_until"): str,
        vol.Exclusive("until_text", "holiday_until"): str,
    }
)
@decorators.async_response
async def ws_set_holiday(hass: HomeAssistant, connection, msg) -> None:
    """Enable or adjust Holiday mode from the schedule card."""
    if "until" not in msg and "until_text" not in msg:
        connection.send_error(
            msg["id"], "invalid_data", "Provide either until or until_text"
        )
        return
    payload = {key: msg[key] for key in ("until", "until_text") if key in msg}
    if "until_text" in payload:
        payload["text"] = payload.pop("until_text")
    engine = hass.data[DATA_HUB].engine
    try:
        until = await engine.async_handle_holiday_request(payload, source="card")
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_data", str(err))
        return
    connection.send_result(
        msg["id"],
        {"ok": True, "until": until.isoformat() if until else None, "error": None},
    )


@decorators.websocket_command({vol.Required("type"): WS_TYPE_CLEAR_HOLIDAY})
@decorators.async_response
async def ws_clear_holiday(hass: HomeAssistant, connection, msg) -> None:
    """Cancel Holiday mode from the card banner."""
    engine = hass.data[DATA_HUB].engine
    await engine.async_clear_holiday()
    connection.send_result(msg["id"], {"success": True})


@callback
@decorators.websocket_command(
    {vol.Required("type"): WS_TYPE_SUBSCRIBE}
)
def ws_subscribe(hass: HomeAssistant, connection, msg) -> None:
    """Send an event whenever the card should reload its zones."""

    @callback
    def _on_update(zone_id: str) -> None:
        connection.send_event(msg["id"], {ATTR_ZONE_ID: zone_id})

    connection.subscriptions[msg["id"]] = async_dispatcher_connect(
        hass, SIGNAL_ZONES_UPDATED, _on_update
    )
    connection.send_result(msg["id"])


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

@callback
def async_register_websockets(hass: HomeAssistant) -> None:
    """Register all WebSocket commands."""
    for handler in (
        ws_get_zones,
        ws_get_zone,
        ws_update_schedule,
        ws_enable_zone,
        ws_set_holiday_target,
        ws_set_holiday,
        ws_clear_holiday,
        ws_subscribe,
    ):
        async_register_command(hass, handler)
