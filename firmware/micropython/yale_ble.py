"""Lightweight MicroPython Yale Doorman BLE Central driver using ubluetooth (NimBLE) and cryptolib.

Implements the August/Yale BLE protocol:
- 4-step AES-128-ECB SecureSession handshake (bd4ac613 / bd4ac614)
- AES-128-CBC Session with 16-byte zero IV (bd4ac611 / bd4ac612)
- 18-byte command/notification frames with simple and security checksums
- Status, battery, lock, unlock, RTC sync, and PIN management (SET/ACCESS/COMMIT/CLEAR/GET)
"""

try:
    import ubluetooth as bluetooth
except ImportError:
    try:
        import bluetooth  # type: ignore[no-redef]
    except ImportError:
        bluetooth = None  # type: ignore[assignment]

try:
    import cryptolib
except ImportError:
    cryptolib = None  # type: ignore[assignment]

try:
    import uos as os
except ImportError:
    import os

try:
    import ustruct as struct
except ImportError:
    import struct

try:
    import utime as time
except ImportError:
    import time

# MicroPython ESP32 epoch is 2000-01-01 00:00:00 UTC; Unix epoch is 1970-01-01
MICROPYTHON_EPOCH_OFFSET = 946684800

COMMAND_SERVICE_UUID = "0000fe24-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID = "bd4ac611-0b45-11e3-8ffd-0800200c9a66"
READ_CHAR_UUID = "bd4ac612-0b45-11e3-8ffd-0800200c9a66"
SECURE_WRITE_CHAR_UUID = "bd4ac613-0b45-11e3-8ffd-0800200c9a66"
SECURE_READ_CHAR_UUID = "bd4ac614-0b45-11e3-8ffd-0800200c9a66"

RESPONSE_FRAME_LEN = 18

# Commands
CMD_GETSTATUS = 0x02
CMD_UNLOCK = 0x0A
CMD_LOCK = 0x0B
CMD_SET_RTC = 0x10
CMD_KEYCODE_SET = 0x27
CMD_KEYCODE_CLEAR = 0x28
CMD_KEYCODE_ACCESS = 0x2B
CMD_KEYCODE_COMMIT = 0x2C
CMD_KEYCODE_GET = 0x39

# Status subtypes
STATUS_LOCK_ONLY = 0x02
STATUS_BATTERY = 0x0F
STATUS_DOOR_ONLY = 0x2E

# Keycode constants
CREDENTIAL_TYPE_PIN = 0x00
SCHEDULE_ALWAYS = 0x80
SCHEDULE_TEMPORARY = 0x81
KEYCODE_PIN_BYTES = 7

# NimBLE IRQ event codes
_IRQ_SCAN_RESULT = 5
_IRQ_SCAN_DONE = 6
_IRQ_PERIPHERAL_CONNECT = 7
_IRQ_PERIPHERAL_DISCONNECT = 8
_IRQ_GATTC_SERVICE_RESULT = 9
_IRQ_GATTC_SERVICE_DONE = 10
_IRQ_GATTC_CHARACTERISTIC_RESULT = 11
_IRQ_GATTC_CHARACTERISTIC_DONE = 12
_IRQ_GATTC_READ_RESULT = 15
_IRQ_GATTC_READ_DONE = 16
_IRQ_GATTC_WRITE_DONE = 17
_IRQ_GATTC_NOTIFY = 18
_IRQ_GATTC_INDICATE = 19

LOCK_STATUS_MAP = {
    0x00: "unknown",
    0x02: "unlocking",
    0x03: "unlocked",
    0x04: "locking",
    0x05: "locked",
    0x07: "jammed",
    0x09: "unlatching",
    0x0A: "unlatched",
    0x0C: "securemode",
}

DOOR_STATUS_MAP = {
    0x00: "unknown",
    0x01: "closed",
    0x02: "ajar",
    0x03: "opened",
}

AA_BATTERY_VOLTAGE_TO_PERCENTAGE = (
    (1.24, 0),
    (1.25, 5),
    (1.26, 10),
    (1.27, 15),
    (1.28, 20),
    (1.29, 25),
    (1.30, 27),
    (1.31, 28),
    (1.32, 30),
    (1.33, 35),
    (1.34, 40),
    (1.35, 45),
    (1.36, 50),
    (1.37, 55),
    (1.38, 60),
    (1.39, 65),
    (1.40, 70),
    (1.45, 75),
    (1.46, 80),
    (1.471, 85),
    (1.49, 90),
    (1.49075, 93),
    (1.547, 94),
    (1.548, 95),
    (1.549, 97),
    (1.55, 100),
)


class YaleBLEError(Exception):
    """Base error for Yale Doorman BLE operations."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class YaleAuthError(YaleBLEError):
    """Raised when the 4-step AES-ECB handshake fails."""


class YaleDisconnectedError(YaleBLEError):
    """Raised when the BLE link disconnects unexpectedly."""


def unix_time(now_sec: int | None = None) -> int:
    """Return current UTC Unix timestamp, compensating for MicroPython 2000-01-01 epoch."""
    if now_sec is None:
        now_sec = int(time.time())
    if now_sec < 1000000000:
        return now_sec + MICROPYTHON_EPOCH_OFFSET
    return now_sec


def _ticks_ms() -> int:
    if hasattr(time, "ticks_ms"):
        return time.ticks_ms()
    return int(time.time() * 1000)


def _ticks_diff(a: int, b: int) -> int:
    if hasattr(time, "ticks_diff"):
        return time.ticks_diff(a, b)
    return a - b


def _sleep_ms(ms: int) -> None:
    if hasattr(time, "sleep_ms"):
        time.sleep_ms(ms)
    else:
        time.sleep(ms / 1000.0)


def parse_mac(mac_str: str) -> bytes:
    """Parse 'AA:BB:CC:DD:EE:FF' into 6 raw bytes."""
    clean = mac_str.replace(":", "").replace("-", "").strip()
    if len(clean) != 12:
        raise ValueError(f"Invalid BLE MAC address: {mac_str}")
    return bytes(int(clean[i : i + 2], 16) for i in range(0, 12, 2))


def simple_checksum(buf: bytes | bytearray) -> int:
    """Compute August 8-bit simple checksum over 18-byte frame."""
    if len(buf) < RESPONSE_FRAME_LEN:
        raise ValueError("Frame must be 18 bytes")
    return (-sum(buf[:RESPONSE_FRAME_LEN])) & 0xFF


def security_checksum(buf: bytes | bytearray) -> int:
    """Compute August 32-bit security checksum over 18-byte frame."""
    if len(buf) < RESPONSE_FRAME_LEN:
        raise ValueError("Frame must be 18 bytes")
    val1 = int.from_bytes(buf[0x00:0x04], "little")
    val2 = int.from_bytes(buf[0x04:0x08], "little")
    val3 = int.from_bytes(buf[0x08:RESPONSE_FRAME_LEN], "little")
    return (0 - (val1 + val2 + val3)) & 0xFFFFFFFF


def validate_pin(pin: str) -> None:
    """Validate 4-6 digit Yale Doorman PIN."""
    if not pin or not pin.isdigit() or not (4 <= len(pin) <= 6):
        raise ValueError(f"PIN must be 4-6 digits, got {pin!r}")


def encode_bcd_pin(pin: str) -> bytes:
    """Encode 4-6 digit PIN as 7-byte packed BCD padded with 0xF."""
    validate_pin(pin)
    padded = pin + ("f" * (14 - len(pin)))
    out = bytearray(KEYCODE_PIN_BYTES)
    for i in range(KEYCODE_PIN_BYTES):
        out[i] = int(padded[i * 2 : i * 2 + 2], 16)
    return bytes(out)


def decode_bcd_pin(raw: bytes | bytearray) -> str:
    """Decode 7-byte packed BCD PIN padded with 0xF; returns '' if empty/invalid."""
    if not raw or len(raw) < KEYCODE_PIN_BYTES:
        return ""
    hex_chars = []
    for b in raw[:KEYCODE_PIN_BYTES]:
        hex_chars.append(f"{(b >> 4) & 0x0F:x}")
        hex_chars.append(f"{b & 0x0F:x}")
    pin = "".join(hex_chars).rstrip("f")
    if not pin or not pin.isdigit() or not (4 <= len(pin) <= 6):
        return ""
    return pin


def convert_voltage_to_percentage(voltage_per_cell: float) -> int:
    """Convert single AA cell voltage to approximate battery percentage."""
    best_pct = 0
    for v_thresh, pct in AA_BATTERY_VOLTAGE_TO_PERCENTAGE:
        if voltage_per_cell >= v_thresh:
            best_pct = pct
        else:
            break
    return best_pct


class BaseSession:
    """Shared 18-byte encrypted frame builder and cipher wrapper."""

    def __init__(self, mode: int) -> None:
        self._mode = mode
        self._enc = None
        self._dec = None

    def set_key(self, key: bytes | bytearray) -> None:
        if cryptolib is None:
            raise YaleBLEError("cryptolib module unavailable")
        k = bytes(key)
        if self._mode == 1:
            self._enc = cryptolib.aes(k, 1)
            self._dec = cryptolib.aes(k, 1)
        else:
            self._enc = cryptolib.aes(k, 2, bytes(16))
            self._dec = cryptolib.aes(k, 2, bytes(16))

    def encrypt(self, data: bytes | bytearray) -> bytes:
        if self._enc is None:
            raise YaleBLEError("Session key not set")
        buf = bytearray(data)
        buf[0:16] = self._enc.encrypt(bytes(buf[0:16]))
        return bytes(buf)

    def decrypt(self, data: bytes | bytearray) -> bytes:
        if self._dec is None:
            raise YaleBLEError("Session key not set")
        buf = bytearray(data)
        buf[0:16] = self._dec.decrypt(bytes(buf[0:16]))
        return bytes(buf)


class SecureSession(BaseSession):
    """AES-128-ECB session for the 4-step authentication handshake."""

    def __init__(self, key_index: int) -> None:
        super().__init__(mode=1)
        self.key_index = key_index

    def build_command(self, opcode: int) -> bytearray:
        cmd = bytearray(RESPONSE_FRAME_LEN)
        cmd[0x00] = opcode
        cmd[0x10] = 0x0F
        cmd[0x11] = self.key_index
        return cmd

    def write_checksum(self, command: bytearray) -> None:
        csum = security_checksum(command)
        command[0x0C:0x10] = csum.to_bytes(4, "little")

    def validate_response(self, data: bytes | bytearray) -> None:
        if len(data) != RESPONSE_FRAME_LEN:
            raise YaleBLEError(f"Invalid secure frame length: {len(data)}")
        resp_csum = int.from_bytes(data[0x0C:0x10], "little")
        expected = security_checksum(data)
        if resp_csum != expected:
            raise YaleBLEError(f"Security checksum mismatch: {resp_csum} != {expected}")


class Session(BaseSession):
    """AES-128-CBC (zero IV) session for lock commands and notifications."""

    def __init__(self) -> None:
        super().__init__(mode=2)

    def build_command(self, opcode: int, payload: bytes | bytearray = b"") -> bytearray:
        cmd = bytearray(RESPONSE_FRAME_LEN)
        cmd[0x00] = 0xEE
        cmd[0x01] = opcode
        if payload:
            n = min(len(payload), 12)
            cmd[0x04 : 0x04 + n] = payload[:n]
        cmd[0x10] = 0x02
        cmd[0x11] = 0x00
        self.write_checksum(cmd)
        return cmd

    def write_checksum(self, command: bytearray) -> None:
        command[0x03] = 0x00
        command[0x03] = simple_checksum(command)

    def validate_response(self, data: bytes | bytearray) -> None:
        if len(data) != RESPONSE_FRAME_LEN:
            raise YaleBLEError(f"Invalid frame length: {len(data)}")
        if simple_checksum(data) != 0:
            raise YaleBLEError("Simple checksum mismatch")
        if data[0x00] not in (0xAA, 0xBB):
            raise YaleBLEError(f"Unexpected response header: 0x{data[0x00]:02x}")


def build_set_rtc_command(session: Session, timestamp: int | None = None) -> bytearray:
    """Build CMD_SET_RTC (0x10) frame with Unix UTC seconds."""
    ts = unix_time(timestamp)
    payload = bytearray(12)
    payload[0:4] = struct.pack("<I", ts)
    return session.build_command(CMD_SET_RTC, payload)


def build_set_pin_command(session: Session, pin: str) -> bytearray:
    """Build CMD_KEYCODE_SET (0x27) frame."""
    payload = bytearray(12)
    payload[0:7] = encode_bcd_pin(pin)
    payload[8] = CREDENTIAL_TYPE_PIN
    return session.build_command(CMD_KEYCODE_SET, payload)


def build_schedule_command(
    session: Session, valid_from: int | None = None, valid_to: int | None = None
) -> bytearray:
    """Build CMD_KEYCODE_ACCESS (0x2B) frame with optional Unix UTC window."""
    payload = bytearray(12)
    if valid_from is not None or valid_to is not None:
        if valid_from is not None and valid_to is not None and valid_to < valid_from:
            raise ValueError("valid_to cannot be earlier than valid_from")
        start_ts = unix_time(valid_from) if valid_from is not None else 0
        end_ts = unix_time(valid_to) if valid_to is not None else 0
        payload[0:4] = struct.pack("<I", start_ts)
        payload[4:8] = struct.pack("<I", end_ts)
        payload[8] = SCHEDULE_TEMPORARY
    else:
        payload[8] = SCHEDULE_ALWAYS
    payload[9] = CREDENTIAL_TYPE_PIN
    return session.build_command(CMD_KEYCODE_ACCESS, payload)


def build_commit_pin_command(session: Session, pin: str, slot: int) -> bytearray:
    """Build CMD_KEYCODE_COMMIT (0x2C) frame."""
    if slot < 1:
        raise ValueError("Slot must be 1 or higher")
    payload = bytearray(12)
    payload[0:7] = encode_bcd_pin(pin)
    payload[7] = slot & 0xFF
    payload[8] = CREDENTIAL_TYPE_PIN
    payload[9] = (slot >> 8) & 0xFF
    return session.build_command(CMD_KEYCODE_COMMIT, payload)


def build_clear_pin_command(session: Session, slot: int) -> bytearray:
    """Build CMD_KEYCODE_CLEAR (0x28) frame."""
    if slot < 1:
        raise ValueError("Slot must be 1 or higher")
    payload = bytearray(12)
    payload[0:7] = b"\xff" * KEYCODE_PIN_BYTES
    payload[7] = slot & 0xFF
    payload[8] = CREDENTIAL_TYPE_PIN
    payload[9] = (slot >> 8) & 0xFF
    return session.build_command(CMD_KEYCODE_CLEAR, payload)


def build_get_pin_command(session: Session, slot: int) -> bytearray:
    """Build CMD_KEYCODE_GET (0x39) frame."""
    if slot < 1:
        raise ValueError("Slot must be 1 or higher")
    payload = bytearray(12)
    payload[0:2] = struct.pack("<H", slot)
    return session.build_command(CMD_KEYCODE_GET, payload)


class YaleBLEClient:
    """MicroPython NimBLE Central client for a Yale Doorman lock."""

    def __init__(
        self,
        address: str,
        offline_key: str,
        key_slot: int = 1,
        idle_disconnect_sec: float = 5.1,
        ble: object | None = None,
        wdt: object | None = None,
    ) -> None:
        self.address = address.upper()
        self.addr_bytes = parse_mac(self.address)
        self.key = bytes.fromhex(offline_key)
        if len(self.key) != 16:
            raise ValueError("offline_key must be 32 hex chars (16 bytes)")
        self.key_slot = int(key_slot)
        self.idle_disconnect_sec = idle_disconnect_sec
        self.wdt = wdt

        if ble is not None:
            self._ble = ble
        elif bluetooth is not None:
            self._ble = bluetooth.BLE()
        else:
            self._ble = None

        self._conn_handle: int | None = None
        self._handles: dict[str, int] = {}
        self._notify_queue: list[tuple[int, bytes]] = []
        self._connected = False
        self._is_secure = False
        self._services_done = False
        self._chars_done = False
        self._write_done = False
        self._last_activity_ms = _ticks_ms()

        self._session: Session | None = None
        self._secure_session: SecureSession | None = None

        self._target_uuids = {}
        if bluetooth is not None:
            self._target_uuids = {
                bytes(bluetooth.UUID(WRITE_CHAR_UUID)): "write",
                bytes(bluetooth.UUID(READ_CHAR_UUID)): "read",
                bytes(bluetooth.UUID(SECURE_WRITE_CHAR_UUID)): "secure_write",
                bytes(bluetooth.UUID(SECURE_READ_CHAR_UUID)): "secure_read",
            }
            self._cmd_service_uuid = bluetooth.UUID(COMMAND_SERVICE_UUID)
        else:
            self._cmd_service_uuid = None

    def _feed_wdt(self) -> None:
        if self.wdt is not None and hasattr(self.wdt, "feed"):
            try:
                self.wdt.feed()
            except Exception:  # noqa: BLE001, S110
                pass

    def _touch_activity(self) -> None:
        self._last_activity_ms = _ticks_ms()

    def is_connected(self) -> bool:
        return self._connected and self._conn_handle is not None and self._is_secure

    def check_idle(self) -> bool:
        """Disconnect if idle longer than idle_disconnect_sec; returns True if disconnected."""
        if not self._connected:
            return False
        elapsed_ms = _ticks_diff(_ticks_ms(), self._last_activity_ms)
        if elapsed_ms >= int(self.idle_disconnect_sec * 1000):
            self.disconnect()
            return True
        return False

    def _irq(self, event: int, data: tuple) -> None:
        if event == _IRQ_PERIPHERAL_CONNECT:
            conn_handle, _, _ = data
            self._conn_handle = conn_handle
            self._connected = True
        elif event == _IRQ_PERIPHERAL_DISCONNECT:
            conn_handle, _, _ = data
            if conn_handle == self._conn_handle:
                self._connected = False
                self._is_secure = False
                self._conn_handle = None
        elif event == _IRQ_GATTC_SERVICE_RESULT:
            _, start_handle, end_handle, uuid = data
            if self._cmd_service_uuid is not None and uuid == self._cmd_service_uuid:
                self._service_range = (start_handle, end_handle)
        elif event == _IRQ_GATTC_SERVICE_DONE:
            self._services_done = True
        elif event == _IRQ_GATTC_CHARACTERISTIC_RESULT:
            _, _, value_handle, _, uuid = data
            key_name = self._target_uuids.get(bytes(uuid))
            if key_name:
                self._handles[key_name] = value_handle
        elif event == _IRQ_GATTC_CHARACTERISTIC_DONE:
            self._chars_done = True
        elif event == _IRQ_GATTC_WRITE_DONE:
            self._write_done = True
        elif event in (_IRQ_GATTC_NOTIFY, _IRQ_GATTC_INDICATE):
            conn_handle, value_handle, notify_data = data
            if conn_handle == self._conn_handle:
                self._notify_queue.append((value_handle, bytes(notify_data)))

    def connect(self, timeout_ms: int = 12000) -> None:
        """Connect to the lock, discover characteristics, and run 4-step AES handshake."""
        if self.is_connected():
            self._touch_activity()
            return
        if self._ble is None:
            raise YaleBLEError("ubluetooth.BLE is unavailable")

        self._ble.active(True)
        self._ble.irq(self._irq)

        self._connected = False
        self._is_secure = False
        self._handles.clear()
        self._notify_queue.clear()
        self._service_range = None
        self._services_done = False
        self._chars_done = False

        # Connect (try public addr_type=0, fallback to random=1 if needed)
        connected = False
        for addr_type in (0, 1):
            self._ble.gap_connect(addr_type, self.addr_bytes)
            deadline = _ticks_ms() + (timeout_ms // 2)
            while not self._connected and _ticks_diff(deadline, _ticks_ms()) > 0:
                self._feed_wdt()
                _sleep_ms(20)
            if self._connected:
                connected = True
                break
            try:
                self._ble.gap_disconnect(0)
            except Exception:  # noqa: BLE001, S110
                pass

        if not connected or self._conn_handle is None:
            raise YaleBLEError(f"Timed out connecting to lock {self.address}")

        try:
            self._discover_characteristics(timeout_ms)
            self._enable_notifications("secure_read")
            self._enable_notifications("read")
            self._setup_session()
            self._touch_activity()
        except Exception:
            self.disconnect()
            raise

    def _discover_characteristics(self, timeout_ms: int) -> None:
        assert self._conn_handle is not None
        self._ble.gattc_discover_services(self._conn_handle)
        deadline = _ticks_ms() + timeout_ms
        while not self._services_done and _ticks_diff(deadline, _ticks_ms()) > 0:
            if not self._connected:
                raise YaleDisconnectedError("Disconnected during service discovery")
            self._feed_wdt()
            _sleep_ms(10)

        start_h, end_h = self._service_range if self._service_range else (1, 0xFFFF)
        self._ble.gattc_discover_characteristics(self._conn_handle, start_h, end_h)
        while not self._chars_done and _ticks_diff(deadline, _ticks_ms()) > 0:
            if not self._connected:
                raise YaleDisconnectedError("Disconnected during characteristic discovery")
            self._feed_wdt()
            _sleep_ms(10)

        for req in ("write", "read", "secure_write", "secure_read"):
            if req not in self._handles:
                raise YaleBLEError(f"Missing Yale GATT characteristic: {req}")

    def _enable_notifications(self, char_name: str) -> None:
        if self._conn_handle is None:
            return
        cccd_handle = self._handles[char_name] + 1
        self._write_done = False
        self._ble.gattc_write(self._conn_handle, cccd_handle, b"\x03\x00", 1)
        deadline = _ticks_ms() + 2000
        while not self._write_done and _ticks_diff(deadline, _ticks_ms()) > 0:
            _sleep_ms(10)

    def _write_and_wait(
        self,
        write_char: str,
        read_char: str,
        encrypted_frame: bytes,
        session: BaseSession,
        matcher: object = None,
        timeout_ms: int = 8000,
    ) -> bytes:
        if not self._connected or self._conn_handle is None:
            raise YaleDisconnectedError("Lock is not connected")

        self._notify_queue.clear()
        self._write_done = False
        self._ble.gattc_write(self._conn_handle, self._handles[write_char], encrypted_frame, 1)
        self._touch_activity()

        deadline = _ticks_ms() + timeout_ms
        read_handle = self._handles[read_char]

        while _ticks_diff(deadline, _ticks_ms()) > 0:
            if not self._connected:
                raise YaleDisconnectedError("Disconnected while waiting for response")
            self._feed_wdt()
            while self._notify_queue:
                h, raw = self._notify_queue.pop(0)
                if h != read_handle or len(raw) != RESPONSE_FRAME_LEN:
                    continue
                dec = session.decrypt(raw)
                session.validate_response(dec)
                self._touch_activity()
                if matcher is None or matcher(dec):
                    return dec
            _sleep_ms(10)

        raise YaleBLEError(f"Timeout waiting for response on {read_char}")

    def _setup_session(self) -> None:
        self._secure_session = SecureSession(self.key_slot)
        self._secure_session.set_key(self.key)
        self._session = Session()

        handshake_keys = os.urandom(16)

        # Step 1 & 2: SEC_LOCK_TO_MOBILE_KEY_EXCHANGE (0x01 -> 0x02)
        cmd1 = self._secure_session.build_command(0x01)
        cmd1[0x04:0x0C] = handshake_keys[0:8]
        self._secure_session.write_checksum(cmd1)
        resp1 = self._write_and_wait(
            "secure_write",
            "secure_read",
            self._secure_session.encrypt(cmd1),
            self._secure_session,
        )
        if resp1[0x00] != 0x02:
            raise YaleAuthError(f"Unexpected handshake step 2 response: 0x{resp1[0x00]:02x}")

        self._is_secure = True
        session_key = bytearray(16)
        session_key[0:8] = handshake_keys[0:8]
        session_key[8:16] = resp1[0x04:0x0C]

        self._secure_session.set_key(session_key)

        # Step 3 & 4: SEC_INITIALIZATION_COMMAND (0x03 -> 0x04)
        cmd2 = self._secure_session.build_command(0x03)
        cmd2[0x04:0x0C] = handshake_keys[8:16]
        self._secure_session.write_checksum(cmd2)
        resp2 = self._write_and_wait(
            "secure_write",
            "secure_read",
            self._secure_session.encrypt(cmd2),
            self._secure_session,
        )
        if resp2[0x00] != 0x04:
            raise YaleAuthError(f"Unexpected handshake step 4 response: 0x{resp2[0x00]:02x}")

        self._session.set_key(session_key)

    def disconnect(self) -> None:
        """Cleanly shut down secure session and disconnect BLE link."""
        if self._ble is not None and self._conn_handle is not None:
            if self._is_secure and self._secure_session is not None:
                try:
                    cmd = self._secure_session.build_command(0x05)
                    cmd[0x11] = 0x00
                    self._secure_session.write_checksum(cmd)
                    self._write_and_wait(
                        "secure_write",
                        "secure_read",
                        self._secure_session.encrypt(cmd),
                        self._secure_session,
                        timeout_ms=1500,
                    )
                except Exception:  # noqa: BLE001, S110
                    pass
            try:
                self._ble.gap_disconnect(self._conn_handle)
            except Exception:  # noqa: BLE001, S110
                pass
        self._connected = False
        self._is_secure = False
        self._conn_handle = None

    def _exec_session_cmd(
        self, cmd: bytearray, matcher: object = None, timeout_ms: int = 8000
    ) -> bytes:
        self.connect()
        assert self._session is not None
        enc = self._session.encrypt(cmd)
        return self._write_and_wait(
            "write", "read", enc, self._session, matcher=matcher, timeout_ms=timeout_ms
        )

    def get_status(self) -> dict:
        """Query lock status, door status, and battery level."""
        self.connect()
        assert self._session is not None

        def _poll_status(subtype: int) -> bytes:
            cmd = self._session.build_command(CMD_GETSTATUS, bytes([subtype]))
            return self._exec_session_cmd(
                cmd,
                matcher=lambda d: (
                    d[0] in (0xAA, 0xBB) and d[1] == CMD_GETSTATUS and d[4] == subtype
                ),
            )

        lock_resp = _poll_status(STATUS_LOCK_ONLY)
        lock_status = LOCK_STATUS_MAP.get(lock_resp[8], "unknown")

        door_resp = _poll_status(STATUS_DOOR_ONLY)
        door_status = DOOR_STATUS_MAP.get(door_resp[8], "unknown")

        bat_resp = _poll_status(STATUS_BATTERY)
        voltage = int.from_bytes(bat_resp[8:10], "little") / 1000.0
        battery_pct = convert_voltage_to_percentage(voltage / 4.0)

        return {
            "address": self.address,
            "lock_status": lock_status,
            "door_status": door_status,
            "battery": battery_pct,
            "voltage": round(voltage, 3),
        }

    def set_rtc(self, timestamp: int | None = None) -> int:
        """Synchronize lock internal RTC clock to UTC Unix timestamp."""
        self.connect()
        assert self._session is not None
        ts = unix_time(timestamp)
        cmd = build_set_rtc_command(self._session, ts)
        resp = self._exec_session_cmd(
            cmd, matcher=lambda d: d[0] in (0xAA, 0xBB) and d[1] == CMD_SET_RTC
        )
        if resp[15] != 0:
            raise YaleBLEError(f"CMD_SET_RTC rejected: 0x{resp[15]:02x}", code=resp[15])
        return ts

    def lock(self) -> dict:
        """Command the lock to lock."""
        self.connect()
        assert self._session is not None
        cmd = self._session.build_command(CMD_LOCK, b"\x00")
        resp = self._exec_session_cmd(
            cmd,
            matcher=lambda d: d[0] in (0xAA, 0xBB) and d[1] == CMD_LOCK,
            timeout_ms=12000,
        )
        if resp[15] != 0:
            raise YaleBLEError(f"Lock failed: 0x{resp[15]:02x}", code=resp[15])
        return self.get_status()

    def unlock(self) -> dict:
        """Command the lock to unlock."""
        self.connect()
        assert self._session is not None
        cmd = self._session.build_command(CMD_UNLOCK, b"\x00")
        resp = self._exec_session_cmd(
            cmd,
            matcher=lambda d: d[0] in (0xAA, 0xBB) and d[1] == CMD_UNLOCK,
            timeout_ms=12000,
        )
        if resp[15] != 0:
            raise YaleBLEError(f"Unlock failed: 0x{resp[15]:02x}", code=resp[15])
        return self.get_status()

    def delete_pin(self, slot: int) -> bool:
        """Clear keypad slot."""
        self.connect()
        assert self._session is not None
        cmd = build_clear_pin_command(self._session, slot)
        resp = self._exec_session_cmd(
            cmd, matcher=lambda d: d[0] in (0xAA, 0xBB) and d[1] == CMD_KEYCODE_CLEAR
        )
        if resp[15] != 0:
            raise YaleBLEError(f"delete_pin failed: 0x{resp[15]:02x}", code=resp[15])
        return True

    def add_pin(
        self,
        pin: str,
        slot: int,
        valid_from: int | None = None,
        valid_to: int | None = None,
    ) -> dict:
        """Program a 4-6 digit PIN into slot with optional UTC schedule."""
        validate_pin(pin)
        if slot < 1:
            raise ValueError("Slot must be 1 or higher")
        self.connect()
        assert self._session is not None

        self.delete_pin(slot)

        cmd_set = build_set_pin_command(self._session, pin)
        resp_set = self._exec_session_cmd(
            cmd_set, matcher=lambda d: d[0] in (0xAA, 0xBB) and d[1] == CMD_KEYCODE_SET
        )
        if resp_set[15] != 0:
            raise YaleBLEError(f"KEYCODE_SET failed: 0x{resp_set[15]:02x}", code=resp_set[15])

        cmd_acc = build_schedule_command(self._session, valid_from=valid_from, valid_to=valid_to)
        resp_acc = self._exec_session_cmd(
            cmd_acc, matcher=lambda d: d[0] in (0xAA, 0xBB) and d[1] == CMD_KEYCODE_ACCESS
        )
        if resp_acc[15] != 0:
            raise YaleBLEError(f"KEYCODE_ACCESS failed: 0x{resp_acc[15]:02x}", code=resp_acc[15])

        cmd_com = build_commit_pin_command(self._session, pin, slot)
        resp_com = self._exec_session_cmd(
            cmd_com, matcher=lambda d: d[0] in (0xAA, 0xBB) and d[1] == CMD_KEYCODE_COMMIT
        )
        if resp_com[15] != 0:
            raise YaleBLEError(f"KEYCODE_COMMIT failed: 0x{resp_com[15]:02x}", code=resp_com[15])

        return {
            "slot": slot,
            "pin": pin,
            "valid_from": valid_from,
            "valid_to": valid_to,
        }

    def list_pins(self, max_slots: int = 10) -> list[dict]:
        """Read programmed PINs from slots 1..max_slots-1."""
        self.connect()
        assert self._session is not None
        pins = []
        for slot in range(1, max_slots):
            cmd = build_get_pin_command(self._session, slot)
            resp = self._exec_session_cmd(
                cmd,
                matcher=lambda d, s=slot: (
                    d[0] in (0xAA, 0xBB)
                    and d[1] == CMD_KEYCODE_GET
                    and int.from_bytes(d[4:6], "little") == s
                ),
            )
            if resp[15] != 0:
                continue
            pin = decode_bcd_pin(resp[6:13])
            if pin:
                pins.append({"slot": slot, "pin": pin})
        return pins
