"""MQTT for Hestia Scheduler: notifications, and requests from a second server.

- Pre-transition preemption messages (published, then a response is awaited)
- Post-transition messages with a rollback window, and rollback commands
- Holiday mode requests
- The full schedule state (retained)

MQTT is optional and heating must never depend on it.  Without the MQTT
integration, or while its broker is down, nothing is sent and the schedule runs
on; publishing reports failure instead of raising.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import homeassistant.util.dt as dt_util
from homeassistant.components import mqtt
from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import (
    MQTT_DOMAIN,
    MQTT_TOPIC_HOLIDAY_MODE,
    MQTT_TOPIC_PREEMPT,
    MQTT_TOPIC_PREEMPT_RESPONSE,
    MQTT_TOPIC_ROLLBACK,
    MQTT_TOPIC_STATE,
    MQTT_TOPIC_TRANSITION,
    WEEKDAYS,
)

if TYPE_CHECKING:
    from .store import ScheduleSlot, ScheduleStorage
    from .thermal_model import ThermalModel

_LOGGER = logging.getLogger(__name__)

# (temperature, high temperature, preset), see thermostat.current_setting
type Setting = tuple[float | None, float | None, str | None]


@callback
def mqtt_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    """Return the MQTT config entry; empty if MQTT is not set up or is disabled."""
    return hass.config_entries.async_entries(
        MQTT_DOMAIN, include_ignore=False, include_disabled=False
    )


class MqttHandler:
    """Handles MQTT-based preemption and rollback messaging."""

    def __init__(
        self, hass: HomeAssistant, store: "ScheduleStorage", thermal: "ThermalModel"
    ) -> None:
        self.hass = hass
        self.store = store
        self.thermal = thermal
        self._zones: set[str] = set()
        self._active = False
        self._unsubs: list[Callable[[], None]] = []
        # topic -> unsubscribe callback, while MQTT is loaded
        self._subscriptions: dict[str, Callable[[], None]] = {}
        self._subscribe_lock = asyncio.Lock()
        # zone_id -> asyncio.Future resolved when preempt response arrives
        self._preempt_futures: dict[str, asyncio.Future] = {}
        # zone_id -> rollback context (expires, previous state)
        self._rollback_contexts: dict[str, dict] = {}
        # Callback provided by scheduler engine for rollback execution
        self._rollback_callback: Callable[..., Any] | None = None
        self._holiday_callback: Callable[[dict, str], Any] | None = None
        self._holiday_state_provider: Callable[[], dict] | None = None
        self._last_holiday_request: dict | None = None

    def set_rollback_callback(self, cb: Callable[..., Any]) -> None:
        """Register callback for when a rollback command arrives.

        Signature: cb(zone_id, temperature, temperature_high, preset)
        """
        self._rollback_callback = cb

    def set_holiday_callback(self, cb: Callable[[dict, str], Any]) -> None:
        """Register the engine callback that applies holiday requests."""
        self._holiday_callback = cb

    def set_holiday_state_provider(self, cb: Callable[[], dict]) -> None:
        """Register a callback that builds the retained holiday state."""
        self._holiday_state_provider = cb

    def clear_rollback_contexts(self) -> None:
        """Holiday mode supersedes pending transition rollback windows."""
        self._rollback_contexts.clear()

    def _zone_name(self, zone_id: str) -> str:
        """Return the display name for a zone, falling back to its zone_id.

        zone_id is a machine identifier (used in topics and tags) and may be
        a plain number, so payloads also carry the name for anything
        user-facing.
        """
        zone = self.store.async_get_zone(zone_id)
        return zone.name if zone and zone.name else zone_id

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    @property
    def available(self) -> bool:
        """Whether the MQTT integration is loaded (its broker may still be down)."""
        return any(
            entry.state is ConfigEntryState.LOADED for entry in mqtt_entries(self.hass)
        )

    @callback
    def async_setup(
        self, on_connected: Callable[[], None], on_configured: Callable[[], None]
    ) -> None:
        """Start using MQTT, now or as soon as it is set up.

        on_connected is called when the broker connection is (back) up, and
        on_configured when the MQTT integration was added, removed or reloaded.
        """
        self._active = True

        @callback
        def _on_entry_changed(_change: ConfigEntryChange, entry: ConfigEntry) -> None:
            if entry.domain == MQTT_DOMAIN:
                self._async_sync_subscriptions()
                on_configured()

        @callback
        def _on_connection_status(connected: bool) -> None:
            if connected:
                on_connected()

        self._unsubs = [
            async_dispatcher_connect(
                self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, _on_entry_changed
            ),
            mqtt.async_subscribe_connection_status(self.hass, _on_connection_status),
        ]
        self._async_sync_subscriptions()

    @callback
    def async_unload(self) -> None:
        """Stop using MQTT."""
        self._active = False
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        self._async_unsubscribe(list(self._subscriptions))

    @callback
    def async_add_zone(self, zone_id: str) -> None:
        """Start handling one zone's topics."""
        self._zones.add(zone_id)
        self._async_sync_subscriptions()

    @callback
    def async_remove_zone(self, zone_id: str) -> None:
        """Stop handling one zone's topics and forget its pending rollback."""
        self._zones.discard(zone_id)
        self._async_unsubscribe(list(self._zone_topics(zone_id)))
        self._rollback_contexts.pop(zone_id, None)

    @callback
    def _async_sync_subscriptions(self) -> None:
        if self.available:
            self.hass.async_create_task(self._async_subscribe())
        else:
            # MQTT is being unloaded.  Kept subscriptions would be restored with
            # the next client, out of reach of the callbacks that end them.
            self._async_unsubscribe(list(self._subscriptions))

    async def _async_subscribe(self) -> None:
        async with self._subscribe_lock:
            for topic, handler in self._topics().items():
                if topic in self._subscriptions or not self.available:
                    continue
                try:
                    unsub = await mqtt.async_subscribe(self.hass, topic, handler)
                except Exception as err:  # noqa: BLE001 - see the module docstring
                    _LOGGER.warning("Could not subscribe to %s: %s", topic, err)
                    continue
                self._subscriptions[topic] = unsub
                if topic not in self._topics() or not self.available:
                    self._async_unsubscribe([topic])  # it was removed meanwhile

    @callback
    def _async_unsubscribe(self, topics: list[str]) -> None:
        for topic in topics:
            if unsub := self._subscriptions.pop(topic, None):
                unsub()

    async def _async_publish(self, topic: str, payload: dict, *, retain: bool = False) -> bool:
        """Publish a message; return False if it could not be sent.  Never raises."""
        if not self.available:
            _LOGGER.debug("MQTT is not set up, %s not published", topic)
            return False
        try:
            await mqtt.async_publish(
                self.hass, topic, json.dumps(payload), qos=0, retain=retain
            )
        except Exception as err:  # noqa: BLE001 - see the module docstring
            _LOGGER.warning("Could not publish %s: %s", topic, err)
            return False
        return True

    # ------------------------------------------------------------------
    # Incoming messages
    # ------------------------------------------------------------------

    def _topics(self) -> dict[str, Callable]:
        """Return the message handler of every topic to subscribe to."""
        if not self._active:
            return {}
        topics: dict[str, Callable] = {MQTT_TOPIC_HOLIDAY_MODE: self._on_holiday_set}
        for zone_id in self._zones:
            topics.update(self._zone_topics(zone_id))
        return topics

    def _zone_topics(self, zone_id: str) -> dict[str, Callable]:
        @callback
        def _on_preempt_response(msg) -> None:
            action = _json_object(msg.payload).get("action", "proceed")
            _LOGGER.debug("Zone %s preempt response: %s", zone_id, action)
            future = self._preempt_futures.get(zone_id)
            if future and not future.done():
                future.set_result(action)

        @callback
        def _on_rollback(msg) -> None:
            if _json_object(msg.payload).get("action") == "restore_previous":
                self._async_execute_rollback(zone_id)

        return {
            MQTT_TOPIC_PREEMPT_RESPONSE.format(zone_id=zone_id): _on_preempt_response,
            MQTT_TOPIC_ROLLBACK.format(zone_id=zone_id): _on_rollback,
        }

    @callback
    def _async_execute_rollback(self, zone_id: str) -> None:
        ctx = self._rollback_contexts.pop(zone_id, None)
        if ctx is None:
            _LOGGER.warning("Zone %s: rollback received but no context available", zone_id)
            return
        if dt_util.utcnow() > ctx["expires"]:
            _LOGGER.info("Zone %s: rollback expired, ignoring", zone_id)
            return
        _LOGGER.info("Zone %s: executing rollback to %s", zone_id, ctx["previous"])
        if self._rollback_callback:
            self.hass.async_create_task(
                self._rollback_callback(zone_id, *ctx["previous"])
            )

    @callback
    def _on_holiday_set(self, msg) -> None:
        self.hass.async_create_task(
            self._async_process_holiday_request(_json_object(msg.payload))
        )

    async def _async_process_holiday_request(self, payload: dict) -> None:
        """Apply a request and expose its result on the retained state topic."""
        request_id = str(payload.get("request_id") or "")
        try:
            if self._holiday_callback is None:
                raise RuntimeError("Holiday mode is not ready")
            until = await self._holiday_callback(payload, "mqtt")
            self._last_holiday_request = {
                "request_id": request_id,
                "ok": True,
                "until": until.isoformat() if until else None,
                "error": None,
            }
        except Exception as err:
            _LOGGER.warning("Holiday request %s rejected: %s", request_id, err)
            self._last_holiday_request = {
                "request_id": request_id,
                "ok": False,
                "until": None,
                "error": str(err),
            }
        await self.async_publish_state()

    # ------------------------------------------------------------------
    # Preemption flow
    # ------------------------------------------------------------------

    async def async_request_preemption(
        self,
        zone_id: str,
        current: Setting,
        slot: "ScheduleSlot",
        lead_seconds: int,
    ) -> tuple[bool, bool]:
        """Publish a preemption request and wait for response.

        If it cannot be published nobody can answer, so the transition proceeds.

        Returns (should_proceed, user_responded):
          - should_proceed: True to apply the transition, False to skip
          - user_responded: True if the user explicitly tapped a button
        """
        payload = {
            "zone_id": zone_id,
            "name": self._zone_name(zone_id),
            "current_temp": current[0],
            "current_temp_high": current[1],
            "current_preset": current[2],
            "next_temp": slot.temperature,
            "next_temp_high": slot.temperature_high,
            "next_preset": slot.preset,
            "scheduled_time": slot.time,
            "deadline_seconds": lead_seconds,
        }
        topic = MQTT_TOPIC_PREEMPT.format(zone_id=zone_id)
        if not await self._async_publish(topic, payload):
            return True, False
        _LOGGER.info(
            "Zone %s: preemption published, waiting %ds for response",
            zone_id, lead_seconds,
        )

        future: asyncio.Future = self.hass.loop.create_future()
        self._preempt_futures[zone_id] = future

        user_responded = False
        try:
            action = await asyncio.wait_for(
                asyncio.shield(future),
                timeout=float(lead_seconds),
            )
            user_responded = True
        except asyncio.TimeoutError:
            _LOGGER.info("Zone %s: preemption timed out, proceeding", zone_id)
            action = "proceed"
        finally:
            self._preempt_futures.pop(zone_id, None)

        return action != "skip", user_responded

    # ------------------------------------------------------------------
    # Post-transition notifications
    # ------------------------------------------------------------------

    async def async_publish_transition(
        self,
        zone_id: str,
        user_responded: bool,
        slot: "ScheduleSlot",
        previous: Setting,
        next_slot_time: datetime | None,
    ) -> None:
        """Publish a transition event with optional rollback context.

        If user_responded is False, a rollback notification window is opened
        that expires at the next scheduled transition (or 6 hours max).
        """
        rollback_available = not user_responded
        expires = None

        if rollback_available:
            now = dt_util.utcnow()
            # Documented behaviour: until the next transition OR 6 hours,
            # whichever comes first (was: next transition only, i.e. up to days).
            expires = now + timedelta(hours=6)
            if next_slot_time is not None:
                expires = min(expires, next_slot_time)

            self._rollback_contexts[zone_id] = {
                "previous": previous,
                "expires": expires,
            }

        payload = {
            "zone_id": zone_id,
            "name": self._zone_name(zone_id),
            "event": "transition_executed",
            "user_responded": user_responded,
            "new_temp": slot.temperature,
            "new_temp_high": slot.temperature_high,
            "new_preset": slot.preset,
            "previous_temp": previous[0],
            "previous_temp_high": previous[1],
            "previous_preset": previous[2],
            "rollback_available": rollback_available,
            "rollback_expires": expires.isoformat() if expires else None,
        }
        topic = MQTT_TOPIC_TRANSITION.format(zone_id=zone_id)
        if await self._async_publish(topic, payload):
            _LOGGER.debug(
                "Zone %s: transition event published (rollback=%s)",
                zone_id, rollback_available,
            )

    # ------------------------------------------------------------------
    # Schedule state (retained)
    # ------------------------------------------------------------------

    async def async_publish_state(self) -> None:
        """Publish full schedule state as a retained message."""
        zones = [
            zone for zone in self.store.async_get_all_zones()
            if zone.zone_id in self._zones
        ]
        payload: dict[str, Any] = {
            "zones": [],
            "published_at": dt_util.utcnow().isoformat(),
        }
        for zone in zones:
            zone_data: dict[str, Any] = {
                "zone_id": zone.zone_id,
                "name": zone.name,
                "climate_entity": zone.climate_entity,
                "enabled": zone.enabled,
                "days": {},
                "holiday_target": self.thermal.holiday_target(zone).to_dict(),
            }
            for day in WEEKDAYS:
                slots = zone.days.get(day, [])
                zone_data["days"][day] = [s.to_dict() for s in slots]
            payload["zones"].append(zone_data)

        if self._holiday_state_provider:
            holiday = dict(self._holiday_state_provider())
            holiday["last_request"] = self._last_holiday_request
            payload["holiday"] = holiday

        await self._async_publish(MQTT_TOPIC_STATE, payload, retain=True)


def _json_object(payload: Any) -> dict:
    """Parse a message; anything but a JSON object counts as an empty one."""
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
