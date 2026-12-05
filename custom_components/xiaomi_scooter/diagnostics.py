"""Diagnostics (token redacted)."""

from __future__ import annotations

from datetime import date
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_TOKEN
from .coordinator import ScooterConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ScooterConfigEntry
) -> dict[str, Any]:
    """Return diagnostics."""
    coordinator = entry.runtime_data
    data = {
        key: value.isoformat() if isinstance(value, date) else value
        for key, value in coordinator.data.items()
    }
    return {
        "entry": async_redact_data(entry.as_dict(), {CONF_TOKEN}),
        "connected": coordinator.connected,
        "transport": str(coordinator.transport),
        "data": data,
    }
