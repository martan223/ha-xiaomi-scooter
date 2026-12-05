"""Xiaomi Mi Electric Scooter (M365 / Pro) over Bluetooth LE."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, SERVICE_READ_REGISTERS
from .coordinator import ScooterConfigEntry, ScooterCoordinator
from .protocol import Target

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.LOCK,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _register(value: Any) -> int:
    """Accept 176, '176' or '0xB0'."""
    try:
        number = int(value, 0) if isinstance(value, str) else int(value)
    except (TypeError, ValueError) as err:
        raise vol.Invalid("register must be a number, e.g. 0xB0") from err
    if not 0 <= number <= 0xFF:
        raise vol.Invalid("register must be 0x00-0xFF")
    return number


READ_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("target", default="esc"): vol.In(["esc", "bms", "ble"]),
        vol.Required("register"): _register,
        vol.Optional("length", default=2): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=64)
        ),
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the read_registers action."""

    async def _read_registers(call: ServiceCall) -> ServiceResponse:
        entry = hass.config_entries.async_get_entry(call.data["config_entry_id"])
        if (
            entry is None
            or entry.domain != DOMAIN
            or entry.state is not ConfigEntryState.LOADED
        ):
            raise ServiceValidationError("Unknown or not loaded scooter entry")
        coordinator: ScooterCoordinator = entry.runtime_data
        register: int = call.data["register"]
        payload = await coordinator.async_read_raw(
            Target[call.data["target"].upper()], register, call.data["length"]
        )
        words = {
            f"0x{register + i // 2:02X}": int.from_bytes(payload[i : i + 2], "little")
            for i in range(0, len(payload) - 1, 2)
        }
        return {
            "hex": payload.hex(" "),
            "words": words,
            "ascii": payload.decode("ascii", "replace"),
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_READ_REGISTERS,
        _read_registers,
        schema=READ_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ScooterConfigEntry) -> bool:
    """Set up a scooter."""
    coordinator = ScooterCoordinator(hass, entry)
    entry.runtime_data = coordinator
    entry.async_on_unload(coordinator.async_start())
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    # Don't block startup - the scooter is usually switched off.
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), "xiaomi_scooter_initial_refresh"
    )
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ScooterConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ScooterConfigEntry) -> bool:
    """Unload."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_disconnect()
    return unloaded
