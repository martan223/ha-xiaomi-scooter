"""ScooterClient against the software scooter."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.xiaomi_scooter import client as c
from custom_components.xiaomi_scooter.protocol import POLL_BLOCKS, Target, Transport

from .fake_scooter import FakeScooter, make_connect_fn

DEVICE = SimpleNamespace(address="AA:BB:CC:DD:EE:FF", name="MIScooter1234")


async def _poll_all(client: c.ScooterClient) -> dict:
    out: dict = {}
    for block in POLL_BLOCKS:
        payload = await client.read(block.target, block.register, block.length)
        out.update(block.parse(payload))
    return out


async def test_plain_detect_and_poll() -> None:
    scooter = FakeScooter(transport="plain")
    client = c.ScooterClient(DEVICE, connect_fn=make_connect_fn(scooter))
    await client.connect()
    assert await client.authenticate() is Transport.PLAIN
    data = await _poll_all(client)
    assert data["esc_serial"] == "16133/00112233"
    assert data["speed"] == 18.5
    assert data["odometer"] == 1234.567
    assert data["battery_voltage"] == 41.05
    assert data["battery_current"] == -1.5
    assert data["bms_charging_flag"] is True
    assert data["cycles"] == 42
    assert data["cell_10"] == 4.109
    assert data["kers"] == 1 and data["tail_light"] is True
    await client.write(Target.ESC, 0x7C, b"\x01\x00")
    assert (await client.read(Target.ESC, 0x7C, 2)) == b"\x01\x00"
    await client.disconnect()


async def test_ble_090_with_key_char_but_plain_works() -> None:
    """DRV 1.6.0, BLE 0.9.0, fe95 + 0x0014 characteristic, answers plain."""
    scooter = FakeScooter(transport="plain")
    scooter.legacy_mi_service = True
    scooter.esc[0x1A * 2 : 0x1A * 2 + 2] = bytes.fromhex("6001")
    scooter.esc[0x68 * 2 : 0x68 * 2 + 2] = bytes.fromhex("9000")
    client = c.ScooterClient(DEVICE, connect_fn=make_connect_fn(scooter))
    await client.connect()
    assert client.has_xor_key and not client.has_miauth
    assert await client.authenticate() is Transport.PLAIN
    data = await _poll_all(client)
    assert data["esc_firmware"] == "1.6.0"
    assert data["ble_firmware"] == "0.9.0"
    await client.disconnect()


async def test_miauth_detect_requires_token() -> None:
    scooter = FakeScooter(transport="miauth")
    client = c.ScooterClient(DEVICE, connect_fn=make_connect_fn(scooter), step_timeout=0.5)
    await client.connect()
    assert await client.detect_transport() is Transport.MIAUTH
    await client.disconnect()


async def test_miauth_detect_when_scooter_drops_plain_frames() -> None:
    scooter = FakeScooter(transport="miauth")
    scooter.drop_on_plain = True
    client = c.ScooterClient(DEVICE, connect_fn=make_connect_fn(scooter), step_timeout=0.5)
    await client.connect()
    assert await client.detect_transport() is Transport.MIAUTH
    assert "0000fe95" in client.gatt_summary
    await client.disconnect()


async def test_miauth_register_then_login_and_poll() -> None:
    scooter = FakeScooter(transport="miauth")
    client = c.ScooterClient(DEVICE, connect_fn=make_connect_fn(scooter), step_timeout=1.0)
    await client.connect()
    token = await client.register()
    assert len(token) == 12 and token == scooter.token
    await client.login(token)
    assert client.transport is Transport.MIAUTH
    data = await _poll_all(client)
    assert data["esc_firmware"] == "1.5.5"
    assert data["bms_serial"] == "3LABATTTEST001"
    await client.disconnect()

    client2 = c.ScooterClient(
        DEVICE, token=token, connect_fn=make_connect_fn(scooter), step_timeout=1.0
    )
    await client2.connect()
    assert await client2.authenticate() is Transport.MIAUTH
    assert (await client2.read(Target.ESC, 0x10, 14)) == b"16133/00112233"
    await client2.write(Target.ESC, 0x70, b"\x01\x00")  # lock
    assert (await client2.read(Target.ESC, 0xB2, 2)) == b"\x02\x00"
    for _ in range(30):  # message counter keeps working
        await client2.read(Target.BMS, 0x30, 14)
    await client2.disconnect()


async def test_miauth_wrong_token() -> None:
    scooter = FakeScooter(transport="miauth", token=bytes(range(12)))
    client = c.ScooterClient(DEVICE, connect_fn=make_connect_fn(scooter), step_timeout=1.0)
    await client.connect()
    with pytest.raises(c.InvalidAuth):
        await client.login(b"\xff" * 12)
    await client.disconnect()


async def test_miauth_button_press_needs_reconnect() -> None:
    scooter = FakeScooter(transport="miauth", button_presses_needed=1)
    connect = make_connect_fn(scooter)
    client = c.ScooterClient(DEVICE, connect_fn=connect, step_timeout=0.3)
    await client.connect()
    with pytest.raises(c.MiAuthTimeout):
        await client.register()
    await client.disconnect()
    client = c.ScooterClient(DEVICE, connect_fn=connect, step_timeout=0.5)
    await client.connect()
    token = await client.register()
    await client.login(token)
    await client.disconnect()


async def test_not_bound() -> None:
    scooter = FakeScooter(transport="miauth", bound=False)
    client = c.ScooterClient(DEVICE, connect_fn=make_connect_fn(scooter), step_timeout=0.5)
    await client.connect()
    with pytest.raises(c.NotBound):
        await client.register()
    await client.disconnect()


async def test_timeout_when_silent() -> None:
    scooter = FakeScooter(transport="plain")
    client = c.ScooterClient(DEVICE, connect_fn=make_connect_fn(scooter))
    await client.connect()
    scooter.silent = True
    with pytest.raises(c.ScooterTimeout):
        await client.read(Target.ESC, 0xB0, 32, timeout=0.1, retries=1)
    await client.disconnect()
