"""Xiaomi Mi Electric Scooter (M365 / Pro) over Bluetooth LE."""

from __future__ import annotations

import json
from pathlib import Path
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
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SERVICE_DUMP_REGISTERS, SERVICE_READ_REGISTERS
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


DUMP_SCHEMA = vol.Schema(
    {
        vol.Required("config_entry_id"): cv.string,
        vol.Optional("save_file", default=True): cv.boolean,
    }
)


def _coordinator(hass: HomeAssistant, entry_id: str) -> ScooterCoordinator:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        raise ServiceValidationError("Unknown or not loaded scooter entry")
    return entry.runtime_data


def _write_dump(path: Path, content: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content, indent=2), encoding="utf-8")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the read_registers and dump_registers actions."""

    async def _dump_registers(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator(hass, call.data["config_entry_id"])
        dump = await coordinator.async_dump_registers()
        now = dt_util.now()
        content: dict[str, Any] = {
            "time": now.isoformat(),
            "state": {
                key: coordinator.data.get(key)
                for key in (
                    "speed",
                    "battery_current",
                    "battery_voltage",
                    "charging",
                    "locked",
                    "eco_mode_raw",
                    "work_mode",
                    "esc_firmware",
                    "ble_firmware",
                    "bms_firmware",
                )
            },
            **dump,
        }
        response: dict[str, Any] = dict(content)
        if call.data["save_file"]:
            path = Path(hass.config.path("xiaomi_scooter_dumps")) / (
                f"dump_{now:%Y%m%d_%H%M%S}.json"
            )
            await hass.async_add_executor_job(_write_dump, path, content)
            response["file"] = str(path)
        return response

    hass.services.async_register(
        DOMAIN,
        SERVICE_DUMP_REGISTERS,
        _dump_registers,
        schema=DUMP_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def _read_registers(call: ServiceCall) -> ServiceResponse:
        coordinator = _coordinator(hass, call.data["config_entry_id"])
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
