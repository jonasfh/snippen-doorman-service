"""Configuration manager for reading, validating, and updating Doorman service settings."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from snippen_doorman.ble.lock_config import parse_lock_configs

logger = logging.getLogger(__name__)

HEX_KEY_PATTERN = re.compile(r"^[0-9a-fA-F]{32}$")
MAC_PATTERN = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}([0-9A-Fa-f]{2})$")


@dataclass
class LockSetting:
    """Settings for an individual Yale Doorman lock."""

    name: str = "Hoveddør"
    address: str = ""
    key: str = ""
    slot: int = 1
    lock_id: int | None = None


@dataclass
class DoormanConfig:
    """Structured configuration for Snippen Doorman Service."""

    api_url: str = "https://vestreholmensameie.no/wp-json/snippen/v1/door"
    api_token: str = ""
    service_id: str | None = None
    service_name: str | None = None
    locks: list[LockSetting] = field(default_factory=list)
    lead_time_minutes: int = 2880
    grace_period_minutes: int = 15
    sync_interval_seconds: float = 60.0
    heartbeat_interval_hours: float = 24.0
    lock_check_interval_hours: float = 6.0
    auto_lock_outside_booking: bool = True
    guest_slot_min: int = 3
    guest_slot_max: int = 9
    gpio_button_pin: int = 26
    admin_password: str = "snippen2026"
    env_file_path: str = ".env"


def mask_secret(val: str, show_chars: int = 4) -> str:
    """Mask a secret string for safe display, preserving the start and end."""
    if not val:
        return ""
    if len(val) <= show_chars * 2:
        return "•" * len(val)
    return f"{val[:show_chars]}••••••••{val[-show_chars:]}"


class ConfigManager:
    """Loads, validates, and persists configuration from/to .env files."""

    def __init__(self, env_path: str | Path | None = None) -> None:
        """Initialize configuration manager.

        Args:
            env_path: Path to target .env or /etc/snippen-doorman/snippen-doorman.env.
        """
        if env_path is not None:
            self.env_path = Path(env_path)
        elif Path("/etc/snippen-doorman/snippen-doorman.env").is_file():
            self.env_path = Path("/etc/snippen-doorman/snippen-doorman.env")
        else:
            self.env_path = Path(".env")

    def load_config(self) -> DoormanConfig:
        """Load configuration from environment variables and env file."""
        env_map = self._read_env_file()

        def get_val(key: str, default: str) -> str:
            if key in env_map:
                return env_map[key]
            return os.getenv(key, default)

        api_url = get_val(
            "SNIPPEN_DOORMAN_API_URL", "https://vestreholmensameie.no/wp-json/snippen/v1/door"
        )
        api_token = get_val("SNIPPEN_DOORMAN_API_TOKEN", "")
        service_id_raw = get_val("SNIPPEN_DOORMAN_SERVICE_ID", "")
        service_id = service_id_raw.strip() if service_id_raw.strip() else None
        service_name_raw = get_val("SNIPPEN_DOORMAN_SERVICE_NAME", "")
        service_name = service_name_raw.strip() if service_name_raw.strip() else None

        try:
            if "SNIPPEN_LEAD_TIME_MINUTES" in env_map:
                lead_time_str = env_map["SNIPPEN_LEAD_TIME_MINUTES"]
            elif "SNIPPEN_PIN_LEAD_TIME_MINUTES" in env_map:
                lead_time_str = env_map["SNIPPEN_PIN_LEAD_TIME_MINUTES"]
            else:
                lead_time_str = os.getenv(
                    "SNIPPEN_PIN_LEAD_TIME_MINUTES",
                    os.getenv("SNIPPEN_LEAD_TIME_MINUTES", "2880"),
                )
            lead_time = int(lead_time_str)
        except ValueError:
            lead_time = 2880

        try:
            grace_period = int(get_val("SNIPPEN_GRACE_PERIOD_MINUTES", "15"))
        except ValueError:
            grace_period = 15

        try:
            sync_interval = float(get_val("SNIPPEN_DOORMAN_SYNC_INTERVAL", "60.0"))
        except ValueError:
            sync_interval = 60.0

        try:
            heartbeat_hours = float(get_val("SNIPPEN_DOORMAN_HEARTBEAT_INTERVAL_HOURS", "24.0"))
        except ValueError:
            heartbeat_hours = 24.0

        try:
            lock_check_hours = float(get_val("SNIPPEN_DOORMAN_LOCK_CHECK_INTERVAL_HOURS", "6.0"))
        except ValueError:
            lock_check_hours = 6.0

        auto_lock_raw = get_val("SNIPPEN_DOORMAN_AUTO_LOCK_OUTSIDE_BOOKING", "true").lower()
        auto_lock_outside_booking = auto_lock_raw not in ("0", "false", "no", "off")

        try:
            slot_min = int(get_val("SNIPPEN_GUEST_SLOT_MIN", "3"))
        except ValueError:
            slot_min = 3

        try:
            slot_max = int(get_val("SNIPPEN_GUEST_SLOT_MAX", "9"))
        except ValueError:
            slot_max = 9

        try:
            gpio_pin = int(get_val("SNIPPEN_DOORMAN_GPIO_BUTTON", "26"))
        except ValueError:
            gpio_pin = 26

        admin_password = get_val("SNIPPEN_DOORMAN_ADMIN_PASSWORD", "snippen2026")

        # Parse locks
        multi_locks_str = get_val("SNIPPEN_DOORMAN_LOCKS", "")
        single_addr = get_val("SNIPPEN_DOORMAN_BLE_ADDRESS", "")
        single_key = get_val("SNIPPEN_DOORMAN_BLE_KEY", "")
        try:
            single_slot = int(get_val("SNIPPEN_DOORMAN_BLE_SLOT", "1"))
        except ValueError:
            single_slot = 1
        raw_lock_id = get_val("SNIPPEN_DOORMAN_LOCK_ID", "")
        try:
            single_lock_id = int(raw_lock_id) if raw_lock_id.strip() else None
        except ValueError:
            single_lock_id = None

        has_file_locks = (
            any(
                re.match(
                    r"^(?:SNIPPEN_)?(?:DOORMAN_)?LOCK_([A-Za-z0-9_]+)_(ADDRESS|KEY|SLOT|LOCK_ID|NAME)$",
                    k,
                    re.IGNORECASE,
                )
                for k in env_map
            )
            or bool(env_map.get("SNIPPEN_DOORMAN_LOCKS"))
            or bool(env_map.get("SNIPPEN_DOORMAN_BLE_ADDRESS"))
        )

        target_env = env_map if has_file_locks else {**os.environ, **env_map}
        parsed_locks = parse_lock_configs(
            locks_val=multi_locks_str,
            default_address=single_addr if single_addr else None,
            default_key=single_key if single_key else None,
            default_slot=single_slot,
            default_lock_id=single_lock_id,
            env=target_env,
        )
        locks: list[LockSetting] = [
            LockSetting(
                name=pl.name if pl.name != "default" else "Hoveddør",
                address=pl.address,
                key=pl.key,
                slot=pl.slot,
                lock_id=pl.lock_id,
            )
            for pl in parsed_locks
        ]

        return DoormanConfig(
            api_url=api_url,
            api_token=api_token,
            service_id=service_id,
            service_name=service_name,
            locks=locks,
            lead_time_minutes=lead_time,
            grace_period_minutes=grace_period,
            sync_interval_seconds=sync_interval,
            heartbeat_interval_hours=heartbeat_hours,
            lock_check_interval_hours=lock_check_hours,
            auto_lock_outside_booking=auto_lock_outside_booking,
            guest_slot_min=slot_min,
            guest_slot_max=slot_max,
            gpio_button_pin=gpio_pin,
            admin_password=admin_password,
            env_file_path=str(self.env_path),
        )

    def to_safe_dict(self, cfg: DoormanConfig) -> dict[str, Any]:
        """Convert configuration to dictionary with masked secrets for UI display."""
        return {
            "api_url": cfg.api_url,
            "api_token_configured": bool(cfg.api_token),
            "api_token_masked": mask_secret(cfg.api_token),
            "service_id": cfg.service_id,
            "service_name": cfg.service_name,
            "lead_time_minutes": cfg.lead_time_minutes,
            "grace_period_minutes": cfg.grace_period_minutes,
            "sync_interval_seconds": cfg.sync_interval_seconds,
            "heartbeat_interval_hours": cfg.heartbeat_interval_hours,
            "lock_check_interval_hours": cfg.lock_check_interval_hours,
            "auto_lock_outside_booking": cfg.auto_lock_outside_booking,
            "guest_slot_min": cfg.guest_slot_min,
            "guest_slot_max": cfg.guest_slot_max,
            "gpio_button_pin": cfg.gpio_button_pin,
            "admin_password_configured": bool(cfg.admin_password),
            "env_file_path": cfg.env_file_path,
            "locks": [
                {
                    "name": lk.name,
                    "address": lk.address,
                    "key_configured": bool(lk.key),
                    "key_masked": mask_secret(lk.key),
                    "slot": lk.slot,
                    "lock_id": lk.lock_id,
                }
                for lk in cfg.locks
            ],
        }

    def update_config(self, updates: dict[str, Any]) -> tuple[bool, list[str]]:
        """Validate and persist updated configuration.

        Args:
            updates: Dictionary with updated configuration fields.

        Returns:
            Tuple of (success: bool, errors: list[str]).
        """
        errors: list[str] = []
        current = self.load_config()
        new_env_entries: dict[str, str] = {}

        # API URL
        if "api_url" in updates:
            raw_url = str(updates["api_url"]).strip()
            if not raw_url.startswith(("http://", "https://")):
                errors.append("API-URL må starte med http:// eller https://")
            else:
                new_env_entries["SNIPPEN_DOORMAN_API_URL"] = raw_url

        # API Token
        if "api_token" in updates:
            token = str(updates["api_token"]).strip()
            # Only update if user didn't send a masked placeholder or empty value
            if token and "••••" not in token:
                new_env_entries["SNIPPEN_DOORMAN_API_TOKEN"] = token

        # Service Identity (issue #76)
        if "service_id" in updates:
            new_env_entries["SNIPPEN_DOORMAN_SERVICE_ID"] = str(updates["service_id"]).strip()

        if "service_name" in updates:
            new_env_entries["SNIPPEN_DOORMAN_SERVICE_NAME"] = str(updates["service_name"]).strip()

        # Admin Password
        if "admin_password" in updates:
            pwd = str(updates["admin_password"]).strip()
            if pwd and "••••" not in pwd:
                if len(pwd) < 6:
                    errors.append("Admin-passord må være minst 6 tegn.")
                else:
                    new_env_entries["SNIPPEN_DOORMAN_ADMIN_PASSWORD"] = pwd

        # Timings
        if "lead_time_minutes" in updates:
            try:
                lt = int(updates["lead_time_minutes"])
                if lt < 0:
                    raise ValueError
                new_env_entries["SNIPPEN_LEAD_TIME_MINUTES"] = str(lt)
                new_env_entries["SNIPPEN_PIN_LEAD_TIME_MINUTES"] = str(lt)
            except (ValueError, TypeError):
                errors.append("Lead time må være et positivt heltall.")

        if "grace_period_minutes" in updates:
            try:
                gp = int(updates["grace_period_minutes"])
                if gp < 0:
                    raise ValueError
                new_env_entries["SNIPPEN_GRACE_PERIOD_MINUTES"] = str(gp)
            except (ValueError, TypeError):
                errors.append("Grace period må være et positivt heltall.")

        if "sync_interval_seconds" in updates:
            try:
                si = float(updates["sync_interval_seconds"])
                if si < 1.0:
                    raise ValueError
                new_env_entries["SNIPPEN_DOORMAN_SYNC_INTERVAL"] = str(si)
            except (ValueError, TypeError):
                errors.append("Synkroniseringsintervall må være minst 1.0 sekund.")

        if "heartbeat_interval_hours" in updates:
            try:
                hb = float(updates["heartbeat_interval_hours"])
                if hb < 0:
                    raise ValueError
                new_env_entries["SNIPPEN_DOORMAN_HEARTBEAT_INTERVAL_HOURS"] = str(hb)
            except (ValueError, TypeError):
                errors.append("Heartbeat-intervall må være 0 eller et positivt tall.")

        if "lock_check_interval_hours" in updates:
            try:
                lci = float(updates["lock_check_interval_hours"])
                if lci < 0:
                    raise ValueError
                new_env_entries["SNIPPEN_DOORMAN_LOCK_CHECK_INTERVAL_HOURS"] = str(lci)
            except (ValueError, TypeError):
                errors.append("Låssjekk-intervall må være 0 eller et positivt tall.")

        if "auto_lock_outside_booking" in updates:
            val = updates["auto_lock_outside_booking"]
            enabled = (
                val
                if isinstance(val, bool)
                else str(val).strip().lower() not in ("0", "false", "no", "off")
            )
            new_env_entries["SNIPPEN_DOORMAN_AUTO_LOCK_OUTSIDE_BOOKING"] = (
                "true" if enabled else "false"
            )

        if "gpio_button_pin" in updates:
            try:
                pin = int(updates["gpio_button_pin"])
                new_env_entries["SNIPPEN_DOORMAN_GPIO_BUTTON"] = str(pin)
            except (ValueError, TypeError):
                errors.append("GPIO-pinne må være et heltall.")

        # Locks
        if "locks" in updates and isinstance(updates["locks"], list):
            valid_locks: list[LockSetting] = []
            for idx, item in enumerate(updates["locks"]):
                name = str(item.get("name", f"Dør {idx + 1}")).strip()
                addr = str(item.get("address", "")).strip().upper()
                raw_key = str(item.get("key", "")).strip()
                try:
                    slot = int(item.get("slot", 1))
                except (ValueError, TypeError):
                    slot = 1

                raw_lid = item.get("lock_id")
                lock_id: int | None = None
                if raw_lid not in (None, ""):
                    try:
                        lock_id = int(raw_lid)
                        if lock_id <= 0:
                            errors.append(f"Lås-ID for '{name}' må være et positivt heltall.")
                    except (ValueError, TypeError):
                        errors.append(f"Ugyldig lås-ID for '{name}': {raw_lid}")

                # If key was masked, look up existing key
                if "••••" in raw_key or not raw_key:
                    existing_match = next(
                        (lk for lk in current.locks if lk.name == name or lk.address == addr), None
                    )
                    if existing_match:
                        raw_key = existing_match.key
                        if (
                            lock_id is None
                            and existing_match.lock_id is not None
                            and "lock_id" not in item
                        ):
                            lock_id = existing_match.lock_id

                if not MAC_PATTERN.match(addr):
                    errors.append(f"Ugyldig MAC-adresse for '{name}': {addr}")
                elif raw_key and not HEX_KEY_PATTERN.match(raw_key):
                    errors.append(
                        f"Offline-nøkkel for '{name}' må være 32 heksadesimale tegn (16 bytes)."
                    )
                else:
                    valid_locks.append(
                        LockSetting(
                            name=name, address=addr, key=raw_key, slot=slot, lock_id=lock_id
                        )
                    )

            if not errors and valid_locks:
                # Primary fallback variables for single-lock setups
                new_env_entries["SNIPPEN_DOORMAN_BLE_ADDRESS"] = valid_locks[0].address
                new_env_entries["SNIPPEN_DOORMAN_BLE_KEY"] = valid_locks[0].key
                new_env_entries["SNIPPEN_DOORMAN_BLE_SLOT"] = str(valid_locks[0].slot)
                new_env_entries["SNIPPEN_DOORMAN_LOCK_ID"] = (
                    str(valid_locks[0].lock_id) if valid_locks[0].lock_id is not None else ""
                )

                # Persist discrete per-lock variables (DOORMAN_LOCK_<N>_*)
                for idx, lk in enumerate(valid_locks, start=1):
                    new_env_entries[f"DOORMAN_LOCK_{idx}_NAME"] = lk.name
                    new_env_entries[f"DOORMAN_LOCK_{idx}_ADDRESS"] = lk.address
                    new_env_entries[f"DOORMAN_LOCK_{idx}_KEY"] = lk.key
                    new_env_entries[f"DOORMAN_LOCK_{idx}_SLOT"] = str(lk.slot)
                    new_env_entries[f"DOORMAN_LOCK_{idx}_LOCK_ID"] = (
                        str(lk.lock_id) if lk.lock_id is not None else ""
                    )

                if len(valid_locks) == 1:
                    new_env_entries["SNIPPEN_DOORMAN_LOCKS"] = ""
                else:
                    multi_str = ",".join(
                        f"{lk.name}={lk.address}:{lk.key}:{lk.slot}:{lk.lock_id if lk.lock_id is not None else ''}"
                        for lk in valid_locks
                    )
                    new_env_entries["SNIPPEN_DOORMAN_LOCKS"] = multi_str

        if errors:
            return False, errors

        # Detect stale discrete variables to remove if number of locks decreased
        remove_keys: set[str] = set()
        if "locks" in updates and isinstance(updates["locks"], list) and not errors and valid_locks:
            existing_env = self._read_env_file()
            pattern = re.compile(
                r"^(?:SNIPPEN_)?(?:DOORMAN_)?LOCK_([A-Za-z0-9_]+)_(ADDRESS|KEY|SLOT|LOCK_ID|NAME)$",
                re.IGNORECASE,
            )
            for k in existing_env:
                m = pattern.match(k.strip())
                if m:
                    tag = m.group(1)
                    if tag.isdigit() and int(tag) > len(valid_locks):
                        remove_keys.add(k)

        # Persist to env file
        self._write_env_file(new_env_entries, remove_keys=remove_keys)

        # Update running os.environ (excluding discrete DOORMAN_LOCK_* to avoid polluting global process state)
        for k, v in new_env_entries.items():
            if not k.startswith(("DOORMAN_LOCK_", "SNIPPEN_DOORMAN_LOCK_")):
                os.environ[k] = v
        for rk in remove_keys:
            os.environ.pop(rk, None)

        return True, []

    def _read_env_file(self) -> dict[str, str]:
        """Read key-values from env file."""
        res: dict[str, str] = {}
        if not self.env_path.is_file():
            return res
        try:
            with self.env_path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    res[k.strip()] = v.strip().strip("'\"")
        except OSError as exc:
            logger.warning("Could not read env file %s: %s", self.env_path, exc)
        return res

    def _write_env_file(self, updates: dict[str, str], remove_keys: set[str] | None = None) -> None:
        """Update env file in-place, preserving existing lines and comments."""
        lines: list[str] = []
        handled_keys: set[str] = set()

        if self.env_path.is_file():
            try:
                with self.env_path.open("r", encoding="utf-8") as f:
                    for line in f:
                        stripped = line.strip()
                        if stripped and not stripped.startswith("#") and "=" in stripped:
                            k, _ = stripped.split("=", 1)
                            k = k.strip()
                            if remove_keys and k in remove_keys:
                                continue
                            if k in updates:
                                val = updates[k]
                                lines.append(f'{k}="{val}"\n')
                                handled_keys.add(k)
                                continue
                        lines.append(line)
            except OSError as exc:
                logger.warning("Error reading %s for update: %s", self.env_path, exc)

        # Append any new keys
        for k, val in updates.items():
            if k not in handled_keys:
                lines.append(f'{k}="{val}"\n')

        # Ensure directory exists
        self.env_path.parent.mkdir(parents=True, exist_ok=True)
        with self.env_path.open("w", encoding="utf-8") as f:
            f.writelines(lines)
        logger.info("Persisted %d settings to %s", len(updates), self.env_path)
