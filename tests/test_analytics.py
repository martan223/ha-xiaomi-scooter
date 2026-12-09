"""Internal resistance + consumption maths."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.xiaomi_scooter.analytics import (
    ResistanceEstimator,
    derive_consumption_outputs,
    update_consumption,
)

T0 = datetime(2026, 12, 9, 17, 0, tzinfo=UTC)


def _pack(current: float, cell_r_mohm: list[float], ocv: float = 3.9) -> dict:
    """Battery state for a given current; cell n has resistance cell_r[n]."""
    cells = {f"cell_{n + 1}": round(ocv - current * r / 1000, 3) for n, r in enumerate(cell_r_mohm)}
    voltage = round(sum(cells.values()) - current * 0.020, 2)  # + 20 mΩ wiring
    return {"battery_current": current, "battery_voltage": voltage, **cells}


def test_resistance_from_charger_plug_in() -> None:
    r_cells = [15.0] * 10
    r_cells[6] = 30.0  # cell 7 is the weak one
    est = ResistanceEstimator()
    data: dict = {}
    data.update(_pack(0.0, r_cells))
    assert not est.update(data, 100.0)
    data.update(_pack(-1.6, r_cells))  # charger plugged in
    assert est.update(data, 105.0)
    assert data["cell_resistance_max_index"] == 7
    assert data["cell_7_resistance"] == pytest.approx(30, abs=1.5)
    assert data["cell_1_resistance"] == pytest.approx(15, abs=1.5)
    assert data["pack_resistance"] == pytest.approx(10 * 15 + 15 + 20, abs=10)


def test_resistance_ignores_small_or_old_steps() -> None:
    est = ResistanceEstimator()
    data: dict = _pack(0.0, [15.0] * 10)
    est.update(data, 0.0)
    data.update(_pack(-0.5, [15.0] * 10))  # step too small
    assert not est.update(data, 5.0)
    data.update(_pack(5.0, [15.0] * 10))  # too long after the previous sample
    assert not est.update(data, 60.0)
    assert "pack_resistance" not in data


def test_consumption_ride_outside_range() -> None:
    data = {"odometer": 1000.0, "remaining_capacity": 9000, "battery_voltage": 39.0}
    prev = dict(data)
    # comes back 8 km later, 2000 mAh used
    data.update(odometer=1008.0, remaining_capacity=7000, battery_voltage=37.0)
    update_consumption(data, prev, T0)
    assert data["last_ride_distance"] == 8.0
    assert data["last_ride_energy"] == pytest.approx(76.0)  # 2 Ah * 38 V
    assert data["last_ride_consumption"] == pytest.approx(9.5)
    data["remaining_energy"] = 259.0
    derive_consumption_outputs(data)
    assert data["avg_consumption"] == pytest.approx(9.5)
    assert data["range_by_consumption"] == pytest.approx(27.3, abs=0.1)


def test_consumption_unknown_if_charged_in_between() -> None:
    data = {"odometer": 10.0, "remaining_capacity": 3000, "charge_count": 5}
    prev = dict(data)
    data.update(odometer=15.0, remaining_capacity=11000, charge_count=6)
    update_consumption(data, prev, T0)
    assert data["last_ride_distance"] == 5.0
    assert data["last_ride_consumption"] is None
    assert "consumption_window_km" not in data


def test_continuous_ride_accumulates_and_new_ride_resets() -> None:
    data = {"odometer": 0.0, "remaining_capacity": 10000, "battery_voltage": 40.0}
    t = T0
    for _ in range(100):  # 100 polls, 20 m and 5 mAh each
        prev = dict(data)
        data["odometer"] = round(data["odometer"] + 0.02, 3)
        data["remaining_capacity"] -= 5
        t += timedelta(seconds=5)
        update_consumption(data, prev, t)
    assert data["last_ride_distance"] == pytest.approx(2.0)
    assert data["last_ride_consumption"] == pytest.approx(10.0, abs=0.1)
    # standing still does not change anything
    prev = dict(data)
    update_consumption(data, prev, t + timedelta(minutes=10))
    assert data["last_ride_distance"] == pytest.approx(2.0)
    # an hour later a new ride starts from zero
    prev = dict(data)
    data["odometer"] += 1.0
    data["remaining_capacity"] -= 300
    update_consumption(data, prev, t + timedelta(hours=1))
    assert data["last_ride_distance"] == pytest.approx(1.0)
    assert data["last_ride_consumption"] == pytest.approx(12.0, abs=0.1)
    derive_consumption_outputs(data)
    assert data["avg_consumption"] == pytest.approx((100 * 5 * 0.04 + 12.0) / 3, abs=0.1)
