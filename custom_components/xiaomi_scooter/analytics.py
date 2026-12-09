"""Derived analytics: internal resistance and ride consumption.

No Home Assistant imports so the maths can be unit tested on its own.
All state lives in the coordinator's data dict (so it can be restored
from sensor attributes after a restart).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .protocol import CELL_COUNT

# --- internal resistance ---------------------------------------------------
RES_MIN_DELTA_I = 1.0  # A - smaller current steps are too noisy
RES_MAX_DT = 12.0  # s - both samples must be close in time
RES_ALPHA = 0.2  # EMA weight of a new estimate
RES_PACK_MAX = 1.0  # Ω - sanity limit for the whole 10S pack
RES_CELL_MAX = 0.2  # Ω - sanity limit for one parallel group

# --- consumption -------------------------------------------------------------
RIDE_GAP = 30 * 60  # s without movement that starts a new ride
MIN_RIDE_KM = 0.3  # shorter rides give no consumption figure
WINDOW_KM = 100.0  # the running average forgets older kilometres
NOMINAL_PACK_V = 36.0


@dataclass(slots=True)
class _Sample:
    t: float
    current: float
    voltage: float
    cells: list[float | None]


def _ema(old: Any, new: float) -> float:
    if not isinstance(old, (int, float)):
        return new
    return old + RES_ALPHA * (new - old)


class ResistanceEstimator:
    """DC internal resistance from voltage drop between two current levels.

    R = -dV / dI for the pack (battery_voltage) and for every cell group.
    Good steps happen when the charger is plugged in / unplugged or when
    riding. Values are smoothed with an EMA and kept in mΩ.
    """

    def __init__(self) -> None:
        """Init."""
        self._prev: _Sample | None = None

    def reset(self) -> None:
        """Forget the previous sample (e.g. after a reconnect)."""
        self._prev = None

    def update(self, data: dict[str, Any], now: float) -> bool:
        """Feed one poll. Returns True when a new estimate was made."""
        current = data.get("battery_current")
        voltage = data.get("battery_voltage")
        if current is None or voltage is None:
            return False
        sample = _Sample(
            now,
            float(current),
            float(voltage),
            [data.get(f"cell_{n}") for n in range(1, CELL_COUNT + 1)],
        )
        prev, self._prev = self._prev, sample
        if prev is None or not 0 < now - prev.t <= RES_MAX_DT:
            return False
        d_i = sample.current - prev.current
        if abs(d_i) < RES_MIN_DELTA_I:
            return False

        r_pack = -(sample.voltage - prev.voltage) / d_i
        if not 0 < r_pack < RES_PACK_MAX:
            return False
        data["pack_resistance"] = round(_ema(data.get("pack_resistance"), r_pack * 1000), 1)

        worst: tuple[int, float] | None = None
        for n, (old_v, new_v) in enumerate(zip(prev.cells, sample.cells, strict=True), 1):
            if old_v is None or new_v is None:
                continue
            r_cell = -(new_v - old_v) / d_i
            if not 0 <= r_cell < RES_CELL_MAX:
                continue
            key = f"cell_{n}_resistance"
            data[key] = round(_ema(data.get(key), r_cell * 1000), 1)
            if worst is None or data[key] > worst[1]:
                worst = (n, data[key])
        if worst is not None:
            data["cell_resistance_max_index"] = worst[0]
            data["cell_resistance_max"] = worst[1]
        data["resistance_samples"] = int(data.get("resistance_samples") or 0) + 1
        return True


def update_consumption(
    data: dict[str, Any],
    prev: dict[str, Any],
    now: datetime,
) -> None:
    """Ride distance / energy / Wh per km from two observations.

    ``prev`` holds odometer, remaining capacity, voltage and charge count of
    the previous poll - which may be from before the scooter left Bluetooth
    range, so a whole ride outside the range is captured on return.
    """
    odo = data.get("odometer")
    mah = data.get("remaining_capacity")
    p_odo = prev.get("odometer")
    p_mah = prev.get("remaining_capacity")
    if None in (odo, mah, p_odo, p_mah):
        return
    dist = float(odo) - float(p_odo)
    if dist <= 0.0005:  # no movement (odometer has 1 m resolution)
        return

    last_move = data.get("ride_last_move")
    if not isinstance(last_move, datetime) or (now - last_move).total_seconds() > RIDE_GAP:
        data["ride_km"] = 0.0
        data["ride_wh"] = 0.0
        data["ride_energy_known"] = True
    data["ride_last_move"] = now
    data["ride_km"] = float(data.get("ride_km") or 0) + dist

    charged_between = (
        prev.get("charge_count") is not None
        and data.get("charge_count") is not None
        and data["charge_count"] != prev["charge_count"]
    )
    used_mah = float(p_mah) - float(mah)
    if used_mah < 0 or charged_between:
        data["ride_energy_known"] = False  # charged in between - unknown
    else:
        volts = [v for v in (prev.get("battery_voltage"), data.get("battery_voltage")) if v]
        v_avg = sum(volts) / len(volts) if volts else NOMINAL_PACK_V
        wh = used_mah / 1000 * v_avg
        data["ride_wh"] = float(data.get("ride_wh") or 0) + wh
        win_km = float(data.get("consumption_window_km") or 0) + dist
        win_wh = float(data.get("consumption_window_wh") or 0) + wh
        if win_km > WINDOW_KM:
            scale = WINDOW_KM / win_km
            win_km *= scale
            win_wh *= scale
        data["consumption_window_km"] = round(win_km, 3)
        data["consumption_window_wh"] = round(win_wh, 2)

    ride_km = data["ride_km"]
    data["last_ride_distance"] = round(ride_km, 2)
    if data.get("ride_energy_known", True):
        data["last_ride_energy"] = round(float(data.get("ride_wh") or 0), 1)
        data["last_ride_consumption"] = (
            round(data["ride_wh"] / ride_km, 1) if ride_km >= MIN_RIDE_KM else None
        )
    else:
        data["last_ride_energy"] = None
        data["last_ride_consumption"] = None


def derive_consumption_outputs(data: dict[str, Any]) -> None:
    """Average consumption and range estimate from the running window."""
    win_km = data.get("consumption_window_km") or 0
    win_wh = data.get("consumption_window_wh") or 0
    if win_km >= 1.0 and win_wh > 0:
        avg = win_wh / win_km
        data["avg_consumption"] = round(avg, 1)
        remaining = data.get("remaining_energy")
        if remaining is not None:
            data["range_by_consumption"] = round(remaining / avg, 1)
