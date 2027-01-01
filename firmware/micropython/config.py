"""Configuration module for Snippen Doorman ESP32 Gateway (MicroPython)."""

try:
    import ujson as json
except ImportError:
    import json

try:
    import uos as os
except ImportError:
    import os

BOARD_PROFILES = {
    "esp32_s3_n16r8": {
        "name": "ESP32-S3 N16R8",
        "pin_boot_button": 0,
        "pin_rgb_led": 48,
    },
    "lilygo_t_sim7670e": {
        "name": "Lilygo T-SIM7670E",
        "pin_boot_button": 0,
        "pin_rgb_led": None,
    },
}

DEFAULT_BOARD_PROFILE = "esp32_s3_n16r8"

# WiFi Settings
WIFI_SSID = ""
WIFI_PASSWORD = ""
WIFI_CONNECT_TIMEOUT_SEC = 20

# Snippen Booking API Settings
SNIPPEN_API_BASE_URL = "https://vestreholmensameie.no/wp-json/snippen/v1"
SNIPPEN_API_TOKEN = ""

# Doorman / Lock Settings
LOCK_ID = ""
LOCKS: list = []

# Polling & Provisioning Timers
SYNC_INTERVAL_SEC = 300
OFFLINE_RETRY_INTERVAL_SEC = 15
PROVISION_LEAD_TIME_MIN = 60
RTC_SYNC_INTERVAL_SEC = 86400
WATCHDOG_TIMEOUT_SEC = 60

# Physical Button & BLE Provisioning Settings
PIN_BOOT_BUTTON = 0
BUTTON_DEBOUNCE_MS = 50
PROVISIONING_TIMEOUT_SEC = 300
RGB_LED_BRIGHTNESS = 30

# Firmware OTA Settings
OTA_REPO = "jonasfh/snippen-doorman-service"
OTA_BUNDLE_URL = ""
OTA_STABILITY_TIMEOUT_SEC = 30
OTA_CHECK_ON_BOOT = True


def get_default_config(board_profile: str = DEFAULT_BOARD_PROFILE) -> dict:
    """Return dictionary of default system configuration for specified board profile."""
    profile_key = board_profile if board_profile in BOARD_PROFILES else DEFAULT_BOARD_PROFILE
    profile = BOARD_PROFILES[profile_key]
    return {
        "board_profile": profile_key,
        "pin_boot_button": profile["pin_boot_button"],
        "pin_rgb_led": profile.get("pin_rgb_led"),
        "rgb_led_brightness": RGB_LED_BRIGHTNESS,
        "button_debounce_ms": BUTTON_DEBOUNCE_MS,
        "provisioning_timeout_sec": PROVISIONING_TIMEOUT_SEC,
        "wifi_ssid": WIFI_SSID,
        "wifi_password": WIFI_PASSWORD,
        "wifi_connect_timeout_sec": WIFI_CONNECT_TIMEOUT_SEC,
        "snippen_api_base_url": SNIPPEN_API_BASE_URL,
        "snippen_api_token": SNIPPEN_API_TOKEN,
        "lock_id": LOCK_ID,
        "locks": list(LOCKS),
        "sync_interval_sec": SYNC_INTERVAL_SEC,
        "offline_retry_interval_sec": OFFLINE_RETRY_INTERVAL_SEC,
        "provision_lead_time_min": PROVISION_LEAD_TIME_MIN,
        "rtc_sync_interval_sec": RTC_SYNC_INTERVAL_SEC,
        "watchdog_timeout_sec": WATCHDOG_TIMEOUT_SEC,
        "ota_repo": OTA_REPO,
        "ota_bundle_url": OTA_BUNDLE_URL,
        "ota_stability_timeout_sec": OTA_STABILITY_TIMEOUT_SEC,
        "ota_check_on_boot": OTA_CHECK_ON_BOOT,
    }


def load_config(config_path: str = "config.json") -> dict:
    """Load configuration with overrides from config_local.py, config.local.py, or config.json."""
    detected_profile = DEFAULT_BOARD_PROFILE

    try:
        import config_local  # type: ignore[import-not-found]

        if hasattr(config_local, "BOARD_PROFILE"):
            detected_profile = getattr(config_local, "BOARD_PROFILE")  # noqa: B009
        elif hasattr(config_local, "board_profile"):
            detected_profile = getattr(config_local, "board_profile")  # noqa: B009
    except Exception:  # noqa: BLE001, S110
        pass

    try:
        with open("config.local.py") as f:
            code = f.read()
        local_scope = {}
        exec(code, local_scope)  # noqa: S102
        if "BOARD_PROFILE" in local_scope:
            detected_profile = local_scope["BOARD_PROFILE"]
        elif "board_profile" in local_scope:
            detected_profile = local_scope["board_profile"]
    except Exception:  # noqa: BLE001, S110
        pass

    try:
        with open(config_path, "r") as f:
            overrides = json.load(f)
            if isinstance(overrides, dict):
                for k, v in overrides.items():
                    if k.lower() == "board_profile" and isinstance(v, str):
                        detected_profile = v
    except Exception:  # noqa: BLE001, S110
        pass

    cfg = get_default_config(detected_profile)

    try:
        import config_local  # type: ignore[import-not-found]

        for key in cfg:
            upper_key = key.upper()
            if hasattr(config_local, upper_key):
                cfg[key] = getattr(config_local, upper_key)
            elif hasattr(config_local, key):
                cfg[key] = getattr(config_local, key)
    except Exception:  # noqa: BLE001, S110
        pass

    try:
        with open("config.local.py") as f:
            code = f.read()
        local_scope = {}
        exec(code, local_scope)  # noqa: S102
        for key in cfg:
            upper_key = key.upper()
            if upper_key in local_scope:
                cfg[key] = local_scope[upper_key]
            elif key in local_scope:
                cfg[key] = local_scope[key]
    except Exception:  # noqa: BLE001, S110
        pass

    try:
        with open(config_path, "r") as f:
            overrides = json.load(f)
            if isinstance(overrides, dict):
                for k, v in overrides.items():
                    key_lower = k.lower()
                    if key_lower in cfg:
                        cfg[key_lower] = v
                    elif k in cfg:
                        cfg[k] = v
    except Exception:  # noqa: BLE001, S110
        pass

    return cfg


def save_config(updates: dict, config_path: str = "config.json") -> bool:
    """Safely persist configuration overrides to JSON file on device flash."""
    valid_keys = get_default_config()
    existing: dict = {}

    try:
        with open(config_path, "r") as f:
            content = json.load(f)
            if isinstance(content, dict):
                existing = content
    except Exception:  # noqa: BLE001
        existing = {}

    for k, v in updates.items():
        k_lower = k.lower()
        if k_lower in valid_keys:
            if k_lower in ("snippen_api_token", "wifi_password") and not str(v).strip():
                continue
            existing[k_lower] = v

    tmp_path = f"{config_path}.tmp"
    try:
        with open(tmp_path, "w") as f:
            json.dump(existing, f)
        try:
            os.remove(config_path)
        except Exception:  # noqa: BLE001, S110
            pass
        os.rename(tmp_path, config_path)
        print(f"[config] Saved configuration overrides to {config_path}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[config] Error saving configuration to {config_path}: {exc}")
        try:
            os.remove(tmp_path)
        except Exception:  # noqa: BLE001, S110
            pass
        return False
