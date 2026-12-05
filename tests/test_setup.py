"""Setup with the scooter switched off + options flow."""

from __future__ import annotations

from unittest.mock import patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant

from custom_components.xiaomi_scooter.const import DOMAIN

ADDRESS = "AA:BB:CC:DD:EE:FF"


async def test_setup_offline_and_options(hass: HomeAssistant, mock_bluetooth) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data={"address": ADDRESS, "transport": "plain"}, title="MIScooter1234"
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "homeassistant.components.bluetooth.async_ble_device_from_address",
            return_value=None,
        ),
        patch(
            "homeassistant.components.bluetooth.async_register_callback",
            return_value=lambda: None,
        ),
        patch(
            "homeassistant.components.bluetooth.async_track_unavailable",
            return_value=lambda: None,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        state = hass.states.get("sensor.miscooter1234_energy_charged")
        assert state is not None
        assert state.state == "unavailable"  # nothing known yet
        assert hass.states.get("sensor.miscooter1234_lowest_cell_number") is not None

        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] == "form"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"scan_interval": 5, "energy_reset": "session"}
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.runtime_data.energy_reset == "session"
        assert await hass.config_entries.async_unload(entry.entry_id)
