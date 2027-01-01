"""Onboard RGB status LED driver for Snippen Doorman ESP32-S3 (Issue #125).

Provides a simple non-blocking visual UI for Wi-Fi, BLE provisioning, and door lock
connectivity, while remaining a safe no-op on boards without an RGB LED or in CPython tests.
"""

try:
    import utime as time
except ImportError:
    import time

try:
    from machine import Pin
except ImportError:
    Pin = None

try:
    import neopixel
except ImportError:
    neopixel = None


def _get_ticks_ms() -> int:
    """Return current millisecond timestamp across MicroPython and CPython."""
    if hasattr(time, "ticks_ms"):
        return time.ticks_ms()
    return int(time.time() * 1000)


def _ticks_diff(t1: int, t2: int) -> int:
    """Calculate elapsed milliseconds handling MicroPython ticks wraparound."""
    if hasattr(time, "ticks_diff"):
        return time.ticks_diff(t1, t2)
    return t1 - t2


# (primary_rgb, secondary_rgb, toggle_period_ms)
# toggle_period_ms == 0 means solid color.
LED_PATTERNS: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], int]] = {
    "off": ((0, 0, 0), (0, 0, 0), 0),
    "booting": ((255, 160, 0), (0, 0, 0), 500),
    "wifi_connecting": ((255, 160, 0), (0, 0, 0), 500),
    "wifi_error": ((255, 0, 0), (0, 0, 0), 250),
    "ble_provisioning": ((0, 0, 255), (0, 0, 0), 500),
    "syncing": ((180, 180, 180), (180, 180, 180), 0),
    "ok": ((0, 255, 0), (0, 255, 0), 0),
    "door_degraded": ((255, 60, 0), (180, 0, 255), 1000),
}


def resolve_sync_led_state(
    res: dict,
    locks_config: list | None = None,
    last_telemetry: list | None = None,
) -> str:
    """Map sync cycle outcome and lock telemetry to an LED status state."""
    if not res or not res.get("ok"):
        reason = (res or {}).get("reason", "")
        if reason in ("wifi_disconnected", "no_wifi_configured"):
            return "wifi_error"
        return "door_degraded"

    configured = locks_config or []
    if configured:
        telemetry_by_mac = {
            str(entry.get("address", "")).upper(): entry
            for entry in (last_telemetry or [])
            if isinstance(entry, dict)
        }
        for lock_cfg in configured:
            mac = str(lock_cfg.get("ble_mac", "")).upper()
            entry = telemetry_by_mac.get(mac)
            if entry is None or entry.get("error"):
                return "door_degraded"

    return "ok"


class StatusLed:
    """Controls a single onboard WS2812/NeoPixel RGB LED for connection status."""

    def __init__(
        self,
        pin_id: int | None = None,
        brightness: int = 30,
        np: object | None = None,
    ) -> None:
        self.pin_id = pin_id
        self.brightness = max(1, min(255, int(brightness)))
        self.state = "off"
        self._phase_on = True
        self._last_toggle_ms = _get_ticks_ms()
        self._last_written: tuple[int, int, int] | None = None

        if np is not None:
            self._np = np
        elif pin_id is not None and Pin is not None and neopixel is not None:
            try:
                self._np = neopixel.NeoPixel(Pin(int(pin_id), getattr(Pin, "OUT", 1)), 1)
            except Exception as exc:  # noqa: BLE001
                print(f"[led] Warning: Failed to initialize NeoPixel on GPIO{pin_id}: {exc}")
                self._np = None
        else:
            self._np = None

    def _scale(self, rgb: tuple[int, int, int]) -> tuple[int, int, int]:
        scale = self.brightness / 255.0
        return (
            int(rgb[0] * scale),
            int(rgb[1] * scale),
            int(rgb[2] * scale),
        )

    def _write_rgb(self, rgb: tuple[int, int, int]) -> None:
        if self._np is None:
            return
        scaled = self._scale(rgb)
        if scaled == self._last_written:
            return
        try:
            self._np[0] = scaled
            self._np.write()
            self._last_written = scaled
        except Exception:  # noqa: BLE001, S110
            pass

    def set_state(self, state: str, now_ms: int | None = None) -> None:
        """Set current LED status state and immediately update output."""
        if state not in LED_PATTERNS:
            state = "off"
        if state != self.state:
            self.state = state
            self._phase_on = True
            self._last_toggle_ms = _get_ticks_ms() if now_ms is None else now_ms
        primary, _, _ = LED_PATTERNS[self.state]
        self._write_rgb(primary if self._phase_on else LED_PATTERNS[self.state][1])

    def tick(self, now_ms: int | None = None) -> None:
        """Advance non-blocking blink/alternation pattern."""
        if self._np is None:
            return
        primary, secondary, period_ms = LED_PATTERNS.get(self.state, LED_PATTERNS["off"])
        if period_ms <= 0:
            self._write_rgb(primary)
            return
        now = _get_ticks_ms() if now_ms is None else now_ms
        if _ticks_diff(now, self._last_toggle_ms) >= period_ms:
            self._last_toggle_ms = now
            self._phase_on = not self._phase_on
            self._write_rgb(primary if self._phase_on else secondary)
