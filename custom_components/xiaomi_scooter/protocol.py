"""Xiaomi M365 / Mi Electric Scooter Pro serial protocol (over BLE UART).

This module has no Home Assistant dependencies so it can be unit tested.

Frame formats handled here
--------------------------
* ``55 AA`` - plain frames (old BLE firmware)::

      55 AA | L | addr | cmd | arg | payload[L-2] | crc16

* ``55 AB`` + XOR obfuscation (BLE firmware 0.8.x, key read from GATT)::

      55 AB | L | xor(addr cmd arg payload 00000000) | crc16

* ``55 AB`` + AES-CCM ("MiAuth", current firmware, needs register/login)::

      55 AB | L | counter[2] | AESCCM(addr cmd arg payload rand[4]) + tag[4] | crc16

``crc16`` is ``0xFFFF xor sum(bytes between the header and the checksum)``,
little endian. Register indexes are 16-bit words, read lengths are bytes.

Protocol knowledge comes from public reverse engineering work:
CamiAlfa/M365-BLE-PROTOCOL, Informatic/py9b, etransport/ninebot-docs and
dnandha/miauth (MiAuth handshake). This is an independent implementation.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from enum import IntEnum, StrEnum
import os
import struct
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESCCM
from cryptography.hazmat.primitives.hmac import HMAC
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

# --------------------------------------------------------------------------
# GATT
# --------------------------------------------------------------------------
UART_SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
UART_TX_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # host -> scooter (write)
UART_RX_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # scooter -> host (notify)
MI_AUTH_SERVICE_UUID = "0000fe95-0000-1000-8000-00805f9b34fb"
MI_UPNP_UUID = "00000010-0000-1000-8000-00805f9b34fb"
MI_AVDTP_UUID = "00000019-0000-1000-8000-00805f9b34fb"
XOR_KEY_UUID = "00000014-0000-1000-8000-00805f9b34fb"

UART_CHUNK = 20  # bytes per GATT write, what the stock apps use


class Target(IntEnum):
    """Bus address of a request (master -> device)."""

    ESC = 0x20
    BLE = 0x21
    BMS = 0x22


REPLY_ADDR: dict[Target, int] = {Target.ESC: 0x23, Target.BLE: 0x24, Target.BMS: 0x25}

CMD_READ = 0x01
CMD_WRITE = 0x02
CMD_WRITE_NO_RESPONSE = 0x03


class Transport(StrEnum):
    """How UART frames are wrapped."""

    PLAIN = "plain"
    XOR = "xor"
    MIAUTH = "miauth"


def checksum(data: bytes) -> bytes:
    """Return the 2 byte little-endian checksum of ``data``."""
    return struct.pack("<H", (~sum(data)) & 0xFFFF)


@dataclass(frozen=True, slots=True)
class Frame:
    """A decoded UART frame."""

    addr: int
    cmd: int
    arg: int
    payload: bytes


class ProtocolError(Exception):
    """Malformed data."""


# --------------------------------------------------------------------------
# MiAuth crypto
# --------------------------------------------------------------------------
MI_SETUP_INFO = b"mible-setup-info"
MI_LOGIN_INFO = b"mible-login-info"
_DID_NONCE = bytes(range(16, 28))


def _hkdf(secret: bytes, salt: bytes | None, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=64, salt=salt, info=info).derive(secret)


def _hmac(key: bytes, data: bytes) -> bytes:
    mac = HMAC(key, hashes.SHA256())
    mac.update(data)
    return mac.finalize()


def generate_keypair() -> tuple[ec.EllipticCurvePrivateKey, bytes]:
    """Generate an ECDH key pair; returns (private key, 64 byte raw public key)."""
    priv = ec.generate_private_key(ec.SECP256R1())
    pub = priv.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return priv, pub[1:]


def compute_registration(
    private_key: ec.EllipticCurvePrivateKey, remote_pub: bytes, did: bytes
) -> tuple[bytes, bytes]:
    """Return (encrypted DID to send, 12 byte login token)."""
    if len(remote_pub) != 64:
        raise ProtocolError(f"remote public key has {len(remote_pub)} bytes")
    peer = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), b"\x04" + remote_pub
    )
    shared = private_key.exchange(ec.ECDH(), peer)
    derived = _hkdf(shared, None, MI_SETUP_INFO)
    token = derived[0:12]
    did_key = derived[28:44]
    did_ct = AESCCM(did_key, tag_length=4).encrypt(_DID_NONCE, did, b"devID")
    return did_ct, token


@dataclass(frozen=True, slots=True)
class SessionKeys:
    """Keys of one MiAuth login session."""

    dev_key: bytes
    app_key: bytes
    dev_iv: bytes
    app_iv: bytes


def compute_login(
    token: bytes, app_rand: bytes, dev_rand: bytes
) -> tuple[SessionKeys, bytes, bytes]:
    """Return (session keys, info to send, info expected from the scooter)."""
    salt = app_rand + dev_rand
    salt_inv = dev_rand + app_rand
    derived = _hkdf(token, salt, MI_LOGIN_INFO)
    keys = SessionKeys(
        dev_key=derived[0:16],
        app_key=derived[16:32],
        dev_iv=derived[32:36],
        app_iv=derived[36:40],
    )
    return keys, _hmac(keys.app_key, salt), _hmac(keys.dev_key, salt_inv)


# --------------------------------------------------------------------------
# Frame codec
# --------------------------------------------------------------------------
class FrameCodec:
    """Encode requests and reassemble/decode replies for one transport."""

    def __init__(self) -> None:
        """Start in plain mode."""
        self.transport = Transport.PLAIN
        self._xor_key = b""
        self._keys: SessionKeys | None = None
        self._counter = 0
        self._buf = bytearray()

    # -- mode switching -----------------------------------------------------
    def use_plain(self) -> None:
        """Switch to plain frames."""
        self.transport = Transport.PLAIN
        self._buf.clear()

    def use_xor(self, key: bytes) -> None:
        """Switch to XOR obfuscated frames."""
        self.transport = Transport.XOR
        self._xor_key = bytes(key)
        self._buf.clear()

    def use_miauth(self, keys: SessionKeys) -> None:
        """Switch to AES-CCM encrypted frames (after a successful login)."""
        self.transport = Transport.MIAUTH
        self._keys = keys
        self._counter = 0
        self._buf.clear()

    def reset(self) -> None:
        """Drop buffered data."""
        self._buf.clear()

    # -- helpers ------------------------------------------------------------
    def _xor(self, data: bytes) -> bytes:
        key = self._xor_key
        return bytes(b ^ key[i] if i < len(key) else b for i, b in enumerate(data))

    # -- encoding -----------------------------------------------------------
    def encode(self, addr: int, cmd: int, arg: int, payload: bytes = b"") -> bytes:
        """Build a complete frame ready to be written to the TX characteristic."""
        length = len(payload) + 2
        if length > 0xFF:
            raise ProtocolError("payload too long")
        inner = bytes([addr, cmd, arg]) + payload
        if self.transport is Transport.PLAIN:
            body = bytes([length]) + inner
            return b"\x55\xaa" + body + checksum(body)
        if self.transport is Transport.XOR:
            body = bytes([length]) + self._xor(inner + b"\x00" * 4)
            return b"\x55\xab" + body + checksum(body)
        assert self._keys is not None
        counter = struct.pack("<I", self._counter & 0xFFFFFFFF)
        self._counter += 1
        nonce = self._keys.app_iv + b"\x00" * 4 + counter
        ct = AESCCM(self._keys.app_key, tag_length=4).encrypt(
            nonce, inner + os.urandom(4), None
        )
        body = bytes([length]) + counter[:2] + ct
        return b"\x55\xab" + body + checksum(body)

    # -- decoding -----------------------------------------------------------
    def _frame_len(self, header2: int, length: int) -> int:
        if header2 == 0xAA:
            return length + 6
        if self.transport is Transport.MIAUTH:
            return length + 16
        return length + 10

    def feed(self, data: bytes) -> list[Frame]:
        """Add received bytes, return all complete and valid frames."""
        self._buf += data
        frames: list[Frame] = []
        buf = self._buf
        while True:
            start = buf.find(b"\x55")
            if start < 0:
                buf.clear()
                break
            if start:
                del buf[:start]
            if len(buf) < 3:
                break
            if buf[1] not in (0xAA, 0xAB):
                del buf[:1]
                continue
            total = self._frame_len(buf[1], buf[2])
            if len(buf) < total:
                break
            raw = bytes(buf[:total])
            if checksum(raw[2:-2]) != raw[-2:]:
                del buf[:1]  # not a real frame start, resync
                continue
            del buf[:total]
            try:
                frame = self._decode(raw)
            except (ProtocolError, InvalidTag):
                continue
            frames.append(frame)
        return frames

    def _decode(self, raw: bytes) -> Frame:
        if raw[1] == 0xAA:
            return Frame(raw[3], raw[4], raw[5], raw[6:-2])
        if self.transport is Transport.XOR:
            dec = self._xor(raw[3:-2])[:-4]
        elif self.transport is Transport.MIAUTH and self._keys is not None:
            nonce = self._keys.dev_iv + b"\x00" * 4 + raw[3:5] + b"\x00\x00"
            dec = AESCCM(self._keys.dev_key, tag_length=4).decrypt(
                nonce, raw[5:-2], None
            )[:-4]
        else:
            raise ProtocolError("encrypted frame but no keys")
        if len(dec) < 3:
            raise ProtocolError("short frame")
        return Frame(dec[0], dec[1], dec[2], dec[3:])


# --------------------------------------------------------------------------
# Register map + parsers
# --------------------------------------------------------------------------
def _u16(b: bytes, i: int) -> int:
    return struct.unpack_from("<H", b, i)[0]


def _s16(b: bytes, i: int) -> int:
    return struct.unpack_from("<h", b, i)[0]


def _u32(b: bytes, i: int) -> int:
    return struct.unpack_from("<I", b, i)[0]


def _ascii(b: bytes) -> str:
    return b.split(b"\x00", 1)[0].decode("ascii", "replace").strip()


def version_str(value: int) -> str:
    """0x0155 -> '1.5.5' (format used by ESC, BMS and BLE firmware)."""
    return f"{(value >> 8) & 0xFF}.{(value >> 4) & 0xF}.{value & 0xF}"


def decode_bms_date(value: int) -> date | None:
    """BMS manufacture date: 7 bits year-2000, 4 bits month, 5 bits day."""
    try:
        return date(2000 + (value >> 9), (value >> 5) & 0xF, value & 0x1F)
    except ValueError:
        return None


# ESC status word (0xB2 / 0x1D)
ESC_STATUS_SPEED_LIMIT = 0x0001
ESC_STATUS_LOCKED = 0x0002
ESC_STATUS_BEEP = 0x0004
ESC_STATUS_ACTIVATED = 0x0800

# BMS status word (0x30)
BMS_STATUS_CHARGING = 1 << 6
BMS_STATUS_OVERVOLTAGE = 1 << 9
BMS_STATUS_OVERHEAT = 1 << 10

ERROR_CODES: dict[int, str] = {
    10: "No communication with BLE/dashboard board",
    11: "Motor phase A current out of range",
    12: "Motor phase B current out of range",
    13: "Motor phase C current out of range",
    14: "Throttle position out of range",
    15: "Brake position out of range",
    18: "Motor hall sensor fault",
    21: "No communication with BMS",
    22: "BMS config invalid",
    23: "BMS not activated (default S/N)",
    24: "Supply voltage out of range",
    27: "ESC config invalid",
    28: "Motor overvoltage in idle",
    29: "Motor voltage out of range",
    35: "ESC not activated (default S/N)",
    39: "Battery overheat",
    40: "ESC overheat",
}


def parse_esc_serial(p: bytes) -> dict[str, Any]:
    """ESC 0x10, 14 bytes."""
    return {"esc_serial": _ascii(p[:14])}


def parse_esc_firmware(p: bytes) -> dict[str, Any]:
    """ESC 0x1A, 2 bytes."""
    return {"esc_firmware": version_str(_u16(p, 0))}


def parse_fw_versions(p: bytes) -> dict[str, Any]:
    """ESC 0x67-0x68: BMS and BLE firmware as seen by the ESC."""
    return {
        "bms_firmware": version_str(_u16(p, 0)),
        "ble_firmware": version_str(_u16(p, 2)),
        "ble_firmware_raw": _u16(p, 2),
    }


def parse_esc_quick(p: bytes) -> dict[str, Any]:
    """ESC 0xB0-0xBB 'quick' block (the one Mi Home polls)."""
    status = _u16(p, 4)
    return {
        "error_code": _u16(p, 0),
        "warning_code": _u16(p, 2),
        "esc_status": status,
        "locked": bool(status & ESC_STATUS_LOCKED),
        "speed_limited": bool(status & ESC_STATUS_SPEED_LIMIT),
        "work_mode": _u16(p, 6),
        "battery_level": _u16(p, 8),
        "speed": _s16(p, 10) / 1000,  # m/h -> km/h
        "avg_speed": _u16(p, 12) / 1000,
        "odometer": _u32(p, 14) / 1000,  # m -> km
        "trip_distance": _u16(p, 18) / 100,  # 10 m -> km
        "frame_temperature": _s16(p, 22) / 10,
    }


def parse_esc_times(p: bytes) -> dict[str, Any]:
    """ESC 0x3A-0x3B: seconds since power on, seconds ridden since power on."""
    return {"power_on_time": _u16(p, 0), "ride_time": _u16(p, 2)}


def parse_esc_range(p: bytes) -> dict[str, Any]:
    """ESC 0x25: estimated remaining range."""
    return {"remaining_range": _u16(p, 0) / 100}


def parse_esc_totals(p: bytes) -> dict[str, Any]:
    """ESC 0x32-0x35: lifetime power-on and riding time in seconds."""
    return {"total_power_on_time": _u32(p, 0), "total_ride_time": _u32(p, 4)}


def parse_esc_voltage(p: bytes) -> dict[str, Any]:
    """ESC 0x47: supply voltage as measured by the ESC."""
    return {"esc_voltage": _u16(p, 0) / 100}


def parse_esc_eco(p: bytes) -> dict[str, Any]:
    """ESC 0x75: energy saving (ECO) mode - documented for M365."""
    raw = _u16(p, 0)
    return {"eco_mode": raw != 0 if raw in (0, 1) else None, "eco_mode_raw": raw}


def parse_esc_settings(p: bytes) -> dict[str, Any]:
    """ESC 0x7B-0x7D: KERS level, cruise control, tail light."""
    return {
        "kers": _u16(p, 0),
        "cruise_control": _u16(p, 2) != 0,
        "tail_light": _u16(p, 4) != 0,
    }


def parse_bms_info(p: bytes) -> dict[str, Any]:
    """BMS 0x10-0x18: serial, firmware, design capacity."""
    return {
        "bms_serial": _ascii(p[:14]),
        "bms_firmware": version_str(_u16(p, 14)),
        "design_capacity": _u16(p, 16),
    }


def parse_bms_stats(p: bytes) -> dict[str, Any]:
    """BMS 0x19-0x20: actual capacity, cycles, charge count, manufacture date."""
    return {
        "full_capacity": _u16(p, 0),
        "cycles": _u16(p, 4),
        "charge_count": _u16(p, 6),
        "manufacture_date": decode_bms_date(_u16(p, 14)),
    }


def parse_bms_live(p: bytes) -> dict[str, Any]:
    """BMS 0x30-0x36: status, capacity, %, current, voltage, temps, balancing."""
    status = _u16(p, 0)
    balance = _u16(p, 12)
    return {
        "bms_status": status,
        "bms_charging_flag": bool(status & BMS_STATUS_CHARGING),
        "bms_overvoltage": bool(status & BMS_STATUS_OVERVOLTAGE),
        "bms_overheat": bool(status & BMS_STATUS_OVERHEAT),
        "remaining_capacity": _u16(p, 2),
        "bms_battery_level": _u16(p, 4),
        "battery_current": _s16(p, 6) / 100,  # + discharging, - charging
        "battery_voltage": _u16(p, 8) / 100,
        "battery_temperature_1": p[10] - 20,
        "battery_temperature_2": p[11] - 20,
        "balancing": balance != 0,
        "balancing_bits": balance,
    }


def parse_bms_health(p: bytes) -> dict[str, Any]:
    """BMS 0x3B: health in %."""
    return {"bms_health": _u16(p, 0)}


CELL_COUNT = 10


def parse_bms_cells(p: bytes) -> dict[str, Any]:
    """BMS 0x40-0x49: cell voltages in mV."""
    out: dict[str, Any] = {}
    for i in range(min(CELL_COUNT, len(p) // 2)):
        mv = _u16(p, i * 2)
        out[f"cell_{i + 1}"] = mv / 1000 if 0 < mv < 6000 else None
    return out


@dataclass(frozen=True, slots=True)
class ReadBlock:
    """One register block that is polled.

    ``every``: 0 = once per connection, N = every N-th poll (poll 0 included).
    """

    name: str
    target: Target
    register: int
    length: int
    parse: Callable[[bytes], dict[str, Any]]
    every: int = 1


POLL_BLOCKS: tuple[ReadBlock, ...] = (
    # static - once per connection
    ReadBlock("esc_serial", Target.ESC, 0x10, 14, parse_esc_serial, 0),
    ReadBlock("esc_firmware", Target.ESC, 0x1A, 2, parse_esc_firmware, 0),
    ReadBlock("fw_versions", Target.ESC, 0x67, 4, parse_fw_versions, 0),
    ReadBlock("bms_info", Target.BMS, 0x10, 18, parse_bms_info, 0),
    # live
    ReadBlock("esc_quick", Target.ESC, 0xB0, 32, parse_esc_quick),
    ReadBlock("bms_live", Target.BMS, 0x30, 14, parse_bms_live),
    ReadBlock("bms_cells", Target.BMS, 0x40, 2 * CELL_COUNT, parse_bms_cells),
    ReadBlock("esc_times", Target.ESC, 0x3A, 4, parse_esc_times),
    ReadBlock("esc_range", Target.ESC, 0x25, 2, parse_esc_range),
    ReadBlock("esc_settings", Target.ESC, 0x7B, 6, parse_esc_settings),
    ReadBlock("esc_eco", Target.ESC, 0x75, 2, parse_esc_eco),
    # slow
    ReadBlock("esc_totals", Target.ESC, 0x32, 8, parse_esc_totals, 6),
    ReadBlock("esc_voltage", Target.ESC, 0x47, 2, parse_esc_voltage, 3),
    ReadBlock("bms_stats", Target.BMS, 0x19, 16, parse_bms_stats, 30),
    ReadBlock("bms_health", Target.BMS, 0x3B, 2, parse_bms_health, 30),
)

# Writable ESC registers (16 bit little endian values)
REG_LOCK = 0x70  # write 1 -> lock
REG_UNLOCK = 0x71  # write 1 -> unlock
REG_POWER_OFF = 0x79  # write 1 -> power off
REG_ECO = 0x75  # 0 off, 1 on (energy saving mode)
REG_KERS = 0x7B  # 0 weak, 1 medium, 2 strong
REG_CRUISE = 0x7C  # 0 off, 1 on
REG_TAIL_LIGHT = 0x7D  # 0 off, 2 on

KERS_LEVELS = ("weak", "medium", "strong")
