"""KERS (regenerative braking) level select."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ScooterConfigEntry
from .entity import ScooterEntity
from .protocol import KERS_LEVELS, REG_KERS

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ScooterConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the select."""
    async_add_entities([KersSelect(entry.runtime_data, "kers")])


class KersSelect(ScooterEntity, SelectEntity):
    """Energy recovery strength."""

    _attr_translation_key = "kers"
    _attr_options = list(KERS_LEVELS)
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:battery-arrow-up-outline"

    @property
    def current_option(self) -> str | None:
        """Return current level."""
        value = self._value
        return KERS_LEVELS[value] if value in (0, 1, 2) else None

    async def async_select_option(self, option: str) -> None:
        """Set level."""
        level = KERS_LEVELS.index(option)
        await self.coordinator.async_write_esc(REG_KERS, level)
        self.coordinator.data["kers"] = level
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
