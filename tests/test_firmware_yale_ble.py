"""Unit and cross-verification tests for firmware/micropython/yale_ble.py."""

from __future__ import annotations

import sys
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from yalexs_ble import util as yalexs_util

from snippen_doorman.ble import pin as ref_pin

REPO_ROOT = Path(__file__).resolve().parent.parent
FIRMWARE_DIR = REPO_ROOT / "firmware" / "micropython"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(FIRMWARE_DIR) not in sys.path:
    sys.path.insert(0, str(FIRMWARE_DIR))

from tests.mocks.micropython_mocks import MicroPythonEnvironment, MockBLE, MockUUID


@pytest.fixture
def mpy_env() -> Generator[MicroPythonEnvironment]:
    env = MicroPythonEnvironment()
    env.install()
    sys.modules.pop("yale_ble", None)
    yield env
    env.uninstall()
    sys.modules.pop("yale_ble", None)


class FakeYaleLockPeripheral:
    """Simulates a physical Yale Doorman lock peripheral over NimBLE GATT."""

    def __init__(self, key_hex: str, key_slot: int = 1) -> None:
        self.key = bytes.fromhex(key_hex)
        self.key_slot = key_slot
        self.lock_nonce = b"\x11\x22\x33\x44\x55\x66\x77\x88"
        self.sec_enc = Cipher(algorithms.AES(self.key), modes.ECB()).encryptor()
        self.sec_dec = Cipher(algorithms.AES(self.key), modes.ECB()).decryptor()
        self.sess_enc = None
        self.sess_dec = None
        self.pins: dict[int, str] = {}
        self.pending_pin: str = ""
        self.last_rtc: int | None = None
        self.lock_state = 0x05  # locked
        self.door_state = 0x01  # closed
        self.battery_mv = 5900

    def configure_ble(self, ble: MockBLE) -> None:
        import yale_ble

        ble._gattc_services = [(1, 20, MockUUID(yale_ble.COMMAND_SERVICE_UUID))]
        ble._gattc_chars = [
            (2, 3, 0x08, MockUUID(yale_ble.WRITE_CHAR_UUID)),
            (4, 5, 0x10, MockUUID(yale_ble.READ_CHAR_UUID)),
            (7, 8, 0x08, MockUUID(yale_ble.SECURE_WRITE_CHAR_UUID)),
            (9, 10, 0x10, MockUUID(yale_ble.SECURE_READ_CHAR_UUID)),
        ]
        ble._gattc_write_handler = lambda ch, vh, data, mode: self._on_write(ble, ch, vh, data)

    def _on_write(self, ble: MockBLE, conn_handle: int, val_handle: int, data: bytes) -> None:
        import yale_ble

        if val_handle in (6, 11):  # CCCD enable notify
            return

        if val_handle == 8:  # secure_write
            plain = bytearray(data)
            plain[0:16] = self.sec_dec.update(bytes(plain[0:16]))
            op = plain[0]
            if op == 0x01:
                self.client_part1 = bytes(plain[4:12])
                resp = bytearray(18)
                resp[0] = 0x02
                resp[4:12] = self.lock_nonce
                resp[16] = 0x0F
                resp[17] = self.key_slot
                resp[12:16] = yale_ble.security_checksum(resp).to_bytes(4, "little")
                enc = bytearray(resp)
                enc[0:16] = self.sec_enc.update(bytes(enc[0:16]))
                # Switch to session key for step 3/4
                sess_key = self.client_part1 + self.lock_nonce
                self.sec_enc = Cipher(algorithms.AES(sess_key), modes.ECB()).encryptor()
                self.sec_dec = Cipher(algorithms.AES(sess_key), modes.ECB()).decryptor()
                self.sess_enc = Cipher(algorithms.AES(sess_key), modes.CBC(bytes(16))).encryptor()
                self.sess_dec = Cipher(algorithms.AES(sess_key), modes.CBC(bytes(16))).decryptor()
                ble.simulate_gattc_notify(conn_handle, 10, bytes(enc))
            elif op == 0x03:
                resp = bytearray(18)
                resp[0] = 0x04
                resp[16] = 0x0F
                resp[17] = self.key_slot
                resp[12:16] = yale_ble.security_checksum(resp).to_bytes(4, "little")
                enc = bytearray(resp)
                enc[0:16] = self.sec_enc.update(bytes(enc[0:16]))
                ble.simulate_gattc_notify(conn_handle, 10, bytes(enc))
            elif op == 0x05:
                resp = bytearray(18)
                resp[0] = 0x8B
                resp[16] = 0x0F
                resp[12:16] = yale_ble.security_checksum(resp).to_bytes(4, "little")
                enc = bytearray(resp)
                enc[0:16] = self.sec_enc.update(bytes(enc[0:16]))
                ble.simulate_gattc_notify(conn_handle, 10, bytes(enc))
            return

        if val_handle == 3:  # write
            assert self.sess_dec is not None and self.sess_enc is not None
            plain = bytearray(data)
            plain[0:16] = self.sess_dec.update(bytes(plain[0:16]))
            op = plain[1]
            resp = bytearray(18)
            resp[0] = 0xBB
            resp[1] = op
            resp[16] = 0x02

            if op == yale_ble.CMD_GETSTATUS:
                subtype = plain[4]
                resp[4] = subtype
                if subtype == yale_ble.STATUS_LOCK_ONLY:
                    resp[8] = self.lock_state
                elif subtype == yale_ble.STATUS_DOOR_ONLY:
                    resp[8] = self.door_state
                elif subtype == yale_ble.STATUS_BATTERY:
                    resp[8:10] = self.battery_mv.to_bytes(2, "little")
            elif op == yale_ble.CMD_SET_RTC:
                self.last_rtc = int.from_bytes(plain[4:8], "little")
            elif op == yale_ble.CMD_LOCK:
                self.lock_state = 0x05
            elif op == yale_ble.CMD_UNLOCK:
                self.lock_state = 0x03
            elif op == yale_ble.CMD_KEYCODE_CLEAR:
                slot = plain[11] | (plain[13] << 8)
                self.pins.pop(slot, None)
            elif op == yale_ble.CMD_KEYCODE_SET:
                self.pending_pin = yale_ble.decode_bcd_pin(plain[4:11])
            elif op == yale_ble.CMD_KEYCODE_COMMIT:
                slot = plain[11] | (plain[13] << 8)
                self.pins[slot] = self.pending_pin
            elif op == yale_ble.CMD_KEYCODE_GET:
                slot = int.from_bytes(plain[4:6], "little")
                resp[4:6] = plain[4:6]
                pin = self.pins.get(slot)
                if pin:
                    resp[6:13] = yale_ble.encode_bcd_pin(pin)
                else:
                    resp[6:13] = b"\xff" * 7

            resp[3] = yale_ble.simple_checksum(resp)
            enc = bytearray(resp)
            enc[0:16] = self.sess_enc.update(bytes(enc[0:16]))
            ble.simulate_gattc_notify(conn_handle, 5, bytes(enc))


def test_cross_verify_packets_against_reference_pin_py(mpy_env: MicroPythonEnvironment) -> None:
    """Verify every 18-byte command frame matches src/snippen_doorman/ble/pin.py byte-for-byte."""
    import yale_ble

    sess = yale_ble.Session()
    ts = 1760000000
    assert yale_ble.build_set_rtc_command(sess, ts) == ref_pin.build_set_rtc_packet(ts)

    assert yale_ble.build_set_pin_command(sess, "123456") == ref_pin.build_set_pin_packet("123456")

    dt_from = datetime(2026, 11, 14, 9, 0, 0, tzinfo=UTC)
    dt_to = datetime(2026, 11, 14, 18, 0, 0, tzinfo=UTC)
    assert yale_ble.build_schedule_command(
        sess, int(dt_from.timestamp()), int(dt_to.timestamp())
    ) == ref_pin.build_schedule_packet(dt_from, dt_to)
    assert yale_ble.build_schedule_command(sess, None, None) == ref_pin.build_schedule_packet(
        None, None
    )

    assert yale_ble.build_commit_pin_command(sess, "654321", 9) == ref_pin.build_commit_pin_packet(
        "654321", 9
    )


def test_cross_verify_checksums_and_bcd_against_yalexs_ble(mpy_env: MicroPythonEnvironment) -> None:
    import yale_ble

    buf = bytearray(range(18))
    assert yale_ble.simple_checksum(buf) == yalexs_util._simple_checksum(buf)
    assert yale_ble.security_checksum(buf) == yalexs_util._security_checksum(buf)

    for pin in ("1234", "12345", "123456"):
        assert yale_ble.encode_bcd_pin(pin) == yalexs_util.encode_keycode_pin(pin)
        assert yale_ble.decode_bcd_pin(yale_ble.encode_bcd_pin(pin)) == pin


def test_micropython_epoch_offset(mpy_env: MicroPythonEnvironment) -> None:
    import yale_ble

    # Simulated MicroPython 2000-epoch timestamp (e.g. 2026-01-01 -> ~820M seconds)
    mpy_ts = 820_454_400
    assert yale_ble.unix_time(mpy_ts) == mpy_ts + 946_684_800

    # Already Unix 1970-epoch timestamp (> 1B) is untouched
    unix_ts = 1_767_225_600
    assert yale_ble.unix_time(unix_ts) == unix_ts


def test_full_ble_handshake_and_lock_operations(mpy_env: MicroPythonEnvironment) -> None:
    import yale_ble

    key_hex = "0123456789abcdef0123456789abcdef"
    ble = MockBLE()
    periph = FakeYaleLockPeripheral(key_hex=key_hex, key_slot=1)
    periph.configure_ble(ble)

    client = yale_ble.YaleBLEClient(
        address="AA:BB:CC:DD:EE:FF",
        offline_key=key_hex,
        key_slot=1,
        idle_disconnect_sec=5.1,
        ble=ble,
    )

    status = client.get_status()
    assert status["lock_status"] == "locked"
    assert status["door_status"] == "closed"
    assert status["battery"] == 85  # 5.9V / 4 = 1.475V -> 85%

    rtc_ts = client.set_rtc(1760000000)
    assert rtc_ts == 1760000000
    assert periph.last_rtc == 1760000000

    client.add_pin("482910", slot=9, valid_from=1760000000, valid_to=1760036000)
    pins = client.list_pins(max_slots=10)
    assert pins == [{"slot": 9, "pin": "482910"}]

    client.unlock()
    assert periph.lock_state == 0x03
    client.lock()
    assert periph.lock_state == 0x05

    client.delete_pin(9)
    assert client.list_pins(max_slots=10) == []

    # Auto-disconnect after ~5.1s inactivity
    assert client.is_connected() is True
    assert client.check_idle() is False
    mpy_env.mock_time.sleep_ms(5200)
    assert client.check_idle() is True
    assert client.is_connected() is False
