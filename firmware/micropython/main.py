"""Main entry point and service loop for Snippen Doorman ESP32 (Issue #107)."""

import sys

try:
    import gc
except ImportError:
    gc = None

try:
    import machine
except ImportError:
    machine = None

try:
    import ntptime
except ImportError:
    ntptime = None

try:
    import utime as time
except ImportError:
    import time

try:
    import boot
except ImportError:
    boot = None

import config
import logger
import ota
import wifi
from button import ButtonHandler
from snippen_api import SnippenApiClient
from store import FirmwareStore
from sync_engine import SyncEngine
from version import FIRMWARE_VERSION
from yale_ble import YaleBLEClient

_boot_requested = False


def _on_boot_press() -> None:
    """Handle BOOT button hardware IRQ press."""
    global _boot_requested
    _boot_requested = True


def _feed_wdt(wdt: object | None) -> None:
    if wdt is not None and hasattr(wdt, "feed"):
        try:
            wdt.feed()
        except Exception:  # noqa: BLE001, S110
            pass


def _emit_heartbeat_dot(counter: int) -> int:
    """Print a compact heartbeat dot every ~5s for serial monitor visibility."""
    try:
        sys.stdout.write(".")
        if hasattr(sys.stdout, "flush"):
            sys.stdout.flush()
    except Exception:  # noqa: BLE001, S110
        pass
    counter += 1
    if counter >= 30:
        print()
        return 0
    return counter


def _sleep_feeding_wdt(seconds: float, wdt: object | None, button: ButtonHandler | None) -> bool:
    """Sleep in 200ms slices, feeding WDT and polling BOOT button. Returns True if button pressed."""
    global _boot_requested
    remaining_ms = int(seconds * 1000)
    elapsed_ms = 0
    dots = 0
    while remaining_ms > 0:
        if _boot_requested or (button is not None and button.poll() == "press"):
            _boot_requested = False
            if dots > 0:
                print()
            return True
        chunk = min(remaining_ms, 200)
        if hasattr(time, "sleep_ms"):
            time.sleep_ms(chunk)
        else:
            time.sleep(chunk / 1000.0)
        _feed_wdt(wdt)
        if _boot_requested or (button is not None and button.poll() == "press"):
            _boot_requested = False
            if dots > 0:
                print()
            return True
        remaining_ms -= chunk
        elapsed_ms += chunk
        if elapsed_ms >= 5000:
            elapsed_ms = 0
            dots = _emit_heartbeat_dot(dots)
    if dots > 0:
        print()
    return False


def sync_ntp() -> bool:
    """Synchronize ESP32 RTC via NTP with fallback servers."""
    if ntptime is None:
        return False
    for host in ("time.google.com", "time.cloudflare.com", "pool.ntp.org"):
        try:
            ntptime.host = host
            ntptime.settime()
            print(f"[main] NTP time synchronized ({host}).")
            return True
        except Exception as exc:  # noqa: BLE001
            print(f"[main] Warning: NTP sync via {host} failed: {exc}")
    return False


def run_ble_provisioning(cfg: dict, wdt: object | None = None) -> None:
    """Enter BLE GATT provisioning mode for Web Configurator."""
    try:
        import ble_config

        prov = ble_config.BleProvisioner(cfg=cfg, wdt=wdt)
        prov.run(timeout_sec=cfg.get("provisioning_timeout_sec", 300))
    except ImportError:
        print("[main] ble_config module not available.")
    except Exception as exc:  # noqa: BLE001
        print(f"[main] BLE provisioning error: {exc}")


def run_once(cfg: dict, engine: SyncEngine, wdt: object | None = None) -> dict:
    """Run a single WiFi-check + sync cycle."""
    _feed_wdt(wdt)
    ssid = cfg.get("wifi_ssid", "")
    pwd = cfg.get("wifi_password", "")
    if not ssid:
        return {"ok": False, "reason": "no_wifi_configured"}
    if not wifi.ensure_connected(ssid, pwd, timeout_sec=cfg.get("wifi_connect_timeout_sec", 20)):
        return {"ok": False, "reason": "wifi_disconnected"}
    sync_ntp()
    res = engine.sync_once()
    if gc is not None:
        gc.collect()
    return res


def main(max_iterations: int | None = None) -> None:
    """Run Snippen Doorman main service loop."""
    logger.setup_logger(max_lines=100)
    print(f"[main] Snippen Doorman Firmware v{FIRMWARE_VERSION} starting...")

    if boot is not None and hasattr(boot, "stop_wdt_feed_timer"):
        boot.stop_wdt_feed_timer()

    cfg = config.load_config()
    wdt = None
    if machine is not None and hasattr(machine, "WDT"):
        wdt = machine.WDT(timeout=int(cfg.get("watchdog_timeout_sec", 60)) * 1000)

    button = ButtonHandler(
        pin_id=cfg.get("pin_boot_button", 0),
        debounce_ms=cfg.get("button_debounce_ms", 50),
        on_press=_on_boot_press,
    )

    if not cfg.get("wifi_ssid") or not cfg.get("locks"):
        print("[main] Incomplete configuration; entering BLE provisioning mode...")
        run_ble_provisioning(cfg, wdt=wdt)
        cfg = config.load_config()

    if cfg.get("wifi_ssid"):
        wifi.ensure_connected(
            cfg["wifi_ssid"],
            cfg.get("wifi_password", ""),
            timeout_sec=cfg.get("wifi_connect_timeout_sec", 20),
        )
        sync_ntp()

    if ota.is_pending():
        ota.confirm_healthy()

    if cfg.get("ota_check_on_boot", True) and wifi.is_connected():
        try:
            ota_client = ota.OTAClient(config=cfg, wdt=wdt)
            check = ota_client.check_for_update()
            if check.get("update_available"):
                print(f"[main] Updating firmware to v{check.get('version')}...")
                ota_client.perform_ota()
        except Exception as exc:  # noqa: BLE001
            print(f"[main] OTA check skipped/failed: {exc}")

    store = FirmwareStore()
    api = SnippenApiClient(
        base_url=cfg.get(
            "snippen_api_base_url", "https://vestreholmensameie.no/wp-json/snippen/v1"
        ),
        api_token=cfg.get("snippen_api_token", ""),
    )
    engine = SyncEngine(
        api_client=api,
        store=store,
        locks_config=cfg.get("locks", []),
        lock_client_factory=lambda mac, key, slot: YaleBLEClient(
            address=mac, offline_key=key, key_slot=slot, wdt=wdt
        ),
        lock_id=cfg.get("lock_id", ""),
        lead_time_min=cfg.get("provision_lead_time_min", 60),
        rtc_sync_interval_sec=cfg.get("rtc_sync_interval_sec", 86400),
    )

    iteration = 0
    while max_iterations is None or iteration < max_iterations:
        iteration += 1
        res = run_once(cfg, engine, wdt=wdt)
        interval = (
            cfg.get("sync_interval_sec", 300)
            if res.get("ok")
            else cfg.get("offline_retry_interval_sec", 15)
        )
        if res.get("ok"):
            print(
                f"[main] Sync OK (fetched={res.get('fetched', 0)}, "
                f"prov={res.get('provisioned', 0)}, deprov={res.get('deprovisioned', 0)}) "
                f"| next in {interval}s"
            )
        else:
            print(f"[main] Sync incomplete ({res.get('reason', 'error')}) | retry in {interval}s")
        if _sleep_feeding_wdt(interval, wdt, button):
            print("[main] BOOT button pressed; entering BLE provisioning mode...")
            run_ble_provisioning(cfg, wdt=wdt)
            cfg = config.load_config()
            api = SnippenApiClient(
                base_url=cfg.get(
                    "snippen_api_base_url", "https://vestreholmensameie.no/wp-json/snippen/v1"
                ),
                api_token=cfg.get("snippen_api_token", ""),
            )
            engine = SyncEngine(
                api_client=api,
                store=store,
                locks_config=cfg.get("locks", []),
                lock_client_factory=lambda mac, key, slot: YaleBLEClient(
                    address=mac, offline_key=key, key_slot=slot, wdt=wdt
                ),
                lock_id=cfg.get("lock_id", ""),
                lead_time_min=cfg.get("provision_lead_time_min", 60),
                rtc_sync_interval_sec=cfg.get("rtc_sync_interval_sec", 86400),
            )


if __name__ == "__main__":
    main()
