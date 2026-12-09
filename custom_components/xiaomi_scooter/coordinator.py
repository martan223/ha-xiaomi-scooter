"""Connection handling + polling for the Xiaomi scooter."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import struct
from time import monotonic
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_SCAN_INTERVAL
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .analytics import (
    ResistanceEstimator,
    derive_consumption_outputs,
    update_consumption,
)
from .client import (
    AuthRequired,
    InvalidAuth,
    ScooterClient,
    ScooterConnectionError,
    ScooterError,
    ScooterTimeout,
)
from .const import (
    CONF_ENERGY_RESET,
    CONF_TOKEN,
    DEFAULT_ENERGY_RESET,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    ENERGY_DEADBAND_W,
    ENERGY_KEYS,
    IDLE_RESET,
    MAX_INTEGRATION_GAP,
    MOVING_SPEED,
    RESET_IDLE,
    RESET_MIDNIGHT,
    RESET_SESSION,
    SESSION_GAP,
)
from .protocol import CELL_COUNT, POLL_BLOCKS, ProtocolError, Target, Transport

_LOGGER = logging.getLogger(__name__)

type ScooterConfigEntry = ConfigEntry[ScooterCoordinator]

# Keys that only make sense while connected (cleared on disconnect)
LIVE_DERIVED = (
    "battery_power",
    "charging_power",
    "discharge_power",
    "time_to_full",
)


class ScooterCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Keeps a BLE connection to the scooter while it is on and polls it."""

    config_entry: ScooterConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ScooterConfigEntry) -> None:
        """Initialize."""
        interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=timedelta(seconds=interval),
            always_update=True,
        )
        self.address: str = entry.data[CONF_ADDRESS]
        token_hex: str | None = entry.data.get(CONF_TOKEN)
        self._token = bytes.fromhex(token_hex) if token_hex else None
        self.transport: Transport | None = None

        self._client: ScooterClient | None = None
        self._lock = asyncio.Lock()
        self.connection_enabled = True

        self._available = False  # advertisement seen recently
        self._next_connect = 0.0
        self._connect_failures = 0
        self._auth_failures = 0
        self._last_adv_refresh = 0.0

        self._poll_count = 0
        self._static_done: set[str] = set()
        self._block_failures: dict[str, int] = {}
        self._block_skip_until: dict[str, int] = {}
        self._power_sample: tuple[float, float] | None = None
        self._device_info_pushed = False
        self._shutting_down = False
        self._auth_blocked = False  # waiting for reauth, don't touch the scooter
        self.energy_reset: str = entry.options.get(
            CONF_ENERGY_RESET, DEFAULT_ENERGY_RESET
        )
        self._new_ride = False  # set on (re)connect after a long pause
        self._resistance = ResistanceEstimator()

        self.data = {"connected": False}

    # ------------------------------------------------------------------ state
    @property
    def connected(self) -> bool:
        """Return True while a BLE connection is up and authenticated."""
        return self._client is not None and self._client.is_connected

    # ------------------------------------------------------ bluetooth hooks
    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Watch advertisements so we connect as soon as the scooter wakes up."""
        cancel_adv = bluetooth.async_register_callback(
            self.hass,
            self._async_on_advertisement,
            bluetooth.BluetoothCallbackMatcher(address=self.address, connectable=True),
            bluetooth.BluetoothScanningMode.PASSIVE,
        )
        cancel_unavailable = bluetooth.async_track_unavailable(
            self.hass, self._async_on_unavailable, self.address, connectable=True
        )
        # energy counter resets also happen while the scooter is off
        cancel_tick = async_track_time_interval(
            self.hass, self._async_energy_tick, timedelta(minutes=1)
        )

        @callback
        def _cancel() -> None:
            cancel_adv()
            cancel_unavailable()
            cancel_tick()

        return _cancel

    @callback
    def _async_on_advertisement(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        now = monotonic()
        if not self._available:
            # Scooter just (re)appeared - forget any connect backoff
            self._available = True
            self._connect_failures = 0
            self._next_connect = 0.0
        if (
            self.connection_enabled
            and not self._auth_blocked
            and not self.connected
            and not self._lock.locked()
            and now >= self._next_connect
            and now - self._last_adv_refresh > 5
        ):
            self._last_adv_refresh = now
            self.config_entry.async_create_background_task(
                self.hass, self.async_request_refresh(), "xiaomi_scooter_adv_refresh"
            )

    @callback
    def _async_on_unavailable(
        self, service_info: bluetooth.BluetoothServiceInfoBleak
    ) -> None:
        self._available = False

    @callback
    def _on_client_disconnect(self) -> None:
        self._power_sample = None
        # During our own update/disconnect the result is handled there
        if self._shutting_down or self._lock.locked():
            return
        if self.data.get("connected"):
            data = dict(self.data)
            data["connected"] = False
            for key in LIVE_DERIVED:
                data.pop(key, None)
            self.async_set_updated_data(data)

    # ------------------------------------------------------------ connecting
    def _backoff(self) -> None:
        self._connect_failures += 1
        delay = min(60, 10 * 2 ** (self._connect_failures - 1))
        self._next_connect = monotonic() + delay
        _LOGGER.debug("%s: next connect attempt in %ss", self.address, delay)

    async def _async_connect(self) -> bool:
        if monotonic() < self._next_connect:
            return False
        device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if device is None:
            return False

        def _latest_device() -> Any:
            return (
                bluetooth.async_ble_device_from_address(
                    self.hass, self.address, connectable=True
                )
                or device
            )

        client = ScooterClient(
            device,
            token=self._token,
            disconnected_callback=self._on_client_disconnect,
            ble_device_callback=_latest_device,
        )
        try:
            await client.connect()
            transport = await client.authenticate()
        except InvalidAuth as err:
            await client.disconnect()
            self._auth_failures += 1
            _LOGGER.warning("%s: login rejected: %s", self.address, err)
            if self._auth_failures >= 2:
                self._auth_blocked = True
                raise ConfigEntryAuthFailed(
                    "Scooter rejected the token (was it re-paired in Mi Home?)"
                ) from err
            self._backoff()
            return False
        except AuthRequired as err:
            await client.disconnect()
            self._auth_blocked = True
            raise ConfigEntryAuthFailed(
                "Scooter firmware requires pairing (MiAuth)"
            ) from err
        except ScooterConnectionError as err:
            await client.disconnect()
            _LOGGER.debug("%s: connect failed: %s", self.address, err)
            self._backoff()
            return False
        except (ScooterError, ProtocolError) as err:
            await client.disconnect()
            _LOGGER.warning(
                "%s: connected but communication failed: %s: %s ; %s",
                self.address,
                type(err).__name__,
                err,
                client.diagnostics(),
            )
            self._backoff()
            return False

        _LOGGER.info("%s: connected (%s)", self.address, transport)
        last_seen = self.data.get("last_seen")
        if not isinstance(last_seen, datetime) or (
            dt_util.utcnow() - last_seen
        ).total_seconds() > SESSION_GAP:
            self._new_ride = True
        self._client = client
        self.transport = transport
        self._resistance.reset()
        self._auth_failures = 0
        self._connect_failures = 0
        self._poll_count = 0
        self._static_done.clear()
        self._block_failures.clear()
        self._block_skip_until.clear()
        self._power_sample = None
        return True

    async def async_disconnect(self) -> None:
        """Drop the BLE connection (e.g. to let the phone app connect)."""
        async with self._lock:
            client, self._client = self._client, None
            if client is not None:
                await client.disconnect()
        self._on_client_disconnect()

    @callback
    def reset_backoff(self) -> None:
        """Allow an immediate connection attempt."""
        self._connect_failures = 0
        self._next_connect = 0.0

    async def async_shutdown(self) -> None:
        """Disconnect on unload."""
        self._shutting_down = True
        await super().async_shutdown()
        client, self._client = self._client, None
        if client is not None:
            await client.disconnect()

    # --------------------------------------------------------------- polling
    async def _async_update_data(self) -> dict[str, Any]:
        data = dict(self.data or {})
        if self._auth_blocked:
            data["connected"] = False
            return data
        if not self.connection_enabled:
            if self._client is not None:
                client, self._client = self._client, None
                await client.disconnect()
            data["connected"] = False
            return data

        async with self._lock:
            if not self.connected and not await self._async_connect():
                data["connected"] = False
                for key in LIVE_DERIVED:
                    data.pop(key, None)
                return data
            try:
                new = await self._async_poll()
            except (ScooterError, ProtocolError) as err:
                _LOGGER.debug("%s: poll failed, disconnecting: %s", self.address, err)
                client, self._client = self._client, None
                if client is not None:
                    await client.disconnect()
                self._next_connect = monotonic() + 5
                data["connected"] = False
                return data

        prev = {
            key: data.get(key)
            for key in (
                "odometer",
                "remaining_capacity",
                "battery_voltage",
                "charge_count",
            )
        }
        data.update(new)
        data["connected"] = True
        data["transport"] = str(self.transport)
        self._derive(data)
        update_consumption(data, prev, dt_util.utcnow())
        derive_consumption_outputs(data)
        self._push_device_info(data)
        return data

    async def _async_poll(self) -> dict[str, Any]:
        client = self._client
        assert client is not None
        out: dict[str, Any] = {}
        attempted = ok = 0
        for block in POLL_BLOCKS:
            if block.every == 0:
                if block.name in self._static_done:
                    continue
            elif self._poll_count % block.every:
                continue
            if self._block_skip_until.get(block.name, -1) > self._poll_count:
                continue
            attempted += 1
            try:
                payload = await client.read(block.target, block.register, block.length)
                out.update(block.parse(payload))
            except (ScooterTimeout, ProtocolError, struct.error, ValueError) as err:
                fails = self._block_failures.get(block.name, 0) + 1
                self._block_failures[block.name] = fails
                _LOGGER.debug("%s: block %s failed (%s)", self.address, block.name, err)
                if fails >= 3:
                    # probably unsupported by this firmware - retry much later
                    self._block_skip_until[block.name] = self._poll_count + 60
                    self._block_failures[block.name] = 0
                continue
            ok += 1
            self._block_failures[block.name] = 0
            if block.every == 0:
                self._static_done.add(block.name)
        self._poll_count += 1
        if attempted and not ok:
            raise ScooterTimeout("scooter did not answer any request")
        return out

    def _derive(self, data: dict[str, Any]) -> None:
        """Compute values that are not read directly."""
        now_mono = monotonic()
        data["last_seen"] = dt_util.utcnow()

        volt = data.get("battery_voltage")
        amp = data.get("battery_current")
        if volt is not None and amp is not None:
            power = round(volt * amp, 1)  # + discharging, - charging
            data["battery_power"] = power
            data["charging_power"] = round(max(0.0, -power), 1)
            data["discharge_power"] = round(max(0.0, power), 1)
            data["charging"] = bool(data.get("bms_charging_flag")) or amp < -0.05
            self._integrate_energy(data, now_mono, power)
            self._resistance.update(data, now_mono)

            remaining = data.get("remaining_capacity")
            if remaining is not None:
                data["remaining_energy"] = round(remaining * volt / 1000, 1)

            full = data.get("full_capacity") or data.get("design_capacity")
            if data["charging"] and amp < -0.05 and full and remaining is not None:
                missing = max(0, full - remaining)  # mAh
                data["time_to_full"] = round(missing / (-amp * 1000) * 60)
            else:
                data["time_to_full"] = None

        cells = [
            data[f"cell_{n}"]
            for n in range(1, CELL_COUNT + 1)
            if data.get(f"cell_{n}") is not None
        ]
        if cells:
            data["cell_min"] = min(cells)
            data["cell_max"] = max(cells)
            values = {
                n: data[f"cell_{n}"]
                for n in range(1, CELL_COUNT + 1)
                if data.get(f"cell_{n}") is not None
            }
            data["cell_min_index"] = min(values, key=values.__getitem__)
            data["cell_max_index"] = max(values, key=values.__getitem__)
            data["cell_delta"] = round((max(cells) - min(cells)) * 1000)

        full_cap = data.get("full_capacity")
        design = data.get("design_capacity")
        if full_cap and design:
            data["capacity_ratio"] = round(full_cap / design * 100, 1)

        speed = data.get("speed")
        if speed is not None:
            data["moving"] = abs(speed) >= MOVING_SPEED
        err = data.get("error_code")
        if err is not None:
            data["error"] = err != 0

    # ------------------------------------------------------- energy counters
    def _integrate_energy(
        self, data: dict[str, Any], now_mono: float, power: float
    ) -> None:
        """Trapezoidal integration of battery power into the two counters."""
        now = dt_util.utcnow()
        self.apply_energy_reset(data, now)
        for key in ENERGY_KEYS:
            data.setdefault(key, 0.0)

        if self.energy_reset == RESET_SESSION:
            if data["charging"]:
                last = data.get("charging_last_seen")
                if not isinstance(last, datetime) or (
                    (now - last).total_seconds() > SESSION_GAP
                ):
                    self._reset_counter(data, "energy_charged", now)
            if self._new_ride:
                self._reset_counter(data, "energy_discharged", now)
        self._new_ride = False
        if data["charging"]:
            data["charging_last_seen"] = now

        if abs(power) < ENERGY_DEADBAND_W:
            power = 0.0
        prev = self._power_sample
        self._power_sample = (now_mono, power)
        if prev is None or not 0 < now_mono - prev[0] <= MAX_INTEGRATION_GAP:
            return
        hours = (now_mono - prev[0]) / 3600
        dis = (max(prev[1], 0) + max(power, 0)) / 2 * hours
        chg = (max(-prev[1], 0) + max(-power, 0)) / 2 * hours
        for key, inc in (("energy_discharged", dis), ("energy_charged", chg)):
            if inc > 0:
                data[key] = round(float(data[key]) + inc, 3)
                data[f"{key}_changed"] = now

    @staticmethod
    def _reset_counter(data: dict[str, Any], key: str, now: datetime) -> None:
        if data.get(key):
            _LOGGER.debug("resetting %s (was %s Wh)", key, data.get(key))
        data[key] = 0.0
        data[f"{key}_reset"] = now

    def apply_energy_reset(self, data: dict[str, Any], now: datetime) -> bool:
        """Apply the midnight / 24 h idle policy. Returns True if anything changed."""
        changed = False
        for key in ENERGY_KEYS:
            value = data.get(key)
            if self.energy_reset == RESET_MIDNIGHT:
                start = data.get(f"{key}_reset")
                if not isinstance(start, datetime):
                    # unknown period start (first run): count from now on
                    data[f"{key}_reset"] = now
                    changed = True
                elif dt_util.as_local(start).date() < dt_util.as_local(now).date():
                    self._reset_counter(data, key, now)
                    changed = True
            elif self.energy_reset == RESET_IDLE and value:
                last = data.get(f"{key}_changed")
                if not isinstance(last, datetime):
                    data[f"{key}_changed"] = now  # start the 24 h clock
                    changed = True
                elif (now - last).total_seconds() >= IDLE_RESET:
                    self._reset_counter(data, key, now)
                    changed = True
        return changed

    @callback
    def _async_energy_tick(self, now: datetime) -> None:
        """Run the reset policy every minute, even with the scooter off."""
        if self.apply_energy_reset(self.data, dt_util.utcnow()):
            self.async_update_listeners()

    @callback
    def _push_device_info(self, data: dict[str, Any]) -> None:
        if self._device_info_pushed or not data.get("esc_firmware"):
            return
        registry = dr.async_get(self.hass)
        device = registry.async_get_device(identifiers={(DOMAIN, self.address)})
        if device is None:
            return
        registry.async_update_device(
            device.id,
            sw_version=data.get("esc_firmware"),
            hw_version=f"BLE {data.get('ble_firmware', '?')} / BMS {data.get('bms_firmware', '?')}",
            serial_number=data.get("esc_serial"),
        )
        self._device_info_pushed = True

    # ---------------------------------------------------------------- writes
    async def async_write_esc(
        self, register: int, value: int, *, require_stationary: bool = False
    ) -> None:
        """Write one 16 bit ESC register."""
        if require_stationary and abs(self.data.get("speed") or 0) >= MOVING_SPEED:
            raise HomeAssistantError("Koloběžka je v pohybu - příkaz odmítnut")
        async with self._lock:
            client = self._client
            if client is None or not client.is_connected:
                raise HomeAssistantError("Koloběžka není připojená")
            try:
                await client.write(Target.ESC, register, value.to_bytes(2, "little"))
            except ScooterError as err:
                raise HomeAssistantError(f"Zápis selhal: {err}") from err

    async def async_dump_registers(self) -> dict[str, dict[str, int]]:
        """Read every register of ESC (0x00-0xFF), BMS and BLE (0x00-0x7F)."""
        result: dict[str, dict[str, int]] = {}
        async with self._lock:
            client = self._client
            if client is None or not client.is_connected:
                raise HomeAssistantError("Koloběžka není připojená")
            for target, end in ((Target.ESC, 0x100), (Target.BMS, 0x80), (Target.BLE, 0x80)):
                words: dict[str, int] = {}
                for start in range(0, end, 16):
                    try:
                        payload = await client.read(
                            target, start, 32, timeout=1.0, retries=1
                        )
                    except (ScooterTimeout, ProtocolError):
                        if start == 0 and target is Target.BLE:
                            break  # BLE board does not answer reads at all
                        continue
                    except ScooterError as err:
                        raise HomeAssistantError(f"Čtení selhalo: {err}") from err
                    for i in range(min(16, len(payload) // 2)):
                        words[f"0x{start + i:02X}"] = int.from_bytes(
                            payload[i * 2 : i * 2 + 2], "little"
                        )
                result[target.name.lower()] = words
        return result

    async def async_read_raw(self, target: Target, register: int, length: int) -> bytes:
        """Read arbitrary registers (for the read_registers action)."""
        async with self._lock:
            client = self._client
            if client is None or not client.is_connected:
                raise HomeAssistantError("Koloběžka není připojená")
            try:
                return await client.read(target, register, length, timeout=2.0)
            except (ScooterError, ProtocolError) as err:
                raise HomeAssistantError(f"Čtení selhalo: {err}") from err
