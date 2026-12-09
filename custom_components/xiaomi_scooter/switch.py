"""Switches: cruise control, tail light, HA connection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .coordinator import ScooterConfigEntry, ScooterCoordinator
from .entity import ScooterEntity
from .protocol import REG_CRUISE, REG_ECO, REG_TAIL_LIGHT

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class ScooterSwitchDescription(SwitchEntityDescription):
    """Switch writing one ESC register."""

    register: int
    on_value: int


SWITCHES = (
    ScooterSwitchDescription(
        key="cruise_control",
        translation_key="cruise_control",
        register=REG_CRUISE,
        on_value=1,
        icon="mdi:speedometer",
        entity_category=EntityCategory.CONFIG,
    ),
    ScooterSwitchDescription(
        key="eco_mode",
        translation_key="eco_mode",
        register=REG_ECO,
        on_value=1,
        icon="mdi:leaf",
        entity_category=EntityCategory.CONFIG,
    ),
    ScooterSwitchDescription(
        key="tail_light",
        translation_key="tail_light",
        register=REG_TAIL_LIGHT,
        on_value=2,
        icon="mdi:car-light-dimmed",
        entity_category=EntityCategory.CONFIG,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ScooterConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up switches."""
    coordinator = entry.runtime_data
    entities: list[SwitchEntity] = [
        ScooterSwitch(coordinator, description) for description in SWITCHES
    ]
    entities.append(ConnectionSwitch(coordinator, "ha_connection"))
    async_add_entities(entities)


class ScooterSwitch(ScooterEntity, SwitchEntity):
    """ESC setting switch."""

    entity_description: ScooterSwitchDescription

    def __init__(
        self, coordinator: ScooterCoordinator, description: ScooterSwitchDescription
    ) -> None:
        """Initialize."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return the state."""
        value = self._value
        return None if value is None else bool(value)

    async def _async_set(self, on: bool) -> None:
        desc = self.entity_description
        await self.coordinator.async_write_esc(
            desc.register, desc.on_value if on else 0
        )
        self.coordinator.data[self._key] = on
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off."""
        await self._async_set(False)


class ConnectionSwitch(ScooterEntity, SwitchEntity, RestoreEntity):
    """Allow / pause the HA connection (only one phone/app can connect at once)."""

    _attr_translation_key = "ha_connection"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:bluetooth-connect"

    async def async_added_to_hass(self) -> None:
        """Restore state."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state == "off":
            self.coordinator.connection_enabled = False

    @property
    def available(self) -> bool:
        """Always available."""
        return True

    @property
    def is_on(self) -> bool:
        """Return True if HA may connect."""
        return self.coordinator.connection_enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Enable connection."""
        self.coordinator.connection_enabled = True
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disconnect and stay disconnected."""
        self.coordinator.connection_enabled = False
        self.async_write_ha_state()
        await self.coordinator.async_disconnect()
