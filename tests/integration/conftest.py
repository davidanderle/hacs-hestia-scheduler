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
from homeassistant.setup import async_setup_component  # noqa: E402

DOMAIN = "hestia_scheduler"
STORAGE_KEY = "hestia_scheduler.storage"


@pytest.fixture(autouse=True)
async def environment(hass, enable_custom_integrations, mqtt_mock):
    """MQTT, London time and recorded climate service calls."""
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
