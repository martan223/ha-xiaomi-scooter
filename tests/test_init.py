"""Setup, polling, entities, controls, reauth, diagnostics."""

from __future__ import annotations

from unittest.mock import patch

from bleak.backends.device import BLEDevice
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant

from custom_components.xiaomi_scooter.const import CONF_TOKEN, CONF_TRANSPORT, DOMAIN
from custom_components.xiaomi_scooter.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .fake_scooter import FakeBleakClient, FakeScooter, make_connect_fn

ADDRESS = "AA:BB:CC:DD:EE:FF"
DEVICE = BLEDevice(ADDRESS, "MIScooter1234", None)
TOKEN = bytes(range(12))


@pytest.fixture
def ble(mock_bluetooth):
    """Make the scooter 'visible' and mute the bluetooth callbacks."""
    with (
        patch(
            "homeassistant.components.bluetooth.async_ble_device_from_address",
            return_value=DEVICE,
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
        yield


async def _setup(hass: HomeAssistant, scooter: FakeScooter, clients, **data):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="MIScooter1234",
        unique_id=ADDRESS,
        data={"address": ADDRESS, **data},
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.xiaomi_scooter.client._default_connect",
        make_connect_fn(scooter, clients),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state.state


async def test_miauth_setup_poll_and_controls(hass: HomeAssistant, ble) -> None:
    scooter = FakeScooter(transport="miauth", token=TOKEN)
    clients: list[FakeBleakClient] = []
    entry = await _setup(
        hass, scooter, clients, **{CONF_TRANSPORT: "miauth", CONF_TOKEN: TOKEN.hex()}
    )
    assert entry.state is ConfigEntryState.LOADED
    coordinator = entry.runtime_data
    assert coordinator.connected

    assert _state(hass, "sensor.miscooter1234_speed") == "18.5"
    assert _state(hass, "sensor.miscooter1234_odometer") == "1234.567"
    assert _state(hass, "sensor.miscooter1234_battery_voltage") == "41.05"
    assert _state(hass, "sensor.miscooter1234_battery_current") == "-1.5"
    assert _state(hass, "sensor.miscooter1234_charging_power") == "61.6"
    assert _state(hass, "sensor.miscooter1234_battery") == "61"
    assert _state(hass, "sensor.miscooter1234_charge_cycles") == "42"
    assert _state(hass, "sensor.miscooter1234_cell_1") == "4.1"
    assert _state(hass, "sensor.miscooter1234_cell_voltage_spread") == "9"
    assert _state(hass, "sensor.miscooter1234_lowest_cell_number") == "1"
    assert _state(hass, "sensor.miscooter1234_battery_manufacture_date") == "2017-05-02"
    assert _state(hass, "sensor.miscooter1234_time_to_full") == "131"
    assert _state(hass, "binary_sensor.miscooter1234_charging") == "on"
    assert _state(hass, "binary_sensor.miscooter1234_connected_to_ha") == "on"
    assert _state(hass, "lock.miscooter1234_lock") == "unlocked"
    assert _state(hass, "select.miscooter1234_energy_recovery_kers") == "medium"
    assert _state(hass, "switch.miscooter1234_tail_light_always_on") == "on"

    # lock refused while the scooter reports 18.5 km/h
    with pytest.raises(Exception, match="pohybu"):
        await hass.services.async_call(
            "lock", "lock", {"entity_id": "lock.miscooter1234_lock"}, blocking=True
        )
    scooter.esc[0xB5 * 2 : 0xB5 * 2 + 2] = b"\x00\x00"
    await coordinator.async_refresh()
    await hass.services.async_call(
        "lock", "lock", {"entity_id": "lock.miscooter1234_lock"}, blocking=True
    )
    await hass.async_block_till_done()
    assert (0x20, 0x70, b"\x01\x00") in scooter.writes
    await coordinator.async_refresh()
    assert _state(hass, "lock.miscooter1234_lock") == "locked"

    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.miscooter1234_energy_recovery_kers", "option": "strong"},
        blocking=True,
    )
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": "switch.miscooter1234_cruise_control"},
        blocking=True,
    )
    assert (0x20, 0x7B, b"\x02\x00") in scooter.writes
    assert (0x20, 0x7C, b"\x01\x00") in scooter.writes

    resp = await hass.services.async_call(
        DOMAIN,
        "read_registers",
        {"config_entry_id": entry.entry_id, "target": "esc", "register": "0x1A"},
        blocking=True,
        return_response=True,
    )
    assert resp == {"hex": "55 01", "words": {"0x1A": 0x0155}, "ascii": "U\x01"}

    # scooter switched off -> live values unavailable, sticky ones stay
    clients[-1].drop()
    await hass.async_block_till_done()
    assert not coordinator.connected
    assert _state(hass, "sensor.miscooter1234_speed") == STATE_UNAVAILABLE
    assert _state(hass, "sensor.miscooter1234_odometer") == "1234.567"
    assert _state(hass, "sensor.miscooter1234_battery") == "61"
    assert _state(hass, "binary_sensor.miscooter1234_connected_to_ha") == "off"

    # and it comes back
    with patch(
        "custom_components.xiaomi_scooter.client._default_connect",
        make_connect_fn(scooter, clients),
    ):
        coordinator.reset_backoff()
        await coordinator.async_refresh()
    assert coordinator.connected
    assert _state(hass, "sensor.miscooter1234_speed") == "0.0"

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["entry"]["data"][CONF_TOKEN] == "**REDACTED**"
    assert diag["data"]["esc_serial"] == "16133/00112233"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_energy_integration(hass: HomeAssistant, ble) -> None:
    scooter = FakeScooter(transport="plain")
    with patch(
        "custom_components.xiaomi_scooter.coordinator.monotonic", return_value=1000.0
    ):
        entry = await _setup(hass, scooter, [], **{CONF_TRANSPORT: "plain"})
    coordinator = entry.runtime_data
    with patch(
        "custom_components.xiaomi_scooter.coordinator.monotonic", return_value=1036.0
    ):
        await coordinator.async_refresh()
    # 61.6 W for 36 s = 0.616 Wh
    assert coordinator.data["energy_charged"] == pytest.approx(0.616, abs=0.001)
    assert coordinator.data["energy_discharged"] == 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_firmware_now_needs_miauth_starts_reauth(hass: HomeAssistant, ble) -> None:
    scooter = FakeScooter(transport="miauth")
    entry = await _setup(hass, scooter, [], **{CONF_TRANSPORT: "plain"})
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)
    connections = scooter.connections
    await entry.runtime_data.async_refresh()
    assert scooter.connections == connections  # no retries while waiting
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_and_reauth_with_token(hass: HomeAssistant, ble) -> None:
    scooter = FakeScooter(transport="miauth", token=TOKEN)
    entry = await _setup(hass, scooter, [], **{CONF_TRANSPORT: "plain"})
    with (
        patch(
            "custom_components.xiaomi_scooter.client._default_connect",
            make_connect_fn(scooter),
        ),
        patch(
            "custom_components.xiaomi_scooter.config_flow.async_ble_device_from_address",
            return_value=DEVICE,
        ),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"scan_interval": 10, "energy_reset": "session"}
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done(wait_background_tasks=True)
        flow = next(
            f
            for f in hass.config_entries.flow.async_progress()
            if f["handler"] == DOMAIN and f["context"]["source"] == "reauth"
        )
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
        assert result["type"] == "menu"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "token"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_TOKEN: TOKEN.hex()}
        )
        assert result["type"] == "abort"
        assert result["reason"] == "reauth_successful"
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.data[CONF_TOKEN] == TOKEN.hex()
        assert entry.options["energy_reset"] == "session"
        assert entry.runtime_data.connected
        assert entry.runtime_data.energy_reset == "session"
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_dump_eco_and_balancing(hass: HomeAssistant, ble, tmp_path) -> None:
    scooter = FakeScooter(transport="plain")
    scooter.bms[0x36 * 2] = 0b0100_0001  # balancing cells 1 and 7
    entry = await _setup(hass, scooter, [], **{CONF_TRANSPORT: "plain"})
    coordinator = entry.runtime_data
    await coordinator.async_refresh()

    state = hass.states.get("binary_sensor.miscooter1234_cell_balancing")
    assert state.state == "on"
    assert state.attributes["cells"] == [1, 7]

    assert _state(hass, "switch.miscooter1234_energy_saving_mode_eco") == "off"
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": "switch.miscooter1234_energy_saving_mode_eco"},
        blocking=True,
    )
    assert (0x20, 0x75, b"\x01\x00") in scooter.writes

    with patch.object(hass.config, "config_dir", str(tmp_path)):
        resp = await hass.services.async_call(
            DOMAIN,
            "dump_registers",
            {"config_entry_id": entry.entry_id},
            blocking=True,
            return_response=True,
        )
    assert resp["esc"]["0x1A"] == 0x0155
    assert resp["bms"]["0x34"] == 4105
    assert resp["ble"] == {}  # the fake BLE board does not answer
    assert (tmp_path / "xiaomi_scooter_dumps").is_dir()
    assert resp["file"].endswith(".json")
    assert await hass.config_entries.async_unload(entry.entry_id)
