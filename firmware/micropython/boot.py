"""Boot initialization for Snippen Doorman ESP32 Gateway (MicroPython).

Handles hardware watchdog timer feeding during boot/REPL and OTA pending rollback checks.
Executed automatically by MicroPython upon boot.
"""

try:
    import utime as time
except ImportError:
    import time

try:
    import ujson as json
except ImportError:
    import json

try:
    import uos as os
except ImportError:
    import os

try:
    from config import load_config
except ImportError:

    def load_config():  # type: ignore[misc]
        return {}


wdt_feed_timer = None

OTA_PENDING_FILE = "ota_pending.json"
OTA_FAILED_FILE = "ota_failed.json"


def _feed_wdt_if_active() -> None:
    """Feed machine.WDT with 60s timeout so default 5s timeout is never reconfigured."""
    try:
        import machine  # type: ignore[import-not-found]

        if hasattr(machine, "WDT"):
            machine.WDT(timeout=60000).feed()
    except Exception:  # noqa: BLE001, S110
        pass


def stop_wdt_feed_timer() -> None:
    """Stop the periodic background WDT feed timer when main loop takes over."""
    global wdt_feed_timer
    if wdt_feed_timer is not None:
        try:
            if hasattr(wdt_feed_timer, "deinit"):
                wdt_feed_timer.deinit()
        except Exception:  # noqa: BLE001, S110
            pass
        wdt_feed_timer = None


def _start_wdt_feed_timer() -> None:
    """Start periodic background timer to keep hardware watchdog fed during REPL / deployment."""
    global wdt_feed_timer
    try:
        import machine  # type: ignore[import-not-found]

        if hasattr(machine, "Timer"):
            if wdt_feed_timer is None:
                wdt_feed_timer = machine.Timer(-1)
            wdt_feed_timer.init(
                period=1000,
                mode=machine.Timer.PERIODIC,
                callback=lambda _t: _feed_wdt_if_active(),
            )
    except Exception:  # noqa: BLE001, S110
        pass


def sleep_ms_feeding_wdt(duration_ms: int) -> None:
    """Sleep for duration_ms while periodically feeding the hardware watchdog."""
    remaining = duration_ms
    while remaining > 0:
        chunk = min(remaining, 250)
        if hasattr(time, "sleep_ms"):
            time.sleep_ms(chunk)
        else:
            time.sleep(chunk / 1000.0)
        _feed_wdt_if_active()
        remaining -= chunk


def rollback_ota(ota_data: dict | None = None) -> bool:
    """Restore all active firmware files from their .bak backups (Safe Mode / Rollback)."""
    if ota_data is None:
        try:
            with open(OTA_PENDING_FILE, "r") as f:
                ota_data = json.load(f)
        except Exception:  # noqa: BLE001
            ota_data = {}

    target_version = ota_data.get("version") if isinstance(ota_data, dict) else None
    if target_version:
        try:
            with open(OTA_FAILED_FILE, "w") as f:
                json.dump(
                    {
                        "failed_version": target_version,
                        "reason": "boot_rollback",
                        "time": time.time(),
                    },
                    f,
                )
            print(
                f"[boot] Recorded failed version v{target_version} to {OTA_FAILED_FILE} (boot-loop guard)."
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[boot] Warning: Failed to record failed version to {OTA_FAILED_FILE}: {exc}")

    files = ota_data.get("files") if isinstance(ota_data, dict) else None
    if not files:
        try:
            files = [f[:-4] for f in os.listdir() if f.endswith(".bak")]
        except Exception:  # noqa: BLE001
            files = []

    restored = 0
    for filename in files:
        bak_file = f"{filename}.bak"
        new_file = f"{filename}.new"

        try:
            os.remove(new_file)
        except Exception:  # noqa: BLE001, S110
            pass

        try:
            os.stat(bak_file)
            try:
                os.remove(filename)
            except Exception:  # noqa: BLE001, S110
                pass
            os.rename(bak_file, filename)
            restored += 1
            print(f"[boot] Restored {filename} from {bak_file}")
        except Exception as exc:  # noqa: BLE001
            print(f"[boot] Warning: Could not restore {filename}: {exc}")

    try:
        os.remove(OTA_PENDING_FILE)
    except Exception:  # noqa: BLE001, S110
        pass

    print(f"[boot] Automatic rollback completed. Restored {restored} files.")
    return True


def check_and_handle_ota_pending() -> bool:
    """Inspect OTA status at boot. Trigger rollback if previous boot failed."""
    try:
        try:
            with open(OTA_PENDING_FILE, "r") as f:
                ota_data = json.load(f)
        except Exception:  # noqa: BLE001
            return False

        if not isinstance(ota_data, dict) or not ota_data.get("pending"):
            return False

        attempts = ota_data.get("boot_attempts", 0)
        max_attempts = ota_data.get("max_attempts", 1)
        target_version = ota_data.get("version", "unknown")

        if attempts >= max_attempts:
            print(
                f"[boot] CRITICAL: OTA update to v{target_version} crashed or was watchdog-reset before confirmation!"
            )
            print("[boot] Initiating automatic Safe Mode rollback from .bak files...")
            return rollback_ota(ota_data)

        print(f"[boot] OTA pending verification (attempt {attempts + 1}/{max_attempts}).")
        ota_data["boot_attempts"] = attempts + 1
        try:
            with open(OTA_PENDING_FILE, "w") as f:
                json.dump(ota_data, f)
        except Exception as exc:  # noqa: BLE001
            print(f"[boot] Warning: Failed to update boot_attempts: {exc}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[boot] Error during OTA pending check: {exc}")
        return False


def boot() -> bool:
    """Run hardware boot sequence."""
    _start_wdt_feed_timer()
    print("[boot] Snippen Doorman ESP32 starting boot sequence...")
    check_and_handle_ota_pending()
    try:
        load_config()
        print("[boot] Hardware initialization successful.")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[boot] ERROR during hardware initialization: {exc}")
        return False


if __name__ == "__main__":
    boot()
