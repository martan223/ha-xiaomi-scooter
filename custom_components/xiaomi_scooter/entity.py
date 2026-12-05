"""Base entity for the Xiaomi scooter."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ScooterCoordinator


class ScooterEntity(CoordinatorEntity[ScooterCoordinator]):
    """Entity bound to one value key of the coordinator data."""

    _attr_has_entity_name = True
    # True -> keep showing the last known value while the scooter is off
    _sticky = False

    def __init__(self, coordinator: ScooterCoordinator, key: str) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._key = key
        self._attr_unique_id = f"{coordinator.address}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.address)},
            connections={(CONNECTION_BLUETOOTH, coordinator.address)},
            name=coordinator.config_entry.title,
            manufacturer="Xiaomi",
            model="Mi Electric Scooter (M365 / Pro)",
        )

    @property
    def _value(self) -> Any:
        return self.coordinator.data.get(self._key)

    @property
    def available(self) -> bool:
        """Live values need a connection, sticky ones just a value."""
        if self._sticky:
            return self._value is not None
        return self.coordinator.connected and self._value is not None
