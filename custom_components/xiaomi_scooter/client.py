"""BLE client for Xiaomi M365 / Mi Scooter Pro.

Handles the GATT connection, transport detection (plain / XOR / MiAuth),
the MiAuth register + login handshakes and register read/write requests.
No Home Assistant imports here so it can be tested with a fake BleakClient.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import os
from typing import Any

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from .protocol import (
    CMD_READ,
    CMD_WRITE_NO_RESPONSE,
    MI_AUTH_SERVICE_UUID,
    MI_AVDTP_UUID,
    MI_UPNP_UUID,
    REPLY_ADDR,
    UART_CHUNK,
    UART_RX_UUID,
    UART_TX_UUID,
    XOR_KEY_UUID,
    FrameCodec,
    ProtocolError,
    Target,
    Transport,
    compute_login,
    compute_registration,
    generate_keypair,
)

_LOGGER = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# MiAuth control messages (UPNP = 0x0010, AVDTP = 0x0019 characteristic)
# ---------------------------------------------------------------------------
CMD_GET_INFO = bytes.fromhex("a2000000")
CMD_SET_KEY = bytes.fromhex("15000000")
CMD_LOGIN = bytes.fromhex("24000000")
CMD_AUTH = bytes.fromhex("13000000")
CMD_SEND_DATA = bytes.fromhex("000000030400")
CMD_SEND_DID = bytes.fromhex("000000000200")
CMD_SEND_KEY = bytes.fromhex("0000000b0100")
CMD_SEND_INFO = bytes.fromhex("0000000a0200")
RCV_RDY = bytes.fromhex("00000101")
RCV_OK = bytes.fromhex("00000100")
RCV_TOUT = bytes.fromhex("000001050100")
RCV_ERR = bytes.fromhex("000001050300")
CFM_REGISTER_OK = bytes.fromhex("11000000")
CFM_REGISTER_ERR = bytes.fromhex("12000000")
CFM_LOGIN_OK = bytes.fromhex("21000000")
CFM_LOGIN_ERR = bytes.fromhex("23000000")
AUTH_ERRORS = {bytes([b, 0, 0, 0]) for b in (0xE0, 0xE1, 0xE2, 0xE3)}

PARCEL_CHUNK = 18
RX_LOG_SIZE = 16


def _find_char(services: Any, uuid: str) -> BleakGATTCharacteristic | None:
    """First characteristic with this UUID (bleak raises on duplicates)."""
    uuid = uuid.lower()
    try:
        for service in services:
            for char in service.characteristics:
                if str(char.uuid).lower() == uuid:
                    return char
    except TypeError:  # collection not iterable (test doubles)
        return services.get_characteristic(uuid)
    return None


def _gatt_summary(services: Any) -> str:
    """Compact GATT table for diagnostics."""
    parts: list[str] = []
    try:
        for service in services:
            chars = ",".join(
                f"{str(c.uuid)[:8]}[{'/'.join(c.properties)}]"
                for c in service.characteristics
            )
            parts.append(f"{str(service.uuid)[:8]}:{chars}")
    except TypeError:
        return "?"
    return " | ".join(parts)


class ScooterError(Exception):
    """Base error."""


class ScooterConnectionError(ScooterError):
    """Could not connect / connection lost."""


class ScooterTimeout(ScooterError):
    """No reply from the scooter."""


class AuthRequired(ScooterError):
    """Scooter uses MiAuth encryption and no token is configured."""


class InvalidAuth(ScooterError):
    """Scooter rejected the token."""


class MiAuthError(ScooterError):
    """MiAuth handshake failed (not necessarily a bad token)."""


class MiAuthTimeout(MiAuthError):
    """Scooter stopped answering during the handshake (e.g. waits for button)."""


class NotBound(MiAuthError):
    """Scooter has no DID (was never paired with Mi Home)."""


ConnectFn = Callable[
    [BLEDevice, Callable[[BleakClient], None]], Awaitable[BleakClient]
]

BLEAK_EXCEPTIONS = (BleakError, EOFError, OSError, asyncio.TimeoutError)


async def _default_connect(
    device: BLEDevice,
    disconnected_callback: Callable[[BleakClient], None],
    ble_device_callback: Callable[[], BLEDevice] | None = None,
) -> BleakClient:
    # Imported lazily so unit tests don't need the package.
    from bleak_retry_connector import (  # noqa: PLC0415
        BleakClientWithServiceCache,
        establish_connection,
    )

    return await establish_connection(
        BleakClientWithServiceCache,
        device,
        device.name or device.address,
        disconnected_callback=disconnected_callback,
        max_attempts=3,
        ble_device_callback=ble_device_callback,
    )


class _AuthChannel:
    """Queues for notifications of the two MiAuth characteristics."""

    def __init__(self, rx_log: Callable[[str, bytes], None] | None = None) -> None:
        self.rx_log = rx_log
        self.upnp: asyncio.Queue[bytes] = asyncio.Queue()
        self.avdtp: asyncio.Queue[bytes] = asyncio.Queue()
        self.error: bytes | None = None

    def on_upnp(self, _char: Any, data: bytearray) -> None:
        data = bytes(data)
        _LOGGER.debug("UPNP <- %s", data.hex())
        if self.rx_log is not None:
            self.rx_log("upnp", data)
        if data in AUTH_ERRORS:
            self.error = data
            self.avdtp.put_nowait(b"")  # wake up a waiting reader
        self.upnp.put_nowait(data)

    def on_avdtp(self, _char: Any, data: bytearray) -> None:
        data = bytes(data)
        _LOGGER.debug("AVDTP <- %s", data.hex())
        if self.rx_log is not None:
            self.rx_log("avdtp", data)
        self.avdtp.put_nowait(data)


class ScooterClient:
    """One BLE connection to a scooter."""

    def __init__(
        self,
        device: BLEDevice,
        *,
        token: bytes | None = None,
        disconnected_callback: Callable[[], None] | None = None,
        ble_device_callback: Callable[[], BLEDevice] | None = None,
        connect_fn: ConnectFn | None = None,
        step_timeout: float = 5.0,
    ) -> None:
        """Init; call ``connect()`` and ``authenticate()`` afterwards."""
        self._device = device
        self._token = token
        self._on_disconnect_cb = disconnected_callback
        self._ble_device_callback = ble_device_callback
        self._connect_fn = connect_fn
        self._step_timeout = step_timeout

        self._client: BleakClient | None = None
        self._codec = FrameCodec()
        self._tx: BleakGATTCharacteristic | None = None
        self._rx: BleakGATTCharacteristic | None = None
        self._upnp: BleakGATTCharacteristic | None = None
        self._avdtp: BleakGATTCharacteristic | None = None
        self._xor_char: BleakGATTCharacteristic | None = None
        self._auth: _AuthChannel | None = None
        self._pending: tuple[int, int, asyncio.Future[bytes]] | None = None
        self._io_lock = asyncio.Lock()
        self._expected_disconnect = False
        self._has_mi_service = False
        self.gatt_summary = ""
        self.rx_log: list[str] = []  # first notifications, for diagnostics

    # ------------------------------------------------------------------ props
    @property
    def is_connected(self) -> bool:
        """Return True while the GATT link is up."""
        return self._client is not None and self._client.is_connected

    @property
    def transport(self) -> Transport:
        """Transport currently used for UART frames."""
        return self._codec.transport

    @property
    def has_miauth(self) -> bool:
        """Scooter exposes the Mi authentication characteristics."""
        return self._upnp is not None and self._avdtp is not None

    @property
    def has_mi_service(self) -> bool:
        """Scooter exposes the Mi (0xFE95) service at all."""
        return self._has_mi_service or self.has_miauth

    def _log_rx(self, source: str, data: bytes) -> None:
        if len(self.rx_log) < RX_LOG_SIZE:
            self.rx_log.append(f"{source}:{data.hex()}")

    def diagnostics(self) -> str:
        """One line describing what we saw - for error messages / logs."""
        rx = " ".join(self.rx_log) if self.rx_log else "nothing"
        return f"GATT: {self.gatt_summary or '?'} ; received: {rx}"

    @property
    def has_xor_key(self) -> bool:
        """Scooter exposes the legacy XOR key characteristic."""
        return self._xor_char is not None

    # ------------------------------------------------------------ connection
    def _handle_disconnect(self, _client: BleakClient) -> None:
        if not self._expected_disconnect:
            _LOGGER.debug("%s: disconnected", self._device.address)
        self._fail_pending(ScooterConnectionError("disconnected"))
        if self._on_disconnect_cb:
            self._on_disconnect_cb()

    async def connect(self) -> None:
        """Open the GATT connection and subscribe to the UART."""
        self._expected_disconnect = False
        try:
            if self._connect_fn is not None:
                client = await self._connect_fn(self._device, self._handle_disconnect)
            else:
                client = await _default_connect(
                    self._device, self._handle_disconnect, self._ble_device_callback
                )
        except BLEAK_EXCEPTIONS as err:
            raise ScooterConnectionError(str(err) or type(err).__name__) from err
        self._client = client
        services = client.services
        self.gatt_summary = _gatt_summary(services)
        _LOGGER.debug("%s: GATT %s", self._device.address, self.gatt_summary)
        self._tx = _find_char(services, UART_TX_UUID)
        self._rx = _find_char(services, UART_RX_UUID)
        self._upnp = _find_char(services, MI_UPNP_UUID)
        self._avdtp = _find_char(services, MI_AVDTP_UUID)
        self._xor_char = _find_char(services, XOR_KEY_UUID)
        try:
            self._has_mi_service = any(
                str(svc.uuid).lower() == MI_AUTH_SERVICE_UUID for svc in services
            )
        except TypeError:
            self._has_mi_service = False
        if self._tx is None or self._rx is None:
            await self.disconnect()
            raise ScooterConnectionError("UART service not found - not a M365 scooter?")
        try:
            await client.start_notify(self._rx, self._on_uart)
        except BLEAK_EXCEPTIONS as err:
            await self.disconnect()
            raise ScooterConnectionError(f"start_notify failed: {err}") from err

    async def disconnect(self) -> None:
        """Close the connection."""
        self._expected_disconnect = True
        client, self._client = self._client, None
        self._fail_pending(ScooterConnectionError("disconnected"))
        self._codec = FrameCodec()
        if client is not None:
            try:
                await client.disconnect()
            except BLEAK_EXCEPTIONS as err:  # pragma: no cover - best effort
                _LOGGER.debug("disconnect error: %s", err)

    # ------------------------------------------------------------- low level
    async def _write(self, char: BleakGATTCharacteristic, data: bytes) -> None:
        if self._client is None:
            raise ScooterConnectionError("not connected")
        response = "write-without-response" not in char.properties
        try:
            await self._client.write_gatt_char(char, data, response=response)
        except BLEAK_EXCEPTIONS as err:
            raise ScooterConnectionError(f"write failed: {err}") from err

    async def _write_uart(self, frame: bytes) -> None:
        assert self._tx is not None
        _LOGGER.debug("UART -> %s", frame.hex())
        for i in range(0, len(frame), UART_CHUNK):
            await self._write(self._tx, frame[i : i + UART_CHUNK])

    def _on_uart(self, _char: Any, data: bytearray) -> None:
        _LOGGER.debug("UART <- %s", bytes(data).hex())
        self._log_rx("uart", bytes(data))
        for frame in self._codec.feed(bytes(data)):
            pending = self._pending
            if (
                pending is not None
                and frame.addr == pending[0]
                and frame.cmd == CMD_READ
                and frame.arg == pending[1]
                and not pending[2].done()
            ):
                pending[2].set_result(frame.payload)

    def _fail_pending(self, err: Exception) -> None:
        if self._pending is not None and not self._pending[2].done():
            self._pending[2].set_exception(err)

    # ------------------------------------------------------------- requests
    async def read(
        self,
        target: Target,
        register: int,
        length: int,
        *,
        timeout: float = 1.5,
        retries: int = 1,
    ) -> bytes:
        """Read ``length`` bytes starting at 16-bit register ``register``."""
        async with self._io_lock:
            loop = asyncio.get_running_loop()
            for _attempt in range(retries + 1):
                if not self.is_connected:
                    raise ScooterConnectionError("not connected")
                fut: asyncio.Future[bytes] = loop.create_future()
                self._pending = (REPLY_ADDR[target], register, fut)
                try:
                    await self._write_uart(
                        self._codec.encode(target, CMD_READ, register, bytes([length]))
                    )
                    payload = await asyncio.wait_for(fut, timeout)
                except TimeoutError:
                    continue
                finally:
                    self._pending = None
                if len(payload) < length:
                    raise ProtocolError(
                        f"short reply for {target.name}:{register:#04x}: "
                        f"{len(payload)} < {length}"
                    )
                return payload
        raise ScooterTimeout(f"no reply for {target.name}:{register:#04x}")

    async def write(self, target: Target, register: int, payload: bytes) -> None:
        """Write registers (no response expected)."""
        async with self._io_lock:
            await self._write_uart(
                self._codec.encode(target, CMD_WRITE_NO_RESPONSE, register, payload)
            )
            await asyncio.sleep(0.2)

    # ------------------------------------------------------ transport setup
    async def detect_transport(self) -> Transport:
        """Figure out which transport the scooter speaks (codec stays plain).

        MiAuth firmware ignores plain frames (or drops the connection), so a
        failed plain probe on a scooter with the Mi service means MiAuth.
        """
        try:
            await self.read(Target.ESC, 0x1A, 2, timeout=2.0, retries=2)
        except (ScooterTimeout, ScooterConnectionError) as err:
            if self.has_mi_service:
                _LOGGER.debug("plain probe failed (%s) -> MiAuth", err)
                return Transport.MIAUTH
            raise
        # Plain frames work. Many BLE 0.8x/0.9x firmwares keep answering plain
        # requests for everything, so only fall back to the XOR scheme when a
        # real data block (the one Mi Home polls) gets no plain answer.
        for target, register, length in ((Target.ESC, 0xB0, 0x20), (Target.BMS, 0x30, 14)):
            try:
                await self.read(target, register, length, timeout=2.0, retries=1)
            except ScooterTimeout:
                _LOGGER.debug(
                    "plain read of %s:%#04x failed", target.name, register
                )
                break
        else:
            return Transport.PLAIN
        if self.has_xor_key:
            return Transport.XOR
        return Transport.PLAIN

    async def authenticate(self) -> Transport:
        """Prepare the transport after ``connect()``.

        With a token: MiAuth login. Without: plain / XOR, detected on every
        connect (cheap, and survives firmware updates). Raises AuthRequired if
        the scooter needs MiAuth but no token is configured.
        """
        if self._token:
            await self.login(self._token)
            return Transport.MIAUTH
        transport = await self.detect_transport()
        if transport is Transport.MIAUTH:
            raise AuthRequired("scooter requires MiAuth registration")
        if transport is Transport.XOR:
            await self._setup_xor()
        return transport

    async def _setup_xor(self) -> None:
        if self._client is None or self._xor_char is None:
            raise ScooterConnectionError("XOR key characteristic missing")
        try:
            key = bytes(await self._client.read_gatt_char(self._xor_char))
        except BLEAK_EXCEPTIONS as err:
            raise ScooterConnectionError(f"reading key failed: {err}") from err
        self._codec.use_xor(key)
        # The rest of the key is recovered from a BMS register read (py9b trick)
        try:
            extra = await self.read(Target.BMS, 0x50, 0x20)
        except ScooterTimeout:
            self._codec.use_plain()
            raise
        self._codec.use_xor(key + extra[9:])

    # --------------------------------------------------------------- MiAuth
    async def _auth_start(self) -> _AuthChannel:
        if self._client is None:
            raise ScooterConnectionError("not connected")
        if not self.has_miauth:
            raise MiAuthError("scooter has no Mi authentication service")
        if self._auth is None:
            self._auth = _AuthChannel(self._log_rx)
            try:
                await self._client.start_notify(self._upnp, self._auth.on_upnp)
                await self._client.start_notify(self._avdtp, self._auth.on_avdtp)
            except BLEAK_EXCEPTIONS as err:
                self._auth = None
                raise ScooterConnectionError(f"start_notify failed: {err}") from err
        # drop stale messages
        for q in (self._auth.upnp, self._auth.avdtp):
            while not q.empty():
                q.get_nowait()
        self._auth.error = None
        return self._auth

    async def _get(self, q: asyncio.Queue[bytes], what: str) -> bytes:
        try:
            data = await asyncio.wait_for(q.get(), self._step_timeout)
        except TimeoutError as err:
            raise MiAuthTimeout(f"timeout waiting for {what}") from err
        if self._auth is not None and self._auth.error is not None:
            raise MiAuthError(f"scooter reported auth error {self._auth.error.hex()}")
        return data

    async def _send_parcel(self, header: bytes, payload: bytes) -> None:
        auth = self._auth
        assert auth is not None and self._avdtp is not None
        await self._write(self._avdtp, header)
        reply = await self._get(auth.avdtp, "RCV_RDY")
        if reply != RCV_RDY:
            raise MiAuthError(f"expected RCV_RDY, got {reply.hex()}")
        for idx, pos in enumerate(range(0, len(payload), PARCEL_CHUNK), start=1):
            chunk = payload[pos : pos + PARCEL_CHUNK]
            await self._write(self._avdtp, idx.to_bytes(2, "little") + chunk)
        reply = await self._get(auth.avdtp, "RCV_OK")
        if reply in (RCV_TOUT, RCV_ERR) or reply != RCV_OK:
            raise MiAuthError(f"parcel not accepted: {reply.hex()}")

    async def _recv_parcel(self, what: str) -> bytes:
        auth = self._auth
        assert auth is not None and self._avdtp is not None
        header = await self._get(auth.avdtp, what)
        if len(header) < 6 or header[:3] != b"\x00\x00\x00":
            raise MiAuthError(f"unexpected {what} header {header.hex()}")
        count = header[4] | header[5] << 8
        await self._write(self._avdtp, RCV_RDY)
        data = bytearray()
        received = 0
        while received < count:
            frame = await self._get(auth.avdtp, what)
            if len(frame) < 2:
                raise MiAuthError(f"bad {what} frame")
            received += 1
            data += frame[2:]
        await self._write(self._avdtp, RCV_OK)
        return bytes(data)

    async def _expect_upnp(self, ok: bytes, err: bytes, what: str) -> None:
        auth = self._auth
        assert auth is not None
        while True:
            msg = await self._get(auth.upnp, what)
            if msg == ok:
                return
            if msg == err:
                raise InvalidAuth(f"{what} rejected by scooter")
            if msg in AUTH_ERRORS:
                raise MiAuthError(f"{what}: auth error {msg.hex()}")
            _LOGGER.debug("ignoring UPNP %s while waiting for %s", msg.hex(), what)

    async def register(self) -> bytes:
        """Register as a new app (unbinds Mi Home). Returns the 12 byte token.

        The scooter beeps and waits for a power button press; if nothing
        arrives in time MiAuthTimeout is raised - reconnect and retry.
        """
        await self._auth_start()
        assert self._upnp is not None
        priv, pub = generate_keypair()
        await self._write(self._upnp, CMD_GET_INFO)
        info = await self._recv_parcel("remote info")
        did = info[4:]
        if not did.strip(b"\x00"):
            raise NotBound("scooter has no DID - pair it with Mi Home once first")
        if len(did) != 20:
            raise MiAuthError(f"remote info has unexpected length {len(did)}")
        await self._write(self._upnp, CMD_SET_KEY)
        await self._send_parcel(CMD_SEND_DATA, pub)
        remote_pub = await self._recv_parcel("remote public key")
        did_ct, token = compute_registration(priv, remote_pub[:64], did)
        await self._send_parcel(CMD_SEND_DID, did_ct)
        await self._write(self._upnp, CMD_AUTH)
        await self._expect_upnp(CFM_REGISTER_OK, CFM_REGISTER_ERR, "registration")
        _LOGGER.info("%s: MiAuth registration successful", self._device.address)
        return token

    async def login(self, token: bytes) -> None:
        """MiAuth login; switches the UART codec to encrypted mode."""
        if len(token) != 12:
            raise InvalidAuth("token must have 12 bytes")
        await self._auth_start()
        assert self._upnp is not None
        app_rand = os.urandom(16)
        await self._write(self._upnp, CMD_LOGIN)
        await self._send_parcel(CMD_SEND_KEY, app_rand)
        dev_rand = await self._recv_parcel("remote key")
        dev_info = await self._recv_parcel("remote info")
        keys, app_info, expected = compute_login(token, app_rand, dev_rand[:16])
        if dev_info[:32] != expected:
            raise InvalidAuth("token does not match this scooter")
        await self._send_parcel(CMD_SEND_INFO, app_info)
        await self._expect_upnp(CFM_LOGIN_OK, CFM_LOGIN_ERR, "login")
        self._codec.use_miauth(keys)
        _LOGGER.debug("%s: MiAuth login successful", self._device.address)
