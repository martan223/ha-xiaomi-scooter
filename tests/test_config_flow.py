"""Config flow tests."""

from __future__ import annotations

import time
from unittest.mock import patch

from bleak.backends.device import BLEDevice
from habluetooth.models import BluetoothServiceInfoBleak
import pytest

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.xiaomi_scooter.const import CONF_TOKEN, CONF_TRANSPORT, DOMAIN

from .fake_scooter import FakeScooter, make_connect_fn

ADDRESS = "AA:BB:CC:DD:EE:FF"
DEVICE = BLEDevice(ADDRESS, "MIScooter1234", None)
INFO = BluetoothServiceInfoBleak(
    name="MIScooter1234",
    address=ADDRESS,
    rssi=-60,
    manufacturer_data={0x424E: bytes.fromhex("2201000000dc")},
    service_data={},
    service_uuids=["6e400001-b5a3-f393-e0a9-e50e24dcca9e"],
    source="local",
    device=DEVICE,
    advertisement=None,
    connectable=True,
    time=time.monotonic(),
    tx_power=None,
)


@pytest.fixture
def ble():
    """Patch bluetooth lookups used by the flow."""
    with (
        patch(
            "custom_components.xiaomi_scooter.config_flow.async_discovered_service_info",
            return_value=[INFO],
        ),
        patch(
            "custom_components.xiaomi_scooter.config_flow.async_ble_device_from_address",
            return_value=DEVICE,
        ),
        patch("custom_components.xiaomi_scooter.async_setup_entry", return_value=True),
        patch("custom_components.xiaomi_scooter.async_unload_entry", return_value=True),
    ):
        yield


def _use(scooter: FakeScooter):
    return patch(
        "custom_components.xiaomi_scooter.client._default_connect",
        make_connect_fn(scooter),
    )


async def test_user_flow_plain(hass: HomeAssistant, ble) -> None:
    scooter = FakeScooter(transport="plain")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    with _use(scooter):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"address": ADDRESS}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "MIScooter1234"
    assert result["data"] == {"address": ADDRESS, CONF_TRANSPORT: "plain"}


async def test_user_flow_cannot_connect(hass: HomeAssistant, ble) -> None:
    scooter = FakeScooter(transport="plain")
    scooter.silent = True
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with _use(scooter):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"address": ADDRESS}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "detect_failed"}
    assert "ScooterTimeout" in result["description_placeholders"]["error"]


async def test_bluetooth_miauth_register(hass: HomeAssistant, ble) -> None:
    scooter = FakeScooter(transport="miauth")
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=INFO
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "bluetooth_confirm"
    with _use(scooter):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.MENU
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "register"}
        )
        assert result["step_id"] == "register"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TRANSPORT] == "miauth"
    assert bytes.fromhex(result["data"][CONF_TOKEN]) == scooter.token


async def test_bluetooth_miauth_token(hass: HomeAssistant, ble) -> None:
    token = bytes(range(12))
    scooter = FakeScooter(transport="miauth", token=token)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_BLUETOOTH}, data=INFO
    )
    with _use(scooter):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "token"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_TOKEN: "abc"}
        )
        assert result["errors"] == {CONF_TOKEN: "invalid_token_format"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_TOKEN: "ff" * 12}
        )
        assert result["errors"] == {"base": "invalid_auth"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_TOKEN: token.hex(":").upper()}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_TOKEN] == token.hex()
