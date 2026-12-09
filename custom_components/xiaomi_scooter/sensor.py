"""Sensors for the Xiaomi scooter."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfLength,
    UnitOfPower,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import ENERGY_KEYS
from .coordinator import ScooterConfigEntry, ScooterCoordinator
from .entity import ScooterEntity
from .protocol import CELL_COUNT, ERROR_CODES, KERS_LEVELS

PARALLEL_UPDATES = 0

MAH = "mAh"
WH_PER_KM = "Wh/km"
MILLIOHM = "mΩ"

# Sensor key -> (attribute, coordinator data key) pairs that carry hidden
# state across restarts (counters / estimators that are not entity values).
RESTORE_ATTRS: dict[str, tuple[tuple[str, str], ...]] = {
    "energy_charged": (
        ("last_increase", "energy_charged_changed"),
        ("period_start", "energy_charged_reset"),
        ("last_charging", "charging_last_seen"),
    ),
    "energy_discharged": (
        ("last_increase", "energy_discharged_changed"),
        ("period_start", "energy_discharged_reset"),
    ),
    "last_ride_distance": (
        ("ride_km", "ride_km"),
        ("ride_wh", "ride_wh"),
        ("ride_energy_known", "ride_energy_known"),
        ("ride_last_move", "ride_last_move"),
    ),
    "avg_consumption": (
        ("window_km", "consumption_window_km"),
        ("window_wh", "consumption_window_wh"),
    ),
    "pack_resistance": (
        ("samples", "resistance_samples"),
        *((f"cell_{n}", f"cell_{n}_resistance") for n in range(1, CELL_COUNT + 1)),
    ),
}


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


@dataclass(frozen=True, kw_only=True)
class ScooterSensorDescription(SensorEntityDescription):
    """Sensor description with 'sticky' flag."""

    sticky: bool = False


DIAG = EntityCategory.DIAGNOSTIC


def _v(key: str, **kw: Any) -> ScooterSensorDescription:
    return ScooterSensorDescription(key=key, translation_key=key, **kw)


SENSORS: tuple[ScooterSensorDescription, ...] = (
    # --- riding -----------------------------------------------------------
    _v(
        "speed",
        device_class=SensorDeviceClass.SPEED,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    _v(
        "avg_speed",
        device_class=SensorDeviceClass.SPEED,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    _v(
        "odometer",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        sticky=True,
        icon="mdi:counter",
    ),
    _v(
        "trip_distance",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        sticky=True,
        icon="mdi:map-marker-distance",
    ),
    _v(
        "remaining_range",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        sticky=True,
        icon="mdi:map-marker-path",
    ),
    _v(
        "ride_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        sticky=True,
    ),
    _v(
        "power_on_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.MINUTES,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        entity_category=DIAG,
    ),
    _v(
        "total_ride_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        sticky=True,
    ),
    _v(
        "total_power_on_time",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        suggested_unit_of_measurement=UnitOfTime.HOURS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        sticky=True,
        entity_category=DIAG,
    ),
    _v(
        "frame_temperature",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    # --- battery ----------------------------------------------------------
    _v(
        "battery_level",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        sticky=True,
    ),
    _v(
        "bms_battery_level",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        sticky=True,
        entity_registry_enabled_default=False,
    ),
    _v(
        "battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    _v(
        "battery_current",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    _v(
        "battery_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
    ),
    _v(
        "charging_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        icon="mdi:battery-charging-high",
    ),
    _v(
        "discharge_power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        icon="mdi:lightning-bolt",
    ),
    _v(
        "energy_charged",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        sticky=True,
    ),
    _v(
        "energy_discharged",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        sticky=True,
    ),
    _v(
        "time_to_full",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        icon="mdi:timer-sand",
    ),
    _v(
        "remaining_capacity",
        native_unit_of_measurement=MAH,
        state_class=SensorStateClass.MEASUREMENT,
        sticky=True,
        icon="mdi:battery-50",
    ),
    _v(
        "remaining_energy",
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        sticky=True,
    ),
    _v(
        "full_capacity",
        native_unit_of_measurement=MAH,
        state_class=SensorStateClass.MEASUREMENT,
        sticky=True,
        entity_category=DIAG,
        icon="mdi:battery",
    ),
    _v(
        "design_capacity",
        native_unit_of_measurement=MAH,
        sticky=True,
        entity_category=DIAG,
        icon="mdi:battery-outline",
    ),
    _v(
        "capacity_ratio",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        sticky=True,
        entity_category=DIAG,
        icon="mdi:battery-heart-variant",
    ),
    _v(
        "bms_health",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        sticky=True,
        entity_category=DIAG,
        icon="mdi:battery-heart",
    ),
    _v(
        "cycles",
        state_class=SensorStateClass.TOTAL_INCREASING,
        sticky=True,
        entity_category=DIAG,
        icon="mdi:battery-sync",
    ),
    _v(
        "charge_count",
        state_class=SensorStateClass.TOTAL_INCREASING,
        sticky=True,
        entity_category=DIAG,
        icon="mdi:power-plug-battery",
    ),
    _v(
        "battery_temperature_1",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    _v(
        "battery_temperature_2",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    _v(
        "cell_min",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
        entity_category=DIAG,
    ),
    _v(
        "cell_max",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
        entity_category=DIAG,
    ),
    _v(
        "cell_delta",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.MILLIVOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        entity_category=DIAG,
    ),
    _v("cell_min_index", entity_category=DIAG, icon="mdi:battery-arrow-down"),
    # --- analytics --------------------------------------------------------
    _v(
        "last_ride_distance",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=2,
        sticky=True,
        icon="mdi:map-marker-distance",
    ),
    _v(
        "last_ride_energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        suggested_display_precision=1,
        sticky=True,
    ),
    _v(
        "last_ride_consumption",
        native_unit_of_measurement=WH_PER_KM,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        sticky=True,
        icon="mdi:gauge",
    ),
    _v(
        "avg_consumption",
        native_unit_of_measurement=WH_PER_KM,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        sticky=True,
        icon="mdi:gauge",
    ),
    _v(
        "range_by_consumption",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        sticky=True,
        icon="mdi:map-marker-path",
    ),
    _v(
        "pack_resistance",
        native_unit_of_measurement=MILLIOHM,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        sticky=True,
        entity_category=DIAG,
        icon="mdi:omega",
    ),
    _v(
        "cell_resistance_max",
        native_unit_of_measurement=MILLIOHM,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        sticky=True,
        entity_category=DIAG,
        icon="mdi:omega",
    ),
    _v(
        "cell_resistance_max_index",
        sticky=True,
        entity_category=DIAG,
        icon="mdi:battery-alert-variant-outline",
    ),
    _v("cell_max_index", entity_category=DIAG, icon="mdi:battery-arrow-up"),
    # --- status / info ----------------------------------------------------
    _v("error_code", entity_category=DIAG, icon="mdi:alert-circle-outline"),
    _v("warning_code", entity_category=DIAG, icon="mdi:alert-outline"),
    _v(
        "kers_level",
        device_class=SensorDeviceClass.ENUM,
        options=list(KERS_LEVELS),
        entity_registry_enabled_default=False,
    ),
    _v("esc_firmware", sticky=True, entity_category=DIAG, icon="mdi:chip"),
    _v("bms_firmware", sticky=True, entity_category=DIAG, icon="mdi:chip"),
    _v("ble_firmware", sticky=True, entity_category=DIAG, icon="mdi:chip"),
    _v("esc_serial", sticky=True, entity_category=DIAG, icon="mdi:identifier"),
    _v("bms_serial", sticky=True, entity_category=DIAG, icon="mdi:identifier"),
    _v(
        "manufacture_date",
        device_class=SensorDeviceClass.DATE,
        sticky=True,
        entity_category=DIAG,
    ),
    _v(
        "last_seen",
        device_class=SensorDeviceClass.TIMESTAMP,
        sticky=True,
        entity_category=DIAG,
    ),
    _v("transport", sticky=True, entity_category=DIAG, icon="mdi:lock-outline"),
    # raw / uncertain values - disabled by default
    _v(
        "esc_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        entity_category=DIAG,
        entity_registry_enabled_default=False,
    ),
    _v("work_mode", entity_category=DIAG, entity_registry_enabled_default=False),
    _v("esc_status", entity_category=DIAG, entity_registry_enabled_default=False),
    _v("bms_status", entity_category=DIAG, entity_registry_enabled_default=False),
)

CELL_SENSORS = tuple(
    ScooterSensorDescription(
        key=f"cell_{n}",
        translation_key="cell_voltage",
        translation_placeholders={"index": str(n)},
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
        entity_category=DIAG,
    )
    for n in range(1, CELL_COUNT + 1)
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ScooterConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        ScooterSensor(coordinator, description)
        for description in (*SENSORS, *CELL_SENSORS)
    )


class ScooterSensor(ScooterEntity, RestoreSensor):
    """A scooter sensor."""

    entity_description: ScooterSensorDescription

    def __init__(
        self, coordinator: ScooterCoordinator, description: ScooterSensorDescription
    ) -> None:
        """Initialize."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._sticky = description.sticky

    async def async_added_to_hass(self) -> None:
        """Restore the last known value of sticky sensors."""
        await super().async_added_to_hass()
        if self._key in RESTORE_ATTRS:
            await self._async_restore_meta()
        if not self._sticky or self._value is not None:
            return
        last = await self.async_get_last_sensor_data()
        if last is None or last.native_value is None:
            return
        value = last.native_value
        if self.entity_description.state_class is not None:
            try:
                value = float(value)
            except (TypeError, ValueError):
                return
            if value.is_integer() and self.entity_description.key in (
                "cycles",
                "charge_count",
                "battery_level",
                "bms_battery_level",
                "remaining_capacity",
                "full_capacity",
                "capacity_ratio",
                "bms_health",
                "total_ride_time",
                "total_power_on_time",
                "ride_time",
            ):
                value = int(value)
        self.coordinator.data[self._key] = value

    async def _async_restore_meta(self) -> None:
        """Restore hidden state kept in this sensor's attributes."""
        state = await self.async_get_last_state()
        if state is None:
            return
        data = self.coordinator.data
        for attr, key in RESTORE_ATTRS[self._key]:
            raw = state.attributes.get(attr)
            if key in data or raw is None:
                continue
            if isinstance(raw, str):
                parsed = dt_util.parse_datetime(raw)
                if parsed is None:
                    continue
                data[key] = parsed
            else:
                data[key] = raw

    @property
    def native_value(self) -> Any:
        """Return the value."""
        if self._key == "kers_level":
            kers = self.coordinator.data.get("kers")
            return KERS_LEVELS[kers] if kers in (0, 1, 2) else None
        return self._value

    @property
    def available(self) -> bool:
        """KERS sensor reads a different key."""
        if self._key == "kers_level":
            return self.coordinator.connected and self.native_value is not None
        return super().available

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Extra info for some sensors."""
        key = self._key
        data = self.coordinator.data
        if key == "error_code":
            code = data.get("error_code")
            if code:
                return {"description": ERROR_CODES.get(code, "unknown")}
        elif key in ("esc_status", "bms_status"):
            value = data.get(key)
            if value is not None:
                return {"hex": f"0x{value:04x}", "bits": f"{value:016b}"}
        elif key == "battery_current":
            return {"sign": "+ = vybíjení, - = nabíjení"}
        elif key in ENERGY_KEYS:
            attrs = {
                "reset_mode": self.coordinator.energy_reset,
                "period_start": _iso(data.get(f"{key}_reset")),
                "last_increase": _iso(data.get(f"{key}_changed")),
            }
            if key == "energy_charged":
                attrs["last_charging"] = _iso(data.get("charging_last_seen"))
            return attrs
        elif key == "last_ride_distance":
            return {
                "ride_km": data.get("ride_km"),
                "ride_wh": data.get("ride_wh"),
                "ride_energy_known": data.get("ride_energy_known"),
                "ride_last_move": _iso(data.get("ride_last_move")),
            }
        elif key == "avg_consumption":
            return {
                "window_km": data.get("consumption_window_km"),
                "window_wh": data.get("consumption_window_wh"),
            }
        elif key == "pack_resistance":
            attrs = {"samples": data.get("resistance_samples")}
            for n in range(1, CELL_COUNT + 1):
                attrs[f"cell_{n}"] = data.get(f"cell_{n}_resistance")
            return attrs
        return None
