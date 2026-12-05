"""Protocol tests: frames from captures + MiAuth test vectors."""

from __future__ import annotations

from datetime import date
import struct

from cryptography.hazmat.primitives.asymmetric import ec

from custom_components.xiaomi_scooter import protocol as p


def test_checksum_plain_read_serial() -> None:
    # 55aa 03 2001 10 0e bdff  (CamiAlfa capture)
    codec = p.FrameCodec()
    assert codec.encode(0x20, 0x01, 0x10, bytes([0x0E])).hex() == "55aa032001100ebdff"
    assert codec.encode(0x20, 0x01, 0x1A, bytes([0x02])).hex() == "55aa0320011a02bfff"


def test_decode_plain_reply_split_over_notifications() -> None:
    codec = p.FrameCodec()
    frame = bytes.fromhex("55aa0423011a340188ff")
    assert codec.feed(frame[:5]) == []
    frames = codec.feed(frame[5:] + b"\x00\x55")  # trailing garbage
    assert frames == [p.Frame(0x23, 0x01, 0x1A, bytes.fromhex("3401"))]
    assert p.version_str(0x0134) == "1.3.4"


def test_real_scooter_replies() -> None:
    """Replies captured from a Mi Scooter Pro (DRV 1.6.0, BLE 0.9.0)."""
    codec = p.FrameCodec()
    frames = codec.feed(
        bytes.fromhex("55aa0423011a60015cff") + bytes.fromhex("55aa042301689000dffe")
    )
    assert p.parse_esc_firmware(frames[0].payload) == {"esc_firmware": "1.6.0"}
    assert frames[1].payload == bytes.fromhex("9000")


def test_esc_quick_block_capture() -> None:
    raw = bytes.fromhex(
        "55aa222301b0000000000000000063000000000086650000000052002201"
        "0000000000000000" + "46fd"
    )
    codec = p.FrameCodec()
    (frame,) = codec.feed(raw)
    data = p.parse_esc_quick(frame.payload)
    assert data["battery_level"] == 99
    assert data["odometer"] == 25.99
    assert data["frame_temperature"] == 29.0
    assert data["speed"] == 0


def test_bms_live_capture() -> None:
    payload = bytes.fromhex("0100" + "361e630001000910" + "3131" + "0000")
    data = p.parse_bms_live(payload)
    assert data["remaining_capacity"] == 7734
    assert data["bms_battery_level"] == 99
    assert data["battery_current"] == 0.01
    assert data["battery_voltage"] == 41.05
    assert data["battery_temperature_1"] == 29


def test_bms_date() -> None:
    assert p.decode_bms_date(0x22A2) == date(2017, 5, 2)
    assert p.decode_bms_date(0x150F) == date(2010, 8, 15)
    assert p.decode_bms_date(0) is None


# ---- MiAuth vectors (from dnandha/miauth tests, captured from devices) ----
def test_registration_vector() -> None:
    priv = ec.derive_private_key(
        48461508383982493215332654270464913273532832436436077476553357014100094140803,
        ec.SECP256R1(),
    )
    remote_info = bytes.fromhex("0100000000626c742e342e31386e35383236366b67673030")
    remote_pub = bytes.fromhex(
        "2afe2a8c1c56e5e70721665cd20d017273111ecaeceb1e4d641e7b7a122a9c30"
        "41e5cbc962eefbdb155ffd95847a0d8762803291fc2866c5672ceee0e77d77fc"
    )
    did_ct, token = p.compute_registration(priv, remote_pub, remote_info[4:])
    assert did_ct.hex() == "646735cc7a96373aabbd93afa089bb6cd2d080302101007a"
    assert token.hex() == "0cf5615003810d89c233a12a"


def test_login_vector() -> None:
    keys, info, expected = p.compute_login(
        bytes.fromhex("0cf5615003810d89c233a12a"),
        bytes.fromhex("a8699783c1f03c7b73a046cdb613a9bf"),
        bytes.fromhex("90fdec0ece05016d7f116b50fca4b4bf"),
    )
    assert expected.hex() == (
        "471467ea7ed6064f8dd72f416c079dcb3bb78e3c94a51e97b98ef7623a7798e5"
    )
    assert info.hex() == "bbb99b6a6f1ae419e3b13db93514f3e12a1843033f276392eea99068affca753"
    assert keys.dev_key.hex() == "3c2fdae69f8746663a7d91029724b072"
    assert keys.app_key.hex() == "12a4122dbe3cf60f3bdcb37139c34611"
    assert keys.dev_iv.hex() == "cd016050"
    assert keys.app_iv.hex() == "c87de6f1"


def test_uart_encrypt_vector(monkeypatch) -> None:
    keys = p.SessionKeys(
        dev_key=b"\x00" * 16,
        app_key=bytes.fromhex("9951fb8edf3921d61d15d56b45d38a46"),
        dev_iv=b"\x00" * 4,
        app_iv=bytes.fromhex("642b0a93"),
    )
    codec = p.FrameCodec()
    codec.use_miauth(keys)
    monkeypatch.setattr(p.os, "urandom", lambda n: bytes([1, 2, 3, 4]))
    frame = codec.encode(0x20, 0x01, 0x10, bytes([0x0E]))
    assert frame.hex() == "55ab03000003dbfd07465635dcbd3b2d7acefa"


def test_uart_decrypt_vector() -> None:
    keys = p.SessionKeys(
        dev_key=bytes.fromhex("887ed6ae8ea3189546a55f0d0a6216ce"),
        app_key=b"\x00" * 16,
        dev_iv=bytes.fromhex("659b7362"),
        app_iv=b"\x00" * 4,
    )
    codec = p.FrameCodec()
    codec.use_miauth(keys)
    raw = bytes.fromhex(
        "55ab1001004c4e49c65c208435f7e050e56904adb8fe6e2eb1297cf9e0afbaf2"
    )
    assert codec.feed(raw[:20]) == []  # 20 byte BLE notifications
    (frame,) = codec.feed(raw[20:])
    assert frame.addr == 0x23 and frame.cmd == 0x01 and frame.arg == 0x10
    assert frame.payload == b"25700/00001337"


def test_xor_roundtrip() -> None:
    key = bytes(range(1, 44))
    codec = p.FrameCodec()
    codec.use_xor(key)
    frame = codec.encode(0x23, 0x01, 0x1A, bytes.fromhex("5501"))
    assert frame[:2] == b"\x55\xab"
    (dec,) = codec.feed(frame)
    assert dec == p.Frame(0x23, 0x01, 0x1A, bytes.fromhex("5501"))


def test_cells_and_versions() -> None:
    cells = p.parse_bms_cells(b"".join(struct.pack("<H", 4100 + i) for i in range(10)))
    assert cells["cell_1"] == 4.1 and cells["cell_10"] == 4.109
    fw = p.parse_fw_versions(bytes.fromhex("15017100"))
    assert fw == {"bms_firmware": "1.1.5", "ble_firmware": "0.7.1", "ble_firmware_raw": 0x71}
