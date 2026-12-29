"""Config entries, migration, services, card API and time-driven behaviour."""
from datetime import datetime, timedelta, timezone

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
    async_fire_time_changed,
)

from conftest import DOMAIN, STORAGE_KEY

SUFFIXES = ("schedule", "preheat", "next_preheat", "base_heat_rate", "loss_factor")
MONDAY = datetime(2026, 11, 23, tzinfo=timezone.utc)
DAY = [
    {"time": "07:00", "preset": "home"},
    {"time": "09:00", "preset": "eco"},
    {"time": "17:00", "preset": "home"},
    {"time": "22:00", "preset": "sleep"},
]
WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@pytest.fixture(autouse=True)
def _thermostats(climate_calls):
    """Every test has thermostats."""


def legacy_zone(zone_id, name, **extra):
    """A zone as stored up to v3.0.0."""
    return {
        "zone_id": zone_id,
        "name": name,
        "climate_entity": f"climate.{zone_id}",
        "enabled": True,
        "days": {day: [dict(slot) for slot in DAY] for day in WEEK},
        "thermal": {
            "base_heat_rate": 0.8,
            "loss_factor": 0.04,
            "ref_outside_temp": 10.0,
            "outside_temp_entity": "sensor.outside",
            "history": [{
                "timestamp": "2026-11-20T17:00:00+00:00", "start_temp": 18.0,
                "target_temp": 20.0, "outside_temp": 8.0, "minutes_to_reach": 150.0,
                "completed": True,
            }],
            "preset_temperatures": {"home": 20.0},
        },
        **extra,
    }


def legacy_entry(hass, *zones):
    """The single version 1 entry, with its devices and entities."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=1, title="Hestia Scheduler",
        data={"zones": [
            {k: z[k] for k in ("zone_id", "name", "climate_entity")}
            | {"outside_temp_entity": "sensor.outside", "base_heat_rate": 0.5}
            for z in zones
        ]},
    )
    entry.add_to_hass(hass)
    for zone in zones:
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, zone["zone_id"])},
        )
        for suffix in SUFFIXES:
            er.async_get(hass).async_get_or_create(
                "sensor", DOMAIN, f"{DOMAIN}_{zone['zone_id']}_{suffix}",
                config_entry=entry, device_id=device.id,
                suggested_object_id=f"my_{zone['zone_id']}_{suffix}",
            )
    return entry


def store_data(hass_storage, *zones, **extra):
    hass_storage[STORAGE_KEY] = {
        "version": 1, "minor_version": 1, "key": STORAGE_KEY,
        "data": {"zones": list(zones), **extra},
    }


async def add_zone(hass, zone_id="bedroom", name="Bedroom", days=WEEK, **extra):
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=zone_id, title=name,
        data={"zone_id": zone_id, "climate_entity": f"climate.{zone_id}", **extra},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for day in days:
        await call(hass, "set_zone_schedule", zone_id=zone_id, day=day, slots=DAY)
    return entry


async def call(hass, service, **data):
    await hass.services.async_call(DOMAIN, service, data, blocking=True)
    await hass.async_block_till_done()


async def advance(hass, freezer, to):
    freezer.move_to(to)
    async_fire_time_changed(hass, to)
    await hass.async_block_till_done()


async def ws(client, type_, **data):
    await client.send_json_auto_id({"type": f"{DOMAIN}/{type_}", **data})
    while True:
        msg = await client.receive_json()
        if msg["type"] == "result":
            return msg


def device_owners(hass, zone_id):
    """The config entries that a zone's device belongs to."""
    return [
        entry.entry_id for entry in hass.config_entries.async_entries(DOMAIN)
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), entry.entry_id
        )
        if (DOMAIN, zone_id) in device.identifiers
    ]


def store_of(hass):
    return hass.data[DOMAIN].store


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


async def test_v1_entry_is_split_into_one_entry_per_zone(hass, hass_storage):
    zones = legacy_zone("bedroom", "Bedroom"), legacy_zone("study", "Study", enabled=False)
    store_data(hass_storage, *zones)
    old = legacy_entry(hass, *zones)
    before = {
        e.unique_id: e.entity_id for e in er.async_get(hass).entities.values()
        if e.platform == DOMAIN
    }

    assert await hass.config_entries.async_setup(old.entry_id)
    await hass.async_block_till_done()

    entries = {e.unique_id: e for e in hass.config_entries.async_entries(DOMAIN)}
    assert set(entries) == {"bedroom", "study"}
    assert entries["bedroom"].entry_id == old.entry_id
    for zone_id, entry in entries.items():
        assert entry.state is ConfigEntryState.LOADED
        assert (entry.version, entry.title) == (2, zone_id.title())
        assert entry.data == {
            "zone_id": zone_id, "climate_entity": f"climate.{zone_id}",
            "outside_temp_entity": "sensor.outside",
        }
        # Each device belongs to its own entry only, with all its entities.
        assert device_owners(hass, zone_id) == [entry.entry_id]
        assert {
            e.unique_id for e in er.async_entries_for_config_entry(
                er.async_get(hass), entry.entry_id
            )
        } == {f"{DOMAIN}_{zone_id}_{s}" for s in SUFFIXES}

    after = {
        e.unique_id: e.entity_id for e in er.async_get(hass).entities.values()
        if e.platform == DOMAIN
    }
    assert after == before
    assert hass.states.get("sensor.my_study_schedule").state == "disabled"

    study = store_of(hass).zones["study"]
    assert [s.time for s in study.days["mon"]] == ["07:00", "09:00", "17:00", "22:00"]
    assert (study.thermal.base_heat_rate, len(study.thermal.history)) == (0.8, 1)
    assert study.enabled is False
    # Names and entities are no longer duplicated in .storage.
    await store_of(hass).async_save()
    for zone in hass_storage[STORAGE_KEY]["data"]["zones"]:
        assert not {"name", "climate_entity"} & set(zone)
        assert "outside_temp_entity" not in zone["thermal"]


async def test_migration_takes_zones_missing_from_storage_from_the_entry(hass, hass_storage):
    old = legacy_entry(hass, legacy_zone("bedroom", "Bedroom"), legacy_zone("study", "Study"))
    assert await hass.config_entries.async_setup(old.entry_id)
    await hass.async_block_till_done()
    assert set(hass.data[DOMAIN].coordinators) == {"bedroom", "study"}
    assert store_of(hass).zones["study"].thermal.base_heat_rate == 0.5


async def test_interrupted_migration_resumes(hass, hass_storage):
    """Home Assistant stopped after the first entry was converted."""
    study = legacy_zone("study", "Study")
    store_data(hass_storage, study)
    await add_zone(hass, days=())
    entries = {e.unique_id: e.title for e in hass.config_entries.async_entries(DOMAIN)}
    assert entries == {"bedroom": "Bedroom", "study": "Study"}
    assert store_of(hass).legacy_zones == {}


async def test_v1_entry_without_zones_is_removed(hass):
    old = legacy_entry(hass)
    await hass.config_entries.async_setup(old.entry_id)
    await hass.async_block_till_done()
    assert hass.config_entries.async_entries(DOMAIN) == []


# ---------------------------------------------------------------------------
# Config entries
# ---------------------------------------------------------------------------


async def test_add_zone_through_the_ui(hass):
    async def submit(**data):
        flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        assert flow["type"] is FlowResultType.FORM
        return await hass.config_entries.flow.async_configure(flow["flow_id"], {
            "name": "Bedroom", "climate_entity": "climate.bedroom",
            "base_heat_rate": 1.0, **data,
        })

    result = await submit(zone_id="My Bedroom")
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "my_bedroom"
    zone = store_of(hass).zones["my_bedroom"]
    assert (zone.name, zone.outside_temp_entity) == ("Bedroom", None)
    assert zone.thermal.base_heat_rate == 1.0
    assert hass.states.get("sensor.hestia_bedroom_next_pre_heat")

    assert (await submit(zone_id="my_bedroom"))["errors"] == {"zone_id": "zone_id_exists"}
    assert (await submit(zone_id="a/b"))["errors"] == {"zone_id": "invalid_zone_id"}


async def test_options_change_entities_and_can_clear_the_outside_sensor(hass):
    entry = await add_zone(hass, outside_temp_entity="sensor.outside")
    assert store_of(hass).zones["bedroom"].outside_temp_entity == "sensor.outside"

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {"climate_entity": "climate.study"}
    )
    await hass.async_block_till_done()

    zone = store_of(hass).zones["bedroom"]
    assert (zone.climate_entity, zone.outside_temp_entity) == ("climate.study", None)
    assert len(zone.days["mon"]) == 4


async def test_renaming_the_entry_renames_the_zone(hass):
    entry = await add_zone(hass)
    hass.config_entries.async_update_entry(entry, title="Main bedroom")
    await hass.async_block_till_done()
    assert store_of(hass).zones["bedroom"].name == "Main bedroom"
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.name == "Hestia Main bedroom"


async def test_rename_zone_service_keeps_schedule_and_entities(hass):
    entry = await add_zone(hass)
    await add_zone(hass, "study", "Study")
    ids = {
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }
    with pytest.raises(ServiceValidationError, match="already exists"):
        await call(hass, "rename_zone", zone_id="bedroom", new_zone_id="study")

    await call(hass, "rename_zone", zone_id="bedroom", new_zone_id="1")

    assert (entry.unique_id, entry.data["zone_id"], entry.state) == (
        "1", "1", ConfigEntryState.LOADED,
    )
    assert len(store_of(hass).zones["1"].days["mon"]) == 4
    assert list(hass.data[DOMAIN].coordinators) == ["study", "1"]
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert {e.entity_id for e in entities} == ids
    assert {e.unique_id for e in entities} == {f"{DOMAIN}_1_{s}" for s in SUFFIXES}


async def test_removing_a_zone_deletes_only_its_data(hass, hass_storage):
    first = await add_zone(hass)
    second = await add_zone(hass, "study", "Study")
    await hass.config_entries.async_remove(first.entry_id)
    await hass.async_block_till_done()
    assert list(store_of(hass).zones) == ["study"]
    assert hass.states.get("sensor.hestia_study_schedule").state != "unavailable"

    await hass.config_entries.async_remove(second.entry_id)
    await hass.async_block_till_done()
    assert STORAGE_KEY not in hass_storage

    # The integration can be used again without a restart.
    await add_zone(hass)
    assert hass.states.get("sensor.hestia_bedroom_schedule").state in ("home", "eco", "sleep")


async def test_reloading_the_only_zone_restores_mqtt_and_scheduling(hass, mqtt_mock):
    entry = await add_zone(hass)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, "hestia/holiday_mode", '{"text": "3d", "request_id": "x"}')
    await hass.async_block_till_done()
    assert store_of(hass).holiday is not None
    assert hass.states.get("sensor.hestia_bedroom_schedule").state == "away"


# ---------------------------------------------------------------------------
# Card API and sensors
# ---------------------------------------------------------------------------


async def test_card_api(hass, hass_ws_client):
    await add_zone(hass)
    await add_zone(hass, "study", "Study")
    client = await hass_ws_client(hass)

    zones = (await ws(client, "zones"))["result"]
    assert [z["name"] for z in zones] == ["Bedroom", "Study"]
    assert zones[0]["preset_modes"] == ["home", "away", "eco", "sleep"]
    assert zones[0]["preset_temperatures"]["home"] == 20.0

    error = await ws(
        client, "update_schedule", zone_id="study", day="mon",
        slots=[{"time": "07:00", "preset": "boost"}],
    )
    assert "'boost' is not supported" in error["error"]["message"]
    error = await ws(client, "enable_zone", zone_id="nope", enabled=True)
    assert error["error"]["code"] == "zone_not_found"
    assert not (await ws(client, "create_zone"))["success"]

    await ws(client, "subscribe")
    result = await ws(client, "enable_zone", zone_id="study", enabled=False)
    assert result["result"]["enabled"] is False
    assert hass.states.get("sensor.hestia_study_schedule").state == "disabled"
    result = await ws(client, "enable_zone", zone_id="study", enabled=True)
    assert result["result"]["enabled"] is True
    assert hass.states.get("sensor.hestia_study_schedule").state != "disabled"


async def test_temperature_updates_reach_sensors_but_not_the_card(hass, freezer):
    freezer.move_to(MONDAY + timedelta(hours=10))
    await add_zone(hass, outside_temp_entity="sensor.outside")
    signals = []
    async_dispatcher_connect(hass, f"{DOMAIN}_zones_updated", signals.append)

    hass.states.async_set("sensor.outside", "10.04")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.outside", "10.2")
    await hass.async_block_till_done()

    state = hass.states.get("sensor.hestia_bedroom_pre_heat")
    assert state.attributes["outside_temp"] == 10.2
    assert state.state == "scheduled"
    assert "preheat_markers" not in state.attributes
    assert signals == []


async def test_thermal_services_update_the_sensors(hass):
    await add_zone(hass)
    await call(hass, "set_thermal_parameters", zone_id="bedroom", base_heat_rate=0.8)
    assert hass.states.get("sensor.hestia_bedroom_base_heat_rate").state == "0.8"
    assert hass.states.get("sensor.hestia_bedroom_loss_factor").state == "0.03"
    await call(hass, "reset_thermal_parameters", zone_id="bedroom")
    assert hass.states.get("sensor.hestia_bedroom_base_heat_rate").state == "0.5"


# ---------------------------------------------------------------------------
# Time-driven behaviour
# ---------------------------------------------------------------------------


async def test_a_day_of_slots_with_preheat(hass, freezer, climate_calls):
    freezer.move_to(MONDAY + timedelta(hours=8))
    await add_zone(hass, base_heat_rate=1.0)
    climate_calls.clear()
    await advance(hass, freezer, MONDAY + timedelta(hours=9))
    assert climate_calls == [("climate.bedroom", "eco")]

    # 18 → 20 °C at 1 °C/h with the 10 % margin: starts 132 min before 17:00.
    start = MONDAY + timedelta(hours=14, minutes=48)
    assert hass.states.get(
        "sensor.hestia_bedroom_next_pre_heat"
    ).state == start.isoformat()
    await advance(hass, freezer, start)
    assert climate_calls[-1] == ("climate.bedroom", "home")
    assert hass.states.get("sensor.hestia_bedroom_pre_heat").state == "preheating"
    assert hass.states.get("sensor.hestia_bedroom_schedule").state == "eco"

    # The room gets there at 16:48; the sample is learned and the target held.
    freezer.move_to(MONDAY + timedelta(hours=16, minutes=48))
    attrs = dict(hass.states.get("climate.bedroom").attributes)
    hass.states.async_set("climate.bedroom", "heat", attrs | {"current_temperature": 20.0})
    await hass.async_block_till_done()
    history = store_of(hass).zones["bedroom"].thermal.history
    assert (len(history), history[0].minutes_to_reach) == (1, 120.0)
    await advance(hass, freezer, MONDAY + timedelta(hours=17))
    assert hass.states.get("sensor.hestia_bedroom_schedule").state == "home"


async def test_preheat_bands_disappear_during_a_week_of_holiday(
    hass, freezer, hass_ws_client
):
    freezer.move_to(MONDAY + timedelta(hours=8))
    await add_zone(hass, base_heat_rate=1.0)
    await advance(hass, freezer, MONDAY + timedelta(hours=9))
    await advance(hass, freezer, MONDAY + timedelta(hours=14, minutes=48))
    markers = store_of(hass).zones["bedroom"].preheat_markers
    assert list(markers["mon"]) == ["17:00"]
    await call(
        hass, "set_holiday", until=(MONDAY + timedelta(days=14)).isoformat()
    )
    freezer.move_to(MONDAY + timedelta(hours=15))

    signals = []
    async_dispatcher_connect(hass, f"{DOMAIN}_zones_updated", signals.append)
    # Still shown a day short of the week, gone once Monday 14:48 is back.
    await advance(hass, freezer, MONDAY + timedelta(days=6, hours=14, minutes=50))
    assert "mon" in store_of(hass).zones["bedroom"].preheat_markers
    assert signals == []
    await advance(hass, freezer, MONDAY + timedelta(days=7, hours=14, minutes=55))
    assert store_of(hass).zones["bedroom"].preheat_markers == {}
    assert signals == ["bedroom"]


async def test_expired_bands_are_dropped_at_startup(hass, hass_storage, freezer):
    freezer.move_to(MONDAY + timedelta(days=9))
    zone = legacy_zone("bedroom", "Bedroom", preheat_markers={
        "mon": {"17:00": {"start_time": (MONDAY + timedelta(hours=15)).isoformat(),
                          "target_slot_time": "17:00"}},
        "wed": {"07:00": {"start_time": (MONDAY + timedelta(days=2, hours=5)).isoformat(),
                          "target_slot_time": "07:00"}},
    }, slot_overrides={"mon:09:00": {"at": (MONDAY + timedelta(hours=9)).isoformat()}})
    store_data(hass_storage, zone)
    await add_zone(hass, days=())
    stored = store_of(hass).zones["bedroom"]
    assert set(stored.preheat_markers) == {"wed"}
    assert stored.slot_overrides == {}


@pytest.mark.parametrize(
    ("shutdown", "holiday_until", "expected"),
    [
        (timedelta(hours=16), None, ["home"]),          # 17:00 was missed
        (timedelta(hours=17, minutes=30), None, []),    # nothing was missed
        # Holiday mode ended while down: leave its target even though the
        # 17:00 slot had already begun at shutdown.
        (timedelta(hours=17, minutes=30), timedelta(hours=17, minutes=45), ["home"]),
    ],
)
async def test_restart_recovery_waits_until_home_assistant_has_started(
    hass, hass_storage, freezer, climate_calls, shutdown, holiday_until, expected
):
    freezer.move_to(MONDAY + timedelta(hours=18))
    extra = {"shutdown_time": (MONDAY + shutdown).isoformat()}
    if holiday_until:
        extra["holiday"] = {
            "until": (MONDAY + holiday_until).isoformat(),
            "set_at": (MONDAY - timedelta(days=5)).isoformat(), "source": "card",
        }
    zones = legacy_zone("bedroom", "Bedroom"), legacy_zone("study", "Study")
    store_data(hass_storage, *zones, **extra)
    old = legacy_entry(hass, *zones)
    hass.set_state(CoreState.starting)
    assert await hass.config_entries.async_setup(old.entry_id)
    await hass.async_block_till_done()
    assert climate_calls == []

    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    applied = [c for c in climate_calls if c[1] != "sleep"]
    assert sorted(applied) == sorted(
        (f"climate.{zone}", preset) for zone in ("bedroom", "study") for preset in expected
    )
    assert hass.states.get("sensor.my_bedroom_schedule").state == "home"
