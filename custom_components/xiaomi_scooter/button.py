"""Buttons: power off, reconnect."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ScooterConfigEntry
from .entity import ScooterEntity
from .protocol import REG_POWER_OFF

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ScooterConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up buttons."""
    coordinator = entry.runtime_data
    async_add_entities(
        [PowerOffButton(coordinator, "power_off"), ReconnectButton(coordinator, "reconnect")]
    )


class PowerOffButton(ScooterEntity, ButtonEntity):
    """Turn the scooter off (refused while moving)."""

    _attr_translation_key = "power_off"
    _attr_icon = "mdi:power"

    @property
    def available(self) -> bool:
        """Available while connected."""
        return self.coordinator.connected

    async def async_press(self) -> None:
        """Power off."""
        await self.coordinator.async_write_esc(REG_POWER_OFF, 1, require_stationary=True)


class ReconnectButton(ScooterEntity, ButtonEntity):
    """Drop and re-establish the BLE connection."""

    _attr_translation_key = "reconnect"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:bluetooth-off"

    @property
    def available(self) -> bool:
        """Always available."""
        return True

    async def async_press(self) -> None:
        """Reconnect."""
        await self.coordinator.async_disconnect()
        self.coordinator.reset_backoff()
        await self.coordinator.async_request_refresh()
