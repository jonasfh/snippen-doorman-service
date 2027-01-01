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
    import network
except ImportError:
    network = None

try:
    import urequests as requests
except ImportError:
    try:
        import requests
    except ImportError:
        requests = None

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
from status_led import StatusLed, resolve_sync_led_state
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


def _sleep_feeding_wdt(
    seconds: float,
    wdt: object | None,
    button: ButtonHandler | None,
    led: StatusLed | None = None,
) -> bool:
    """Sleep in 200ms slices, feeding WDT and polling BOOT button. Returns True if button pressed."""
    global _boot_requested
    remaining_ms = int(seconds * 1000)
    elapsed_ms = 0
    dots = 0
    while remaining_ms > 0:
        if led is not None:
            led.tick()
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


_MONTH_MAP = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def parse_http_date_to_rtc(
    date_str: str,
) -> tuple[int, int, int, int, int, int, int, int] | None:
    """Parse RFC 2822 HTTP Date header into MicroPython RTC.datetime() 8-tuple."""
    if not date_str or not isinstance(date_str, str):
        return None
    parts = date_str.strip().split()
    # Expected: ['Sun,', '27', 'Dec', '2026', '15:51:57', 'GMT']
    if len(parts) < 5:
        return None
    try:
        day = int(parts[1])
        month = _MONTH_MAP.get(parts[2].lower())
        if month is None:
            return None
        year = int(parts[3])
        hms = parts[4].split(":")
        if len(hms) != 3:
            return None
        hour, minute, second = int(hms[0]), int(hms[1]), int(hms[2])
        return (year, month, day, 0, hour, minute, second, 0)
    except Exception:  # noqa: BLE001
        return None


def sync_ntp(fallback_url: str | None = None) -> bool:
    """Synchronize ESP32 RTC via NTP with HTTPS Date-header fallback."""
    if ntptime is not None:
        for host in ("time.google.com", "time.cloudflare.com", "pool.ntp.org"):
            try:
                ntptime.host = host
                ntptime.settime()
                print(f"[main] NTP time synchronized ({host}).")
                return True
            except Exception as exc:  # noqa: BLE001
                print(f"[main] Warning: NTP sync via {host} failed: {exc}")

    url = (fallback_url or "https://vestreholmensameie.no/").strip()
    if requests is not None and machine is not None and hasattr(machine, "RTC") and url:
        res = None
        try:
            res = requests.head(url)
            headers = getattr(res, "headers", None) or {}
            date_hdr = headers.get("Date") or headers.get("date")
            rtc_tuple = parse_http_date_to_rtc(date_hdr) if date_hdr else None
            if rtc_tuple is not None:
                machine.RTC().datetime(rtc_tuple)
                print(f"[main] RTC synchronized via HTTPS Date header ({date_hdr}).")
                return True
        except Exception as exc:  # noqa: BLE001
            print(f"[main] Warning: HTTPS Date sync via {url} failed: {exc}")
        finally:
            if res is not None and hasattr(res, "close"):
                try:
                    res.close()
                except Exception:  # noqa: BLE001, S110
                    pass

    return False


def get_service_info(cfg: dict) -> dict:
    """Resolve ESP32 node identity and network metadata for status reporting."""
    mac_hex = ""
    ip_addr = ""
    if network is not None and hasattr(network, "WLAN"):
        try:
            wlan = network.WLAN(network.STA_IF)
            raw_mac = wlan.config("mac")
            if raw_mac:
                mac_hex = raw_mac.hex()
            if hasattr(wlan, "isconnected") and wlan.isconnected():
                ip_addr = str(wlan.ifconfig()[0])
        except Exception:  # noqa: BLE001, S110
            pass

    if not mac_hex and machine is not None and hasattr(machine, "unique_id"):
        try:
            mac_hex = machine.unique_id().hex()
        except Exception:  # noqa: BLE001, S110
            pass

    service_id = f"doorman-{mac_hex}" if mac_hex else "doorman-esp32"
    board = cfg.get("board_profile", "esp32")
    return {
        "id": service_id,
        "name": f"Doorman ESP32 ({service_id})",
        "version": FIRMWARE_VERSION,
        "hostname": f"snippen-{board}",
        "ip_address": ip_addr,
    }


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
    sync_ntp(cfg.get("snippen_api_base_url"))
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
    led = StatusLed(
        pin_id=cfg.get("pin_rgb_led"),
        brightness=cfg.get("rgb_led_brightness", 20),
    )
    led.set_state("booting")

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
        led.set_state("ble_provisioning")
        run_ble_provisioning(cfg, wdt=wdt)
        cfg = config.load_config()

    if cfg.get("wifi_ssid"):
        led.set_state("wifi_connecting")
        if wifi.ensure_connected(
            cfg["wifi_ssid"],
            cfg.get("wifi_password", ""),
            timeout_sec=cfg.get("wifi_connect_timeout_sec", 20),
        ):
            sync_ntp(cfg.get("snippen_api_base_url"))
        else:
            led.set_state("wifi_error")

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
        service_info=get_service_info(cfg),
    )

    iteration = 0
    while max_iterations is None or iteration < max_iterations:
        iteration += 1
        led.set_state("syncing")
        res = run_once(cfg, engine, wdt=wdt)
        led.set_state(resolve_sync_led_state(res, cfg.get("locks", []), engine.last_lock_telemetry))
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
        if _sleep_feeding_wdt(interval, wdt, button, led=led):
            print("[main] BOOT button pressed; entering BLE provisioning mode...")
            led.set_state("ble_provisioning")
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
                service_info=get_service_info(cfg),
            )


if __name__ == "__main__":
    main()
