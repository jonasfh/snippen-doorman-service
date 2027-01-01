"""Unit tests for RGB status_led.py and board profile LED config (Issue #125)."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FIRMWARE_DIR = REPO_ROOT / "firmware" / "micropython"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(FIRMWARE_DIR) not in sys.path:
    sys.path.insert(0, str(FIRMWARE_DIR))

from firmware.micropython.config import get_default_config
from firmware.micropython.status_led import StatusLed, resolve_sync_led_state


class MockNeoPixel:
    """Minimal NeoPixel mock recording written RGB values."""

    def __init__(self) -> None:
        self.pixels: list[tuple[int, int, int]] = [(0, 0, 0)]
        self.write_count = 0

    def __setitem__(self, idx: int, val: tuple[int, int, int]) -> None:
        self.pixels[idx] = val

    def __getitem__(self, idx: int) -> tuple[int, int, int]:
        return self.pixels[idx]

    def write(self) -> None:
        self.write_count += 1


def test_board_profile_rgb_led_defaults() -> None:
    s3_cfg = get_default_config("esp32_s3_n16r8")
    assert s3_cfg["pin_rgb_led"] == 48
    assert s3_cfg["rgb_led_brightness"] == 30

    lilygo_cfg = get_default_config("lilygo_t_sim7670e")
    assert lilygo_cfg["pin_rgb_led"] is None


def test_status_led_noop_when_pin_is_none() -> None:
    led = StatusLed(pin_id=None)
    led.set_state("ok")
    led.tick(now_ms=1000)
    assert led.state == "ok"


def test_status_led_solid_and_blink_patterns() -> None:
    np = MockNeoPixel()
    led = StatusLed(pin_id=48, brightness=255, np=np)

    led.set_state("ok", now_ms=0)
    assert np[0] == (0, 255, 0)
    writes_after_ok = np.write_count
    led.tick(now_ms=2000)
    assert np.write_count == writes_after_ok  # Solid state does not rewrite unnecessarily

    led.set_state("wifi_error", now_ms=100)
    assert np[0] == (255, 0, 0)
    led.tick(now_ms=200)  # < 250ms period -> still on
    assert np[0] == (255, 0, 0)
    led.tick(now_ms=360)  # >= 250ms -> toggled off
    assert np[0] == (0, 0, 0)
    led.tick(now_ms=620)  # >= 250ms -> toggled back on
    assert np[0] == (255, 0, 0)


def test_resolve_sync_led_state() -> None:
    locks = [
        {"name": "Festsalen", "ble_mac": "98:1B:B5:0B:BB:35"},
        {"name": "Peisestua", "ble_mac": "98:1B:B5:0C:DF:4A"},
    ]

    assert (
        resolve_sync_led_state({"ok": False, "reason": "wifi_disconnected"}, locks, [])
        == "wifi_error"
    )
    assert (
        resolve_sync_led_state({"ok": False, "reason": "no_wifi_configured"}, locks, [])
        == "wifi_error"
    )
    assert (
        resolve_sync_led_state({"ok": False, "reason": "api_error"}, locks, []) == "door_degraded"
    )

    # Missing telemetry for one lock -> door_degraded
    assert (
        resolve_sync_led_state(
            {"ok": True},
            locks,
            [{"address": "98:1B:B5:0B:BB:35", "battery": 80}],
        )
        == "door_degraded"
    )

    # Error on one lock -> door_degraded
    assert (
        resolve_sync_led_state(
            {"ok": True},
            locks,
            [
                {"address": "98:1B:B5:0B:BB:35", "battery": 80},
                {"address": "98:1B:B5:0C:DF:4A", "error": "timeout"},
            ],
        )
        == "door_degraded"
    )

    # All locks healthy -> ok
    assert (
        resolve_sync_led_state(
            {"ok": True},
            locks,
            [
                {"address": "98:1B:B5:0B:BB:35", "battery": 80},
                {"address": "98:1B:B5:0C:DF:4A", "battery": 70},
            ],
        )
        == "ok"
    )
