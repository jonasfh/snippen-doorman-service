"""Unit tests for firmware/micropython/wifi.py."""

from __future__ import annotations

import sys
from collections.abc import Generator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIRMWARE_DIR = REPO_ROOT / "firmware" / "micropython"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(FIRMWARE_DIR) not in sys.path:
    sys.path.insert(0, str(FIRMWARE_DIR))

from tests.mocks.micropython_mocks import MicroPythonEnvironment, MockWLAN


@pytest.fixture
def mpy_env() -> Generator[MicroPythonEnvironment]:
    env = MicroPythonEnvironment()
    env.install()
    sys.modules.pop("wifi", None)
    yield env
    env.uninstall()
    sys.modules.pop("wifi", None)


def test_scan_networks_sorted_and_deduped(mpy_env: MicroPythonEnvironment) -> None:
    import wifi

    wlan = MockWLAN(0)
    wlan._scan_results = [
        (b"WeakAP", b"\x01\x02\x03\x04\x05\x06", 1, -80, 3, 0),
        (b"StrongAP", b"\x11\x22\x33\x44\x55\x66", 6, -45, 3, 0),
        (b"StrongAP", b"\x11\x22\x33\x44\x55\x67", 6, -50, 3, 0),
        (b"", b"\xaa\xbb\xcc\xdd\xee\xff", 1, -40, 0, 0),
        (b"TooWeak", b"\xaa\xbb\xcc\xdd\xee\x01", 1, -95, 3, 0),
    ]

    results = wifi.scan_networks(max_results=5, min_rssi=-85)
    assert len(results) == 2
    assert results[0]["ssid"] == "StrongAP"
    assert results[0]["rssi"] == -45
    assert results[1]["ssid"] == "WeakAP"


def test_connect_wifi_success_and_is_connected(mpy_env: MicroPythonEnvironment) -> None:
    import wifi

    assert wifi.is_connected() is False
    ok = wifi.connect_wifi("SnippenGuest", "secret123", timeout_sec=5)
    assert ok is True
    assert wifi.is_connected() is True
    assert wifi.ensure_connected("SnippenGuest", "secret123") is True


def test_connect_wifi_rejects_empty_ssid(mpy_env: MicroPythonEnvironment) -> None:
    import wifi

    assert wifi.connect_wifi("", "secret") is False


def test_test_connection_success_and_empty_ssid(mpy_env: MicroPythonEnvironment) -> None:
    import wifi

    err = wifi.test_connection("")
    assert err["status"] == "error"
    assert err["connected"] is False

    res = wifi.test_connection("SnippenGuest", "pass")
    assert res["status"] == "ok"
    assert res["connected"] is True
    assert res["ip"] == "192.168.1.100"
