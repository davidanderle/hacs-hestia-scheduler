"""Fixtures for tests that run in a real Home Assistant.

    pip install pytest-homeassistant-custom-component paho-mqtt
    python -m pytest tests/integration
"""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[2]))

# Import ours before the test plugin puts its own custom_components on the path.
import custom_components  # noqa: E402, F401
from homeassistant.components.climate import (  # noqa: E402
    ClimateEntity,
    ClimateEntityFeature as Feature,
)
from homeassistant.setup import async_setup_component  # noqa: E402

from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
    setup_test_component_platform,
)

DOMAIN = "hestia_scheduler"
STORAGE_KEY = "hestia_scheduler.storage"


@pytest.fixture
def mqtt(mqtt_mock):
    """MQTT is set up; override this for tests without it."""


@pytest.fixture(autouse=True)
async def environment(hass, enable_custom_integrations, mqtt):
    """London time, and MQTT unless the test does without."""
    await hass.config.async_set_time_zone("Europe/London")
    assert await async_setup_component(hass, "http", {})
    yield
    # Unload every zone, so that the plugin's lingering-timer check catches any
    # timer this integration leaks.  The mocked MQTT client leaves its own.
    for entry in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    for handle in hass.loop._scheduled:
        if "components/mqtt/" in repr(handle):
            handle.cancel()


@pytest.fixture
def climate_calls(hass):
    """Two thermostats that follow the presets they are set to."""
    temps = {"home": 20.0, "away": 12.0, "eco": 9.0, "sleep": 18.0}
    calls = []

    def set_state(entity_id, preset, room):
        hass.states.async_set(entity_id, "heat", {
            "current_temperature": room,
            "preset_modes": ["none", *temps],
            "preset_mode": preset,
            "temperature": temps[preset],
            **{f"{name}_temp": temp for name, temp in temps.items()},
        })

    async def set_preset_mode(call):
        entity_id = call.data["entity_id"]
        entity_id = entity_id[0] if isinstance(entity_id, list) else entity_id
        calls.append((entity_id, call.data["preset_mode"]))
        room = hass.states.get(entity_id).attributes["current_temperature"]
        set_state(entity_id, call.data["preset_mode"], room)

    for name in ("bedroom", "study"):
        set_state(f"climate.{name}", "eco", 18.0)
    hass.states.async_set("sensor.outside", "10")
    hass.services.async_register("climate", "set_preset_mode", set_preset_mode)
    return calls


# Home Assistant 2026.11 renamed the temperature properties.
NATIVE = "native_" if hasattr(ClimateEntity, "native_current_temperature") else ""


class Thermostat(ClimateEntity):
    """A thermostat that does what it is told, and can be made to fail."""

    _attr_should_poll = False
    _attr_min_temp = 7
    _attr_max_temp = 35

    def __init__(
        self, name="t", *, mode="heat", modes=("off", "heat", "cool", "heat_cool"),
        presets=None, ranged=False, single=True, room=18.0,
    ):
        self._attr_name = self._attr_unique_id = name
        self._attr_hvac_mode = mode
        self._attr_hvac_modes = list(modes)
        self.set(temperature_unit="°C", current_temperature=room)
        self._attr_supported_features = Feature(0)
        if single:
            self._attr_supported_features |= Feature.TARGET_TEMPERATURE
        if ranged:
            self._attr_supported_features |= Feature.TARGET_TEMPERATURE_RANGE
            self.set(target_temperature_low=18, target_temperature_high=24)
        if presets:
            self._attr_supported_features |= Feature.PRESET_MODE
            self._attr_preset_modes = ["none", *presets]
            self._attr_preset_mode = "none"
        self.calls = []
        self.error = None

    def set(self, **temperatures):
        for name, value in temperatures.items():
            setattr(self, f"_attr_{NATIVE}{name}", value)

    def _take(self, value):
        if self.error:
            raise self.error
        self.calls.append(value)

    async def async_set_temperature(self, **data):
        if "temperature" in data:
            self._take(data["temperature"])
            self.set(target_temperature=data["temperature"])
        else:
            self._take((data["target_temp_low"], data["target_temp_high"]))
            self.set(
                target_temperature_low=data["target_temp_low"],
                target_temperature_high=data["target_temp_high"],
            )
        self.async_write_ha_state()

    async def async_set_preset_mode(self, preset_mode):
        self._take(preset_mode)
        self._attr_preset_mode = preset_mode
        self.async_write_ha_state()

    def report(self, *, room=None, mode=None, available=None):
        if room is not None:
            self.set(current_temperature=room)
        if mode is not None:
            self._attr_hvac_mode = mode
        if available is not None:
            self._attr_available = available
        self.async_write_ha_state()


async def add_thermostats(hass, *entities):
    setup_test_component_platform(hass, "climate", entities)
    assert await async_setup_component(hass, "climate", {"climate": {"platform": "test"}})
    await hass.async_block_till_done()


async def schedule_zone(hass, slots, zone_id="t", **data):
    """Add a zone for climate.<zone_id> with the same slots every day."""
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=zone_id, title=zone_id.upper(),
        data={
            "zone_id": zone_id, "climate_entity": f"climate.{zone_id}",
            "base_heat_rate": 1.0, **data,
        },
    )
    entry.add_to_hass(hass)
    if zone_id not in hass.data.get(DOMAIN, _NO_HUB).coordinators:
        await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
        await hass.services.async_call(DOMAIN, "set_zone_schedule", {
            "zone_id": zone_id, "day": day, "slots": slots,
        }, blocking=True)
    await hass.async_block_till_done()
    return entry


class _NO_HUB:
    coordinators = ()


async def advance(hass, freezer, to):
    freezer.move_to(to)
    async_fire_time_changed(hass, to)
    await hass.async_block_till_done()
