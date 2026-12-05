"""A software M365 scooter (plain + MiAuth) and a fake BleakClient for tests.

The device side of MiAuth is implemented independently from the client code
(following the published protocol description), so a passing handshake is a
meaningful consistency check of the client state machine.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import os
import struct
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESCCM
from cryptography.hazmat.primitives.hmac import HMAC
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

UART_SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
UART_TX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
UART_RX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
MI_SERVICE = "0000fe95-0000-1000-8000-00805f9b34fb"
UPNP = "00000010-0000-1000-8000-00805f9b34fb"
AVDTP = "00000019-0000-1000-8000-00805f9b34fb"
KEY = "00000014-0000-1000-8000-00805f9b34fb"

RCV_RDY = bytes.fromhex("00000101")
RCV_OK = bytes.fromhex("00000100")


def _ck(data: bytes) -> bytes:
    return struct.pack("<H", (~sum(data)) & 0xFFFF)


def _hkdf(secret: bytes, salt: bytes | None, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=64, salt=salt, info=info).derive(secret)


def _hmac(key: bytes, data: bytes) -> bytes:
    h = HMAC(key, hashes.SHA256())
    h.update(data)
    return h.finalize()


class FakeChar:
    """GATT characteristic."""

    def __init__(self, uuid: str, props: list[str]) -> None:
        self.uuid = uuid
        self.properties = props


class FakeService:
    """GATT service."""

    def __init__(self, uuid: str, chars: list[FakeChar]) -> None:
        self.uuid = uuid
        self.characteristics = chars


class FakeServices:
    """Iterable GATT table like BleakGATTServiceCollection."""

    def __init__(self, chars: dict[str, FakeChar], mi_service: bool) -> None:
        self._chars = chars
        uart = [c for u, c in chars.items() if u in (UART_TX, UART_RX)]
        mi = [c for u, c in chars.items() if u in (UPNP, AVDTP, KEY)]
        self._services = [FakeService(UART_SERVICE, uart)]
        if mi_service:
            self._services.append(FakeService(MI_SERVICE, mi))

    def __iter__(self):
        return iter(self._services)

    def get_characteristic(self, uuid: str) -> FakeChar | None:
        return self._chars.get(uuid)


def default_esc_regs() -> bytearray:
    """ESC register file of a scooter standing still, 61 %."""
    regs = bytearray(512)

    def w16(reg: int, val: int) -> None:
        struct.pack_into("<H", regs, reg * 2, val & 0xFFFF)

    regs[0x10 * 2 : 0x10 * 2 + 14] = b"16133/00112233"
    w16(0x1A, 0x0155)  # DRV 1.5.5
    w16(0x25, 1830)  # 18.3 km
    struct.pack_into("<I", regs, 0x32 * 2, 360000)  # total power on
    struct.pack_into("<I", regs, 0x34 * 2, 180000)  # total ride
    w16(0x3A, 635)
    w16(0x3B, 10)
    w16(0x47, 4105)
    w16(0x67, 0x0134)  # BMS fw via ESC
    w16(0x68, 0x0090)  # BLE 0.9.0
    w16(0x7B, 1)  # KERS medium
    w16(0x7C, 0)
    w16(0x7D, 2)
    w16(0xB4, 61)
    w16(0xB5, 18500)  # 18.5 km/h
    w16(0xB6, 18000)
    struct.pack_into("<I", regs, 0xB7 * 2, 1234567)  # 1234.567 km
    w16(0xB9, 5)
    w16(0xBA, 636)
    w16(0xBB, 280)
    return regs


def default_bms_regs() -> bytearray:
    """BMS register file of a pack that is being charged."""
    regs = bytearray(512)

    def w16(reg: int, val: int) -> None:
        struct.pack_into("<H", regs, reg * 2, val & 0xFFFF)

    regs[0x10 * 2 : 0x10 * 2 + 14] = b"3LABATTTEST001"
    w16(0x17, 0x0134)
    w16(0x18, 12400)
    w16(0x19, 11000)
    w16(0x1B, 42)
    w16(0x1C, 120)
    w16(0x20, 0x22A2)  # 2017-05-02
    w16(0x30, 1 | 1 << 6)  # config valid + charging
    w16(0x31, 7734)
    w16(0x32, 62)
    struct.pack_into("<h", regs, 0x33 * 2, -150)  # -1.50 A (charging)
    w16(0x34, 4105)  # 41.05 V
    regs[0x35 * 2] = 49  # 29 °C
    regs[0x35 * 2 + 1] = 48  # 28 °C
    w16(0x3B, 97)
    for i in range(10):
        w16(0x40 + i, 4100 + i)
    return regs


class FakeScooter:
    """Device side."""

    def __init__(
        self,
        *,
        transport: str = "plain",
        did: bytes = b"blt.4.18n58266kgg00\x00",
        token: bytes | None = None,
        button_presses_needed: int = 0,
        bound: bool = True,
    ) -> None:
        self.transport = transport
        self.did = did if bound else b"\x00" * 20
        self.token = token
        self.button_presses_needed = button_presses_needed
        self.esc = default_esc_regs()
        self.bms = default_bms_regs()
        self.writes: list[tuple[int, int, bytes]] = []
        self.connections = 0
        self._notify: dict[str, Callable[[Any, bytearray], None]] = {}
        self._rx_buf = bytearray()
        self._keys: dict[str, bytes] | None = None
        self._dev_counter = 0
        self._inbox: asyncio.Queue[tuple[str, bytes]] | None = None
        self._auth_task: asyncio.Task | None = None
        self.silent = False  # ignore everything (scooter off)
        self.drop_on_plain = False  # MiAuth fw that disconnects on plain frames
        self.legacy_mi_service = False  # fe95 with 0x0014 key char, still plain
        self.client: FakeBleakClient | None = None

    # -- connection lifecycle ----------------------------------------------
    def on_connect(self) -> None:
        """New GATT connection."""
        self.connections += 1
        self._notify.clear()
        self._rx_buf.clear()
        self._keys = None
        self._inbox = asyncio.Queue()
        if self.transport == "miauth":
            self._auth_task = asyncio.get_running_loop().create_task(self._auth_loop())

    def on_disconnect(self) -> None:
        """GATT connection closed."""
        if self._auth_task:
            self._auth_task.cancel()
            self._auth_task = None

    def services(self) -> FakeServices:
        """GATT table."""
        chars = {
            UART_TX: FakeChar(UART_TX, ["write", "write-without-response"]),
            UART_RX: FakeChar(UART_RX, ["notify"]),
        }
        if self.transport == "miauth":
            chars[UPNP] = FakeChar(UPNP, ["write-without-response", "notify"])
            chars[AVDTP] = FakeChar(AVDTP, ["write-without-response", "notify"])
        if self.legacy_mi_service:
            chars[UPNP] = FakeChar(UPNP, ["write"])
            chars[KEY] = FakeChar(KEY, ["read", "write"])
        return FakeServices(
            chars, self.transport == "miauth" or self.legacy_mi_service
        )

    def _send(self, uuid: str, data: bytes) -> None:
        cb = self._notify.get(uuid)
        if cb is not None:
            asyncio.get_running_loop().call_soon(cb, None, bytearray(data))

    # -- writes from the client --------------------------------------------
    def on_write(self, uuid: str, data: bytes) -> None:
        """Data written by the client."""
        if self.silent:
            return
        if uuid == UART_TX:
            self._rx_buf += data
            self._process_uart()
        elif uuid in (UPNP, AVDTP) and self._inbox is not None:
            self._inbox.put_nowait(("upnp" if uuid == UPNP else "avdtp", bytes(data)))

    # -- UART ----------------------------------------------------------------
    def _process_uart(self) -> None:
        buf = self._rx_buf
        while len(buf) >= 3:
            if buf[0] != 0x55:
                del buf[:1]
                continue
            enc = buf[1] == 0xAB
            total = buf[2] + (16 if enc else 6)
            if len(buf) < total:
                return
            raw = bytes(buf[:total])
            del buf[:total]
            assert _ck(raw[2:-2]) == raw[-2:], "bad checksum from client"
            if enc:
                if self._keys is None:
                    continue  # not logged in - real scooter ignores it
                nonce = self._keys["app_iv"] + b"\x00" * 4 + raw[3:5] + b"\x00\x00"
                inner = AESCCM(self._keys["app_key"], tag_length=4).decrypt(
                    nonce, raw[5:-2], None
                )[:-4]
            else:
                if self.transport == "miauth":
                    if self.drop_on_plain and self.client is not None:
                        asyncio.get_running_loop().call_soon(self.client.drop)
                    continue  # plain frames ignored by MiAuth firmware
                inner = raw[3:-2]
            self._handle(inner[0], inner[1], inner[2], inner[3:])

    def _handle(self, addr: int, cmd: int, arg: int, payload: bytes) -> None:
        regs = {0x20: self.esc, 0x22: self.bms}.get(addr)
        if regs is None:
            return
        if cmd == 0x01:
            length = payload[0]
            data = bytes(regs[arg * 2 : arg * 2 + length])
            self._reply(addr + 3, 0x01, arg, data)
        elif cmd == 0x03:
            self.writes.append((addr, arg, payload))
            if addr == 0x20 and arg == 0x70:
                struct.pack_into("<H", self.esc, 0xB2 * 2, 0x0002)
            elif addr == 0x20 and arg == 0x71:
                struct.pack_into("<H", self.esc, 0xB2 * 2, 0x0000)
            else:
                regs[arg * 2 : arg * 2 + len(payload)] = payload

    def _reply(self, addr: int, cmd: int, arg: int, data: bytes) -> None:
        length = len(data) + 2
        inner = bytes([addr, cmd, arg]) + data
        if self._keys is not None:
            ctr = struct.pack("<H", self._dev_counter)
            self._dev_counter += 1
            nonce = self._keys["dev_iv"] + b"\x00" * 4 + ctr + b"\x00\x00"
            ct = AESCCM(self._keys["dev_key"], tag_length=4).encrypt(
                nonce, inner + os.urandom(4), None
            )
            body = bytes([length]) + ctr + ct
            frame = b"\x55\xab" + body + _ck(body)
        else:
            body = bytes([length]) + inner
            frame = b"\x55\xaa" + body + _ck(body)
        # deliver in 20 byte notifications like the real thing
        for i in range(0, len(frame), 20):
            self._send(UART_RX, frame[i : i + 20])

    # -- MiAuth device side ------------------------------------------------
    async def _get(self, src: str) -> bytes:
        assert self._inbox is not None
        while True:
            s, data = await self._inbox.get()
            if s == src:
                return data

    async def _dev_send_parcel(self, typ: int, data: bytes) -> None:
        count = (len(data) + 17) // 18
        self._send(AVDTP, bytes([0, 0, 0, typ, count & 0xFF, count >> 8]))
        assert await self._get("avdtp") == RCV_RDY
        for idx in range(count):
            chunk = data[idx * 18 : idx * 18 + 18]
            self._send(AVDTP, (idx + 1).to_bytes(2, "little") + chunk)
        assert await self._get("avdtp") == RCV_OK

    async def _dev_recv_parcel(self, header: bytes) -> bytes:
        got = await self._get("avdtp")
        assert got == header, f"expected {header.hex()} got {got.hex()}"
        count = header[4] | header[5] << 8
        self._send(AVDTP, RCV_RDY)
        out = bytearray()
        for _ in range(count):
            frame = await self._get("avdtp")
            out += frame[2:]
        self._send(AVDTP, RCV_OK)
        return bytes(out)

    async def _auth_loop(self) -> None:
        assert self._inbox is not None
        priv = ec.generate_private_key(ec.SECP256R1())
        pub = priv.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        )[1:]
        pending_token = None
        while True:
            src, msg = await self._inbox.get()
            if src != "upnp":
                continue
            if msg == bytes.fromhex("a2000000"):  # GET_INFO
                if self.button_presses_needed > 0:
                    # beep and wait for the button; ignore this session
                    self.button_presses_needed -= 1
                    continue
                await self._dev_send_parcel(0x00, b"\x01\x00\x00\x00" + self.did)
            elif msg == bytes.fromhex("15000000"):  # SET_KEY
                app_pub = await self._dev_recv_parcel(bytes.fromhex("000000030400"))
                await self._dev_send_parcel(0x03, pub)
                peer = ec.EllipticCurvePublicKey.from_encoded_point(
                    ec.SECP256R1(), b"\x04" + app_pub[:64]
                )
                derived = _hkdf(priv.exchange(ec.ECDH(), peer), None, b"mible-setup-info")
                did_ct = await self._dev_recv_parcel(bytes.fromhex("000000000200"))
                did = AESCCM(derived[28:44], tag_length=4).decrypt(
                    bytes(range(16, 28)), did_ct[:24], b"devID"
                )
                pending_token = derived[:12] if did == self.did else None
            elif msg == bytes.fromhex("13000000"):  # AUTH
                if pending_token is not None:
                    self.token = pending_token
                    self._send(UPNP, bytes.fromhex("11000000"))
                else:
                    self._send(UPNP, bytes.fromhex("12000000"))
            elif msg == bytes.fromhex("24000000"):  # LOGIN
                app_rand = await self._dev_recv_parcel(bytes.fromhex("0000000b0100"))
                app_rand = app_rand[:16]
                dev_rand = os.urandom(16)
                await self._dev_send_parcel(0x0D, dev_rand)
                token = self.token or b"\x00" * 12
                derived = _hkdf(token, app_rand + dev_rand, b"mible-login-info")
                keys = {
                    "dev_key": derived[0:16],
                    "app_key": derived[16:32],
                    "dev_iv": derived[32:36],
                    "app_iv": derived[36:40],
                }
                await self._dev_send_parcel(
                    0x0C, _hmac(keys["dev_key"], dev_rand + app_rand)
                )
                app_info = await self._dev_recv_parcel(bytes.fromhex("0000000a0200"))
                if app_info[:32] == _hmac(keys["app_key"], app_rand + dev_rand):
                    self._keys = keys
                    self._dev_counter = 0
                    self._send(UPNP, bytes.fromhex("21000000"))
                else:
                    self._send(UPNP, bytes.fromhex("23000000"))


class FakeBleakClient:
    """Enough of BleakClient for ScooterClient."""

    def __init__(self, scooter: FakeScooter, disconnected_callback=None) -> None:
        self._scooter = scooter
        self._connected = True
        self._disconnected_callback = disconnected_callback
        self.services = scooter.services()
        scooter.client = self
        scooter.on_connect()

    @property
    def is_connected(self) -> bool:
        """Link state."""
        return self._connected

    async def start_notify(self, char: FakeChar, cb) -> None:
        """Subscribe."""
        self._scooter._notify[char.uuid] = cb

    async def write_gatt_char(
        self, char: FakeChar, data: bytes, response: bool = False
    ) -> None:
        """Write."""
        if not self._connected:
            raise EOFError("not connected")
        self._scooter.on_write(char.uuid, bytes(data))

    async def read_gatt_char(self, char: FakeChar) -> bytes:
        """Read."""
        return b""

    async def disconnect(self) -> None:
        """Disconnect."""
        if self._connected:
            self._connected = False
            self._scooter.on_disconnect()
            if self._disconnected_callback:
                self._disconnected_callback(self)

    def drop(self) -> None:
        """Simulate the scooter being switched off."""
        if not self._connected:
            return
        self._connected = False
        self._scooter.on_disconnect()
        if self._disconnected_callback:
            self._disconnected_callback(self)


def make_connect_fn(
    scooter: FakeScooter, clients: list[FakeBleakClient] | None = None
):
    """Replacement for client._default_connect."""

    async def _connect(device, disconnected_callback, *args):
        client = FakeBleakClient(scooter, disconnected_callback)
        if clients is not None:
            clients.append(client)
        return client

    return _connect
