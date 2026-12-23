"""Mock implementations of MicroPython built-in modules for host-side CPython unit testing."""

from __future__ import annotations

import sys
import types
from typing import Any, ClassVar, Self


class MockPin:
    IN = 0
    OUT = 1
    PULL_UP = 1
    PULL_DOWN = 2
    IRQ_RISING = 1
    IRQ_FALLING = 2
    IRQ_LOW_LEVEL = 4
    IRQ_HIGH_LEVEL = 8

    # Class-level pin state tracker for test assertions
    instances: ClassVar[dict[int, MockPin]] = {}

    def __init__(
        self, pin_id: int, mode: int = -1, pull: int = -1, value: int | None = None
    ) -> None:
        self.pin_id = pin_id
        self.mode = mode
        self.pull = pull
        self.irq_handler: Any = None
        self.irq_trigger: Any = None
        if value is not None:
            self._value = value
        elif pull == MockPin.PULL_UP:
            self._value = 1
        else:
            self._value = 0
        self.value_history: list[int] = [self._value]
        MockPin.instances[pin_id] = self

    def irq(self, handler: Any = None, trigger: Any = None) -> Self:
        self.irq_handler = handler
        self.irq_trigger = trigger
        return self

    def trigger_irq(self) -> None:
        if callable(self.irq_handler):
            self.irq_handler(self)

    def value(self, val: int | None = None) -> int:
        if val is not None:
            self._value = 1 if val else 0
            self.value_history.append(self._value)
            return self._value
        return self._value

    def on(self) -> None:
        self.value(1)

    def off(self) -> None:
        self.value(0)

    @classmethod
    def reset_registry(cls) -> None:
        cls.instances.clear()


class MockUART:
    instances: ClassVar[dict[int, MockUART]] = {}

    def __init__(
        self,
        uart_id: int,
        baudrate: int = 115200,
        tx: Any = None,
        rx: Any = None,
        timeout: int = 2000,
        **kwargs: Any,
    ) -> None:
        self.uart_id = uart_id
        self.baudrate = baudrate
        self.tx = tx
        self.rx = rx
        self.timeout = timeout
        self.extra_kwargs = kwargs
        self.written_data: list[bytes] = []
        self._read_buffer = bytearray()
        self.responder: Any = None
        self.auto_responses: dict[str, str | bytes] = {}
        MockUART.instances[uart_id] = self

    def write(self, data: bytes | str) -> int:
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.written_data.append(data)
        if self.responder is not None:
            res = self.responder(data)
            if res:
                self.feed_read(res)
        elif self.auto_responses:
            cmd_str = data.decode("utf-8", errors="ignore").strip()
            for pattern, resp in self.auto_responses.items():
                if pattern in cmd_str:
                    self.feed_read(resp)
                    break
        return len(data)

    def read(self, nbytes: int | None = None) -> bytes | None:
        if not self._read_buffer:
            return None
        if nbytes is None or nbytes >= len(self._read_buffer):
            out = bytes(self._read_buffer)
            self._read_buffer.clear()
            return out
        out = bytes(self._read_buffer[:nbytes])
        self._read_buffer = self._read_buffer[nbytes:]
        return out

    def readline(self) -> bytes | None:
        if not self._read_buffer:
            return None
        idx = self._read_buffer.find(b"\n")
        if idx == -1:
            return self.read()
        out = bytes(self._read_buffer[: idx + 1])
        self._read_buffer = self._read_buffer[idx + 1 :]
        return out

    def feed_read(self, data: bytes | str) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8")
        self._read_buffer.extend(data)

    def any(self) -> int:
        return len(self._read_buffer)

    @classmethod
    def reset_registry(cls) -> None:
        cls.instances.clear()


class MockWDT:
    _instance: MockWDT | None = None

    def __new__(cls, *args: object, **kwargs: object) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance.id = 0
            cls._instance.timeout = 5000
            cls._instance.feed_count = 0
        return cls._instance

    def __init__(self, id: int = 0, timeout: int = 5000) -> None:
        self.id = id
        self.timeout = timeout

    def feed(self) -> None:
        self.feed_count += 1

    @classmethod
    def reset_registry(cls) -> None:
        cls._instance = None


class MockTimer:
    ONE_SHOT = 0
    PERIODIC = 1
    instances: ClassVar[list[MockTimer]] = []

    def __init__(self, id: int = -1) -> None:
        self.id = id
        self.period = 0
        self.mode = MockTimer.PERIODIC
        self.callback: Any = None
        MockTimer.instances.append(self)

    def init(self, period: int = 1000, mode: int = 1, callback: Any = None) -> None:
        self.period = period
        self.mode = mode
        self.callback = callback

    def deinit(self) -> None:
        pass

    @classmethod
    def reset_registry(cls) -> None:
        cls.instances.clear()


class MockTime:
    def __init__(self) -> None:
        self.current_ms = 1_000_000
        self.sleep_history: list[tuple[str, int | float]] = []

    def sleep(self, seconds: float) -> None:
        self.sleep_history.append(("sleep", seconds))
        self.current_ms += int(seconds * 1000)

    def sleep_ms(self, ms: int) -> None:
        self.sleep_history.append(("sleep_ms", ms))
        self.current_ms += ms

    def sleep_us(self, us: int) -> None:
        self.sleep_history.append(("sleep_us", us))
        self.current_ms += max(1, us // 1000)

    def ticks_ms(self) -> int:
        return self.current_ms

    def ticks_us(self) -> int:
        return self.current_ms * 1000

    def ticks_diff(self, t1: int, t2: int) -> int:
        return t1 - t2

    def time(self) -> int:
        return self.current_ms // 1000

    def reset(self) -> None:
        self.current_ms = 1_000_000
        self.sleep_history.clear()


class MockWLAN:
    instances: ClassVar[dict[int, MockWLAN]] = {}

    def __new__(cls, interface_id: int) -> Self:
        if interface_id not in cls.instances:
            inst = super().__new__(cls)
            inst._init_wlan(interface_id)
            cls.instances[interface_id] = inst
        return cls.instances[interface_id]

    def _init_wlan(self, interface_id: int) -> None:
        self.interface_id = interface_id
        self._is_active = False
        self._is_connected = False
        self._connected_ssid: str | None = None
        self._ip_config = ("192.168.1.100", "255.255.255.0", "192.168.1.1", "8.8.8.8")
        self._scan_results: list[tuple] | None = None

    def __init__(self, interface_id: int) -> None:
        pass

    @classmethod
    def reset_registry(cls) -> None:
        cls.instances.clear()

    def active(self, is_active: bool | None = None) -> bool:
        if is_active is not None:
            self._is_active = bool(is_active)
        return self._is_active

    def connect(self, ssid: str, password: str = "") -> None:
        self._connected_ssid = ssid
        self._is_connected = True

    def disconnect(self) -> None:
        self._is_connected = False
        self._connected_ssid = None

    def isconnected(self) -> bool:
        return self._is_connected

    def ifconfig(
        self, config: tuple[str, str, str, str] | None = None
    ) -> tuple[str, str, str, str]:
        if config is not None:
            self._ip_config = config
        return self._ip_config

    def status(self) -> int:
        return 3 if self._is_connected else 0

    def scan(self) -> list[tuple]:
        if hasattr(self, "_scan_results") and self._scan_results is not None:
            return self._scan_results
        return [
            (b"SnippenGuest", b"\x11\x22\x33\x44\x55\x66", 1, -55, 3, 0),
            (b"OtherAP", b"\xaa\xbb\xcc\xdd\xee\xff", 6, -78, 4, 0),
        ]


class MockUUID:
    """Mock MicroPython bluetooth.UUID object."""

    def __init__(self, value: int | str | bytes) -> None:
        if isinstance(value, int):
            self.value = value
            self._bytes = bytes([value & 0xFF, (value >> 8) & 0xFF])
            self._str = f"{value:04x}"
        elif isinstance(value, str):
            clean = value.lower().replace("-", "")
            self.value = clean
            raw = bytes.fromhex(clean)
            self._bytes = raw[::-1]
            self._str = value.lower()
        elif isinstance(value, (bytes, bytearray)):
            self.value = bytes(value)
            self._bytes = bytes(value)
            self._str = bytes(value).hex()
        else:
            self.value = str(value)
            self._bytes = str(value).encode("utf-8")
            self._str = str(value)

    def __bytes__(self) -> bytes:
        return self._bytes

    def __eq__(self, other: object) -> bool:
        if isinstance(other, MockUUID):
            return self._str == other._str or self.value == other.value
        if isinstance(other, (str, int, bytes)):
            return self == MockUUID(other)
        return False

    def __repr__(self) -> str:
        return f"UUID('{self._str}')"


class MockBLE:
    """Mock MicroPython bluetooth.BLE interface."""

    _instance: ClassVar[MockBLE | None] = None

    def __new__(cls) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._init_mock()
        return cls._instance

    def _init_mock(self) -> None:
        self._is_active = False
        self._irq_handler: Any = None
        self._services: list[Any] = []
        self._handles: dict[int, bytearray] = {}
        self._next_handle = 1
        self._is_advertising = False
        self._adv_interval_us: int | None = None
        self._adv_data: bytes | None = None
        self._resp_data: bytes | None = None
        self._mac = (0, b"\x12\x34\x56\x78\x9a\xbc")
        self._gap_name = "MockBLE"
        self._connected_centrals: set[int] = set()
        self._notifications: list[tuple[int, int, bytes]] = []
        self._central_conn_handle = 10
        self._gattc_write_handler: Any = None
        self._gattc_services: list[tuple[int, int, Any]] = []
        self._gattc_chars: list[tuple[int, int, int, Any]] = []

    @classmethod
    def reset_instance(cls) -> None:
        if cls._instance is not None:
            cls._instance._init_mock()

    def active(self, value: bool | None = None) -> bool:
        if value is not None:
            self._is_active = bool(value)
            if not self._is_active:
                self._is_advertising = False
                self._connected_centrals.clear()
        return self._is_active

    def config(self, param: str | None = None, **kwargs: Any) -> Any:
        if "gap_name" in kwargs:
            self._gap_name = kwargs["gap_name"]
        if param == "mac":
            return self._mac
        if param == "gap_name":
            return self._gap_name
        return None

    def irq(self, handler: Any) -> None:
        self._irq_handler = handler

    def gatts_register_services(self, services: tuple[Any, ...]) -> tuple[tuple[int, ...], ...]:
        result = []
        for service in services:
            _service_uuid, chars = service
            char_handles = []
            for _char_def in chars:
                handle = self._next_handle
                self._next_handle += 1
                self._handles[handle] = bytearray()
                char_handles.append(handle)
            result.append(tuple(char_handles))
        self._services.extend(services)
        return tuple(result)

    def gatts_read(self, handle: int) -> bytes:
        return bytes(self._handles.get(handle, b""))

    def gatts_set_buffer(self, handle: int, length: int, append: bool = False) -> None:
        """Mock gatts_set_buffer."""

    def gatts_write(self, handle: int, data: bytes | str) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8")
        self._handles[handle] = bytearray(data)

    def gatts_notify(self, conn_handle: int, handle: int, data: bytes | str | None = None) -> None:
        if data is not None:
            if isinstance(data, str):
                data = data.encode("utf-8")
            self.gatts_write(handle, data)
        payload = self.gatts_read(handle)
        self._notifications.append((conn_handle, handle, payload))

    def gap_advertise(
        self,
        interval_us: int | None,
        adv_data: bytes | None = None,
        resp_data: bytes | None = None,
        connectable: bool = True,
    ) -> None:
        if interval_us is None:
            self._is_advertising = False
            self._adv_data = None
            self._resp_data = None
        else:
            if adv_data is not None and len(adv_data) > 31:
                raise ValueError("buffer too long")
            if resp_data is not None and len(resp_data) > 31:
                raise ValueError("buffer too long")
            self._is_advertising = True
            self._adv_interval_us = interval_us
            self._adv_data = adv_data
            self._resp_data = resp_data

    # Helper methods for simulation in unit tests
    def simulate_connect(
        self,
        conn_handle: int = 1,
        addr_type: int = 0,
        addr: bytes = b"\xaa\xbb\xcc\xdd\xee\xff",
    ) -> None:
        self._connected_centrals.add(conn_handle)
        if self._irq_handler:
            self._irq_handler(1, (conn_handle, addr_type, addr))

    def simulate_disconnect(
        self,
        conn_handle: int = 1,
        addr_type: int = 0,
        addr: bytes = b"\xaa\xbb\xcc\xdd\xee\xff",
    ) -> None:
        self._connected_centrals.discard(conn_handle)
        if self._irq_handler:
            self._irq_handler(2, (conn_handle, addr_type, addr))

    def simulate_write(self, value_handle: int, data: bytes | str, conn_handle: int = 1) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.gatts_write(value_handle, data)
        if self._irq_handler:
            self._irq_handler(3, (conn_handle, value_handle))

    # Central (GATT client) methods for NimBLE
    def gap_connect(self, addr_type: int, addr: bytes) -> None:
        if self._irq_handler:
            self._irq_handler(7, (self._central_conn_handle, addr_type, addr))

    def gap_disconnect(self, conn_handle: int) -> None:
        if self._irq_handler:
            self._irq_handler(8, (conn_handle, 0, b"\x00" * 6))

    def gattc_discover_services(self, conn_handle: int) -> None:
        if self._irq_handler:
            for start_h, end_h, uuid in self._gattc_services:
                self._irq_handler(9, (conn_handle, start_h, end_h, uuid))
            self._irq_handler(10, (conn_handle, 0))

    def gattc_discover_characteristics(
        self, conn_handle: int, start_handle: int, end_handle: int
    ) -> None:
        if self._irq_handler:
            for def_h, val_h, props, uuid in self._gattc_chars:
                self._irq_handler(11, (conn_handle, def_h, val_h, props, uuid))
            self._irq_handler(12, (conn_handle, 0))

    def gattc_write(
        self, conn_handle: int, value_handle: int, data: bytes | bytearray, mode: int = 0
    ) -> None:
        if self._gattc_write_handler:
            self._gattc_write_handler(conn_handle, value_handle, bytes(data), mode)
        if self._irq_handler:
            self._irq_handler(17, (conn_handle, value_handle, 0))

    def simulate_gattc_notify(self, conn_handle: int, value_handle: int, data: bytes) -> None:
        if self._irq_handler:
            self._irq_handler(18, (conn_handle, value_handle, data))


class MockResponse:
    """Mock HTTP response object matching MicroPython urequests."""

    def __init__(
        self,
        status_code: int = 200,
        json_data: Any = None,
        text: str = "",
        headers: dict | None = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self.text = text
        self.headers = headers or {}
        self.closed = False

    def json(self) -> Any:
        return self._json_data

    def close(self) -> None:
        self.closed = True


class MockURequests:
    """Mock MicroPython urequests HTTP client."""

    def __init__(self) -> None:
        self.requests_log: list[dict[str, Any]] = []
        self.get_handler: Any = None
        self.post_handler: Any = None
        self.patch_handler: Any = None

    def get(self, url: str, headers: dict | None = None, **kwargs: Any) -> MockResponse:
        self.requests_log.append(
            {"method": "GET", "url": url, "headers": headers, "kwargs": kwargs}
        )
        if self.get_handler:
            return self.get_handler(url, headers, **kwargs)
        return MockResponse(200, json_data={"messages": []})

    def post(
        self,
        url: str,
        headers: dict | None = None,
        data: Any = None,
        json: Any = None,
        **kwargs: Any,
    ) -> MockResponse:
        self.requests_log.append(
            {
                "method": "POST",
                "url": url,
                "headers": headers,
                "data": data,
                "json": json,
                "kwargs": kwargs,
            }
        )
        if self.post_handler:
            return self.post_handler(url, headers, data=data, json=json, **kwargs)
        return MockResponse(200, json_data={"success": True})

    def patch(
        self,
        url: str,
        headers: dict | None = None,
        data: Any = None,
        json: Any = None,
        **kwargs: Any,
    ) -> MockResponse:
        self.requests_log.append(
            {
                "method": "PATCH",
                "url": url,
                "headers": headers,
                "data": data,
                "json": json,
                "kwargs": kwargs,
            }
        )
        if self.patch_handler:
            return self.patch_handler(url, headers, data=data, json=json, **kwargs)
        return MockResponse(200, json_data={"success": True})


class MicroPythonEnvironment:
    """Context manager / fixture helper to install mock MicroPython modules into sys.modules."""

    def __init__(self) -> None:
        self.mock_time = MockTime()
        self.mock_urequests = MockURequests()
        self.reset_called = False

    def install(self) -> None:
        import binascii
        import hashlib
        import os

        MockPin.reset_registry()
        MockUART.reset_registry()
        MockWLAN.reset_registry()
        MockBLE.reset_instance()
        MockWDT.reset_registry()
        MockTimer.reset_registry()
        self.mock_time.reset()
        self.reset_called = False

        # Build machine module
        machine_mod = types.ModuleType("machine")
        machine_mod.Pin = MockPin  # type: ignore[attr-defined]
        machine_mod.UART = MockUART  # type: ignore[attr-defined]
        machine_mod.WDT = MockWDT  # type: ignore[attr-defined]
        machine_mod.Timer = MockTimer  # type: ignore[attr-defined]

        def _reset() -> None:
            self.reset_called = True

        machine_mod.reset = _reset  # type: ignore[attr-defined]
        sys.modules["machine"] = machine_mod

        # Build network module
        network_mod = types.ModuleType("network")
        network_mod.STA_IF = 0  # type: ignore[attr-defined]
        network_mod.AP_IF = 1  # type: ignore[attr-defined]
        network_mod.WLAN = MockWLAN  # type: ignore[attr-defined]
        sys.modules["network"] = network_mod

        # Build bluetooth / ubluetooth module
        bt_mod = types.ModuleType("bluetooth")
        bt_mod.BLE = MockBLE  # type: ignore[attr-defined]
        bt_mod.UUID = MockUUID  # type: ignore[attr-defined]
        bt_mod.FLAG_READ = 0x0002  # type: ignore[attr-defined]
        bt_mod.FLAG_WRITE = 0x0008  # type: ignore[attr-defined]
        bt_mod.FLAG_NOTIFY = 0x0010  # type: ignore[attr-defined]
        sys.modules["bluetooth"] = bt_mod
        sys.modules["ubluetooth"] = bt_mod

        # Patch or provide utime / time
        utime_mod = types.ModuleType("utime")
        utime_mod.sleep = self.mock_time.sleep  # type: ignore[attr-defined]
        utime_mod.sleep_ms = self.mock_time.sleep_ms  # type: ignore[attr-defined]
        utime_mod.sleep_us = self.mock_time.sleep_us  # type: ignore[attr-defined]
        utime_mod.ticks_ms = self.mock_time.ticks_ms  # type: ignore[attr-defined]
        utime_mod.ticks_us = self.mock_time.ticks_us  # type: ignore[attr-defined]
        utime_mod.ticks_diff = self.mock_time.ticks_diff  # type: ignore[attr-defined]
        utime_mod.time = self.mock_time.time  # type: ignore[attr-defined]
        sys.modules["utime"] = utime_mod

        # Provide urequests module
        urequests_mod = types.ModuleType("urequests")
        urequests_mod.get = self.mock_urequests.get  # type: ignore[attr-defined]
        urequests_mod.post = self.mock_urequests.post  # type: ignore[attr-defined]
        urequests_mod.patch = self.mock_urequests.patch  # type: ignore[attr-defined]
        sys.modules["urequests"] = urequests_mod

        # Provide uos, uhashlib, ubinascii, cryptolib
        sys.modules["uos"] = os
        sys.modules["uhashlib"] = hashlib
        sys.modules["ubinascii"] = binascii
        sys.modules["cryptolib"] = _build_mock_cryptolib()

    def uninstall(self) -> None:
        sys.modules.pop("machine", None)
        sys.modules.pop("network", None)
        sys.modules.pop("bluetooth", None)
        sys.modules.pop("ubluetooth", None)
        sys.modules.pop("utime", None)
        sys.modules.pop("urequests", None)
        sys.modules.pop("uos", None)
        sys.modules.pop("uhashlib", None)
        sys.modules.pop("ubinascii", None)
        sys.modules.pop("cryptolib", None)
        MockPin.reset_registry()
        MockUART.reset_registry()
        MockWLAN.reset_registry()
        MockBLE.reset_instance()


def _build_mock_cryptolib() -> types.ModuleType:
    """Build a mock MicroPython cryptolib module backed by cryptography AES."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    class MockAES:
        def __init__(self, key: bytes, mode: int, iv: bytes | None = None) -> None:
            if mode == 1:
                cipher = Cipher(algorithms.AES(key), modes.ECB())
            elif mode == 2:
                cipher = Cipher(algorithms.AES(key), modes.CBC(iv or bytes(16)))
            else:
                raise ValueError(f"Unsupported AES mode: {mode}")
            self._enc = cipher.encryptor()
            self._dec = cipher.decryptor()

        def encrypt(self, data: bytes) -> bytes:
            return self._enc.update(bytes(data))

        def decrypt(self, data: bytes) -> bytes:
            return self._dec.update(bytes(data))

    mod = types.ModuleType("cryptolib")
    mod.aes = MockAES  # type: ignore[attr-defined]
    return mod
