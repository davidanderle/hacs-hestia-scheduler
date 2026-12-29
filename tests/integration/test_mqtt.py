"""MQTT is optional, and its failures never reach the heating."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

from conftest import DOMAIN, STORAGE_KEY, Thermostat, add_thermostats, schedule_zone

MONDAY = datetime(2026, 11, 23, tzinfo=timezone.utc)
BELL = [
    {"time": "07:00", "preset": "home"},
    {"time": "09:00", "preset": "away", "preemptable": True},
    {"time": "17:00", "preset": "home"},
]
PUBLISH = "homeassistant.components.mqtt.async_publish"
DISCONNECTED = HomeAssistantError("The client is not currently connected.")


@pytest.fixture(autouse=True)
def no_connection_test(monkeypatch):
    """Newer versions try the broker first; the mock would let that time out."""
    monkeypatch.setattr(
        "homeassistant.components.mqtt.client.MQTT_TIMEOUT", 0.01, raising=False
    )


async def step(hass, freezer, hours):
    """Advance without waiting for a phone reply that may be pending."""
    to = MONDAY + timedelta(hours=hours)
    freezer.move_to(to)
    async_fire_time_changed(hass, to)
    await settle()


async def settle():
    for _ in range(60):
        await asyncio.sleep(0)


async def add_mqtt(hass):
    """Set up the MQTT integration; only the network client is a mock."""
    entry = MockConfigEntry(
        domain="mqtt", data={"broker": "mock"}, version=1, minor_version=2
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def bell_zone(hass, freezer):
    thermostat = Thermostat(presets=["home", "away"], room=21.0)
    await add_thermostats(hass, thermostat)
    freezer.move_to(MONDAY + timedelta(hours=8))
    await schedule_zone(hass, BELL)
    thermostat.calls.clear()
    return thermostat


def mqtt_issue(hass):
    return ir.async_get(hass).async_get_issue(DOMAIN, "mqtt_required")


async def test_schedule_runs_on_while_the_broker_is_down(hass, freezer):
    thermostat = await bell_zone(hass, freezer)
    with patch(PUBLISH, AsyncMock(side_effect=DISCONNECTED)) as publish:
        await step(hass, freezer, 8.75)
        assert publish.await_count == 1
        # Nobody can answer, so nothing waits for an answer.
        assert hass.data[DOMAIN].engine._timers["t"]._preempt_task.done()
        await step(hass, freezer, 9)
        assert thermostat.calls == ["away"]
        await step(hass, freezer, 17)
        await step(hass, freezer, 31)
        assert thermostat.calls == ["away", "home", "home"]
        # Editing works as well.
        await hass.services.async_call(DOMAIN, "set_zone_schedule", {
            "zone_id": "t", "day": "wed", "slots": BELL,
        }, blocking=True)
        await hass.services.async_call(
            DOMAIN, "set_holiday", {"until_text": "3d"}, blocking=True
        )
    await hass.async_block_till_done()
    assert thermostat.calls[-1] == "away"


async def test_every_zone_starts_when_the_broker_is_down(hass, hass_storage, freezer):
    zones = [Thermostat(name, presets=["home", "away"], room=21.0) for name in "ab"]
    await add_thermostats(hass, *zones)
    freezer.move_to(MONDAY + timedelta(hours=10))
    days = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    hass_storage[STORAGE_KEY] = {
        "version": 1, "minor_version": 1, "key": STORAGE_KEY, "data": {
            "shutdown_time": (MONDAY + timedelta(hours=8)).isoformat(),
            "zones": [{"zone_id": z, "days": {d: BELL for d in days}} for z in "ab"],
        },
    }
    hass.set_state(CoreState.starting)
    for name in "ab":
        MockConfigEntry(
            domain=DOMAIN, version=2, unique_id=name, title=name,
            data={"zone_id": name, "climate_entity": f"climate.{name}"},
        ).add_to_hass(hass)
    await hass.config_entries.async_setup(hass.config_entries.async_entries(DOMAIN)[0].entry_id)
    await hass.async_block_till_done()
    with patch(PUBLISH, AsyncMock(side_effect=DISCONNECTED)):
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        assert [z.calls for z in zones] == [["away"], ["away"]]
        await step(hass, freezer, 17)
    assert [z.calls for z in zones] == [["away", "home"], ["away", "home"]]


async def test_one_broken_zone_does_not_stop_the_others(hass, hass_storage):
    zones = [Thermostat(name, presets=["home", "away"]) for name in "ab"]
    await add_thermostats(hass, *zones)
    await schedule_zone(hass, BELL, "a")
    await schedule_zone(hass, BELL, "b")
    engine = hass.data[DOMAIN].engine
    await engine.async_stop()
    with patch.object(engine._timers["a"], "async_start", side_effect=RuntimeError("x")):
        await engine.async_start()
    assert engine._timers["b"].next_slot is not None
    assert engine._purge_cancel is not None


async def test_reply_and_rollback(hass, freezer):
    thermostat = await bell_zone(hass, freezer)
    with patch(PUBLISH, AsyncMock()) as publish:
        await step(hass, freezer, 8.75)
        sent = json.loads(publish.await_args.args[2])
        assert publish.await_args.args[1] == "hestia/scheduler/t/preempt"
        assert (sent["next_preset"], sent["deadline_seconds"]) == ("away", 900)
        async_fire_mqtt_message(hass, "hestia/scheduler/t/preempt/response", '{"action": "skip"}')
        await settle()
        await step(hass, freezer, 9)
        assert thermostat.calls == []  # still Home
        await step(hass, freezer, 32.75)
        await step(hass, freezer, 33)
        assert thermostat.calls[-1] == "away"
        async_fire_mqtt_message(hass, "hestia/scheduler/t/rollback", '{"action": "restore_previous"}')
        await settle()
        assert thermostat.calls[-1] == "home"


async def test_state_is_sent_again_when_the_broker_returns(hass, freezer):
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    await bell_zone(hass, freezer)
    with patch(PUBLISH, AsyncMock()) as publish:
        async_dispatcher_send(hass, "mqtt_connection_state", False)
        await hass.async_block_till_done()
        assert publish.await_count == 0
        async_dispatcher_send(hass, "mqtt_connection_state", True)
        await hass.async_block_till_done()
    assert publish.await_args.args[1] == "hestia/scheduler/state"
    assert publish.await_args.kwargs["retain"] is True


class TestWithoutMqtt:
    @pytest.fixture
    def mqtt(self):
        """Not set up."""

    async def test_everything_but_notifications_works(self, hass, freezer):
        thermostat = await bell_zone(hass, freezer)
        [entry] = hass.config_entries.async_entries(DOMAIN)
        assert entry.state is ConfigEntryState.LOADED
        for hours in (8.75, 9, 17):
            await step(hass, freezer, hours)
        assert thermostat.calls == ["away", "home"]
        await hass.services.async_call(
            DOMAIN, "set_holiday", {"until_text": "3d"}, blocking=True
        )
        await hass.async_block_till_done()
        assert thermostat.calls[-1] == "away"

    async def test_mqtt_is_used_once_it_is_added(
        self, hass, freezer, mqtt_client_mock, mock_hass_config
    ):
        await bell_zone(hass, freezer)
        issue = mqtt_issue(hass)
        assert issue.translation_placeholders == {"zones": "T"}

        await add_mqtt(hass)
        assert mqtt_issue(hass) is None
        async_fire_mqtt_message(hass, "hestia/holiday_mode", '{"text": "3d"}')
        await hass.async_block_till_done()
        assert hass.states.get("sensor.hestia_t_schedule").state == "away"

    async def test_mqtt_reload_and_removal(
        self, hass, freezer, mqtt_client_mock, mock_hass_config
    ):
        entry = await add_mqtt(hass)
        await bell_zone(hass, freezer)
        handler = hass.data[DOMAIN].mqtt
        assert len(handler._subscriptions) == 3

        with patch.object(
            handler, "_holiday_callback", AsyncMock(return_value=None)
        ) as request:
            for expected in (1, 2, 3):
                async_fire_mqtt_message(hass, "hestia/holiday_mode", '{"text": "3d"}')
                await hass.async_block_till_done()
                assert request.await_count == expected  # subscribed exactly once
                assert await hass.config_entries.async_reload(entry.entry_id)
                await hass.async_block_till_done()

        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert handler._subscriptions == {}
        assert mqtt_issue(hass)

    async def test_issue_only_while_a_bell_needs_mqtt(self, hass, freezer):
        await bell_zone(hass, freezer)
        assert mqtt_issue(hass)
        for service in ("disable_zone", "enable_zone"):
            await hass.services.async_call(DOMAIN, service, {"zone_id": "t"}, blocking=True)
            assert bool(mqtt_issue(hass)) is (service == "enable_zone")
        for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
            await hass.services.async_call(DOMAIN, "set_zone_schedule", {
                "zone_id": "t", "day": day, "slots": [{"time": "07:00", "preset": "home"}],
            }, blocking=True)
        assert mqtt_issue(hass) is None

    async def test_config_flow_warns_before_the_first_zone_only(self, hass):
        hass.states.async_set("climate.t", "heat", {})

        async def start():
            return await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})

        async def add(flow, zone_id):
            return await hass.config_entries.flow.async_configure(flow["flow_id"], {
                "name": zone_id, "zone_id": zone_id, "climate_entity": "climate.t",
                "base_heat_rate": 1.0,
            })

        flow = await start()
        assert (flow["type"], flow["step_id"]) == (FlowResultType.FORM, "no_mqtt")
        flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
        assert flow["step_id"] == "user"
        assert (await add(flow, "a"))["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()

        flow = await start()
        assert flow["step_id"] == "user"
        assert (await add(flow, "b"))["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()


async def test_config_flow_with_mqtt_starts_with_the_zone(hass):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert flow["step_id"] == "user"
