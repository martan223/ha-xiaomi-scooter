"""Energy counter reset policies."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant

from custom_components.xiaomi_scooter.const import CONF_ENERGY_RESET, DOMAIN
from custom_components.xiaomi_scooter.coordinator import ScooterCoordinator

ADDRESS = "AA:BB:CC:DD:EE:FF"
TZ = ZoneInfo("Europe/Prague")


def _coordinator(hass: HomeAssistant, mode: str) -> ScooterCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"address": ADDRESS},
        options={CONF_ENERGY_RESET: mode},
        title="MIScooter1234",
    )
    entry.add_to_hass(hass)
    return ScooterCoordinator(hass, entry)


class Clock:
    """Drives both monotonic() and utcnow() used by the coordinator."""

    def __init__(self, start: datetime) -> None:
        self.now = start
        self.mono = 1000.0

    def step(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        self.mono += seconds


def _poll(coord: ScooterCoordinator, clock: Clock, data: dict, amps: float) -> None:
    """One poll: 40 V, given current (negative = charging)."""
    data.update(battery_voltage=40.0, battery_current=amps, bms_charging_flag=amps < 0)
    with (
        patch(
            "custom_components.xiaomi_scooter.coordinator.monotonic",
            return_value=clock.mono,
        ),
        patch(
            "custom_components.xiaomi_scooter.coordinator.dt_util.utcnow",
            return_value=clock.now,
        ),
    ):
        coord._derive(data)


def _charge(coord, clock, data, minutes: float, amps: float = -1.5) -> None:
    for _ in range(int(minutes * 60 / 5)):
        clock.step(5)
        _poll(coord, clock, data, amps)


@pytest.fixture(autouse=True)
async def prague(hass: HomeAssistant):
    await hass.config.async_set_time_zone("Europe/Prague")


async def test_midnight_reset_during_charge(hass: HomeAssistant) -> None:
    coord = _coordinator(hass, "midnight")
    clock = Clock(datetime(2026, 11, 12, 23, 30, tzinfo=TZ).astimezone(ZoneInfo("UTC")))
    data: dict = {"connected": True}
    _charge(coord, clock, data, 20)  # 23:30-23:50 at 60 W -> 20 Wh
    assert data["energy_charged"] == pytest.approx(20, rel=0.02)
    _charge(coord, clock, data, 20)  # crosses midnight, 10 min after
    assert data["energy_charged"] == pytest.approx(10, rel=0.03)
    assert data["energy_discharged"] == 0


async def test_midnight_catch_up_after_restart(hass: HomeAssistant) -> None:
    coord = _coordinator(hass, "midnight")
    yesterday = datetime(2026, 11, 11, 18, 0, tzinfo=TZ)
    coord.data.update(
        energy_charged=250.0,
        energy_charged_reset=yesterday,
        energy_discharged=80.0,
        energy_discharged_reset=yesterday,
    )
    now = datetime(2026, 11, 12, 7, 0, tzinfo=TZ)
    assert coord.apply_energy_reset(coord.data, now)
    assert coord.data["energy_charged"] == 0
    assert coord.data["energy_discharged"] == 0
    # same day -> nothing
    coord.data["energy_charged"] = 5.0
    assert not coord.apply_energy_reset(coord.data, now + timedelta(hours=10))
    assert coord.data["energy_charged"] == 5.0


async def test_idle_24h(hass: HomeAssistant) -> None:
    coord = _coordinator(hass, "idle_24h")
    clock = Clock(datetime(2026, 11, 12, 18, 0, tzinfo=ZoneInfo("UTC")))
    data: dict = {"connected": True}
    _charge(coord, clock, data, 30)
    value = data["energy_charged"]
    assert value > 0
    last = data["energy_charged_changed"]
    assert not coord.apply_energy_reset(data, last + timedelta(hours=23))
    assert data["energy_charged"] == value
    assert coord.apply_energy_reset(data, last + timedelta(hours=24, minutes=1))
    assert data["energy_charged"] == 0


async def test_session_resets_on_new_charge_only(hass: HomeAssistant) -> None:
    coord = _coordinator(hass, "session")
    clock = Clock(datetime(2026, 11, 12, 18, 0, tzinfo=ZoneInfo("UTC")))
    data: dict = {"connected": True}
    _charge(coord, clock, data, 30)
    first = data["energy_charged"]
    # short pause (HA reconnect) -> same session
    clock.step(10 * 60)
    coord._power_sample = None
    _charge(coord, clock, data, 10)
    assert data["energy_charged"] > first
    # next day -> new session starts from zero
    clock.step(20 * 3600)
    coord._power_sample = None
    _charge(coord, clock, data, 10)
    assert data["energy_charged"] == pytest.approx(10, rel=0.05)


async def test_never_and_deadband(hass: HomeAssistant) -> None:
    coord = _coordinator(hass, "never")
    clock = Clock(datetime(2026, 11, 12, 18, 0, tzinfo=ZoneInfo("UTC")))
    data: dict = {"connected": True, "energy_charged": 1234.0}
    _charge(coord, clock, data, 10, amps=-0.01)  # 0.4 W noise -> ignored
    assert data["energy_charged"] == 1234.0
    assert not coord.apply_energy_reset(data, clock.now + timedelta(days=3))


async def test_weakest_cell_index(hass: HomeAssistant) -> None:
    coord = _coordinator(hass, "never")
    data = {f"cell_{n}": 3.6 for n in range(1, 11)}
    data["cell_7"] = 3.5
    data["cell_2"] = 3.62
    coord._derive(data)
    assert data["cell_min_index"] == 7
    assert data["cell_max_index"] == 2
    assert data["cell_delta"] == 120
