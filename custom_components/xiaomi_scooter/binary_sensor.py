"""Binary sensors for the Xiaomi scooter."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ScooterConfigEntry
from .entity import ScooterEntity

PARALLEL_UPDATES = 0

BINARY_SENSORS: tuple[BinarySensorEntityDescription, ...] = (
    BinarySensorEntityDescription(
        key="charging",
        translation_key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
    ),
    BinarySensorEntityDescription(
        key="moving",
        translation_key="moving",
        device_class=BinarySensorDeviceClass.MOVING,
    ),
    BinarySensorEntityDescription(
        key="error",
        translation_key="error",
        device_class=BinarySensorDeviceClass.PROBLEM,
    ),
    BinarySensorEntityDescription(
        key="speed_limited",
        translation_key="speed_limited",
        icon="mdi:speedometer-slow",
    ),
    BinarySensorEntityDescription(
        key="balancing",
        translation_key="balancing",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:scale-balance",
    ),
    BinarySensorEntityDescription(
        key="bms_overvoltage",
        translation_key="bms_overvoltage",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BinarySensorEntityDescription(
        key="bms_overheat",
        translation_key="bms_overheat",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ScooterConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up binary sensors."""
    coordinator = entry.runtime_data
    entities: list[BinarySensorEntity] = [ConnectedSensor(coordinator, "connected")]
    entities.extend(
        ScooterBinarySensor(coordinator, description) for description in BINARY_SENSORS
    )
    async_add_entities(entities)


class ScooterBinarySensor(ScooterEntity, BinarySensorEntity):
    """Binary value read from the scooter."""

    def __init__(self, coordinator, description: BinarySensorEntityDescription) -> None:
        """Initialize."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        """Return the state."""
        value = self._value
        return None if value is None else bool(value)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Which cells are being balanced."""
        if self._key != "balancing":
            return None
        bits = self.coordinator.data.get("balancing_bits")
        if bits is None:
            return None
        return {"cells": [n + 1 for n in range(16) if bits >> n & 1]}


class ConnectedSensor(ScooterEntity, BinarySensorEntity):
    """Whether Home Assistant currently holds a BLE connection."""

    _attr_translation_key = "connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def available(self) -> bool:
        """Always available."""
        return True

    @property
    def is_on(self) -> bool:
        """Return True while connected."""
        return self.coordinator.connected

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """Transport in use."""
        return {"transport": self.coordinator.data.get("transport")}
