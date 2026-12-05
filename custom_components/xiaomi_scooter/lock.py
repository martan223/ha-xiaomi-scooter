"""Lock entity (the scooter's electronic lock / immobiliser)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ScooterConfigEntry
from .entity import ScooterEntity
from .protocol import REG_LOCK, REG_UNLOCK

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ScooterConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the lock."""
    async_add_entities([ScooterLock(entry.runtime_data, "locked")])


class ScooterLock(ScooterEntity, LockEntity):
    """Scooter lock."""

    _attr_translation_key = "lock"

    @property
    def is_locked(self) -> bool | None:
        """Return lock state (ESC status bit 1)."""
        value = self._value
        return None if value is None else bool(value)

    async def async_lock(self, **kwargs: Any) -> None:
        """Lock - refused while riding."""
        await self.coordinator.async_write_esc(REG_LOCK, 1, require_stationary=True)
        self.coordinator.data["locked"] = True
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_unlock(self, **kwargs: Any) -> None:
        """Unlock."""
        await self.coordinator.async_write_esc(REG_UNLOCK, 1)
        self.coordinator.data["locked"] = False
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
