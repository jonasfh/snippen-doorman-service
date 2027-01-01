#!/usr/bin/env python3
"""Automated firmware deployment and management script for Snippen Doorman ESP32 using mpremote.

Usage:
    python scripts/deploy_firmware.py deploy [--port /dev/ttyACM0] [--clean] [--reset] [--dry-run]
    python scripts/deploy_firmware.py config set <KEY> <VALUE> [--port /dev/ttyACM0] [--no-reset]
    python scripts/deploy_firmware.py config get <KEY> [--port /dev/ttyACM0] [--json]
    python scripts/deploy_firmware.py config list [--port /dev/ttyACM0] [--json]
    python scripts/deploy_firmware.py ls [--port /dev/ttyACM0]
    python scripts/deploy_firmware.py repl [--port /dev/ttyACM0]
    python scripts/deploy_firmware.py reset [--port /dev/ttyACM0]
    python scripts/deploy_firmware.py run <script.py> [--port /dev/ttyACM0]
"""

from __future__ import annotations

import argparse
import glob
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

for venv_site in Path("/home/vscode/.venv/lib").glob("python*/site-packages"):
    if venv_site.is_dir() and str(venv_site) not in sys.path:
        sys.path.insert(0, str(venv_site))

EXCLUDE_FILES = {"config_local.py", "config.local.py", "config.json"}

CONFIG_FIELD_TYPES: dict[str, type] = {
    "board_profile": str,
    "pin_boot_button": int,
    "pin_rgb_led": int,
    "rgb_led_brightness": int,
    "button_debounce_ms": int,
    "provisioning_timeout_sec": int,
    "wifi_ssid": str,
    "wifi_password": str,
    "wifi_connect_timeout_sec": int,
    "snippen_api_base_url": str,
    "snippen_api_token": str,
    "lock_id": str,
    "locks": list,
    "sync_interval_sec": int,
    "offline_retry_interval_sec": int,
    "provision_lead_time_min": int,
    "rtc_sync_interval_sec": int,
    "watchdog_timeout_sec": int,
    "ota_repo": str,
    "ota_bundle_url": str,
    "ota_stability_timeout_sec": int,
    "ota_check_on_boot": bool,
}

CONFIG_KEY_ALIASES: dict[str, str] = {
    "SNIPPEN_DOORMAN_SYNC_INTERVAL": "sync_interval_sec",
    "SYNC_INTERVAL_SEC": "sync_interval_sec",
    "SNIPPEN_DOORMAN_OFFLINE_RETRY_INTERVAL": "offline_retry_interval_sec",
    "OFFLINE_RETRY_INTERVAL_SEC": "offline_retry_interval_sec",
    "SNIPPEN_PIN_LEAD_TIME_MINUTES": "provision_lead_time_min",
    "SNIPPEN_LEAD_TIME_MINUTES": "provision_lead_time_min",
    "PROVISION_LEAD_TIME_MIN": "provision_lead_time_min",
    "SNIPPEN_DOORMAN_API_URL": "snippen_api_base_url",
    "SNIPPEN_API_BASE_URL": "snippen_api_base_url",
    "SNIPPEN_DOORMAN_API_TOKEN": "snippen_api_token",
    "SNIPPEN_API_TOKEN": "snippen_api_token",
    "WIFI_SSID": "wifi_ssid",
    "WIFI_PASSWORD": "wifi_password",
    "WIFI_CONNECT_TIMEOUT_SEC": "wifi_connect_timeout_sec",
    "LOCK_ID": "lock_id",
    "LOCKS": "locks",
    "BOARD_PROFILE": "board_profile",
    "PIN_BOOT_BUTTON": "pin_boot_button",
    "PIN_RGB_LED": "pin_rgb_led",
    "RGB_LED_BRIGHTNESS": "rgb_led_brightness",
    "BUTTON_DEBOUNCE_MS": "button_debounce_ms",
    "PROVISIONING_TIMEOUT_SEC": "provisioning_timeout_sec",
    "RTC_SYNC_INTERVAL_SEC": "rtc_sync_interval_sec",
    "WATCHDOG_TIMEOUT_SEC": "watchdog_timeout_sec",
    "OTA_REPO": "ota_repo",
    "OTA_BUNDLE_URL": "ota_bundle_url",
    "OTA_STABILITY_TIMEOUT_SEC": "ota_stability_timeout_sec",
    "OTA_CHECK_ON_BOOT": "ota_check_on_boot",
}

SECRET_CONFIG_KEYS = {"wifi_password", "snippen_api_token"}


def find_default_port() -> str | None:
    """Find the default serial port connected to the ESP32."""
    patterns = ["/dev/ttyACM*", "/dev/ttyUSB*"]
    ports: list[str] = []
    for pat in patterns:
        ports.extend(sorted(glob.glob(pat)))

    if not ports:
        return None
    return ports[0]


def build_mpremote_base_cmd(port: str | None) -> list[str]:
    """Construct base command invoking mpremote with optional port specification."""
    python_bin = sys.executable
    venv_python = Path("/home/vscode/.venv/bin/python")
    if "venv" not in python_bin and venv_python.exists():
        python_bin = str(venv_python)

    cmd = [python_bin, "-m", "mpremote"]
    if port:
        cmd.extend(["connect", port])
    return cmd


def run_mpremote_command(cmd: list[str], dry_run: bool = False) -> int:
    """Execute mpremote command safely."""
    print(f"[deploy] Running: {' '.join(cmd)}")
    if dry_run:
        print("[deploy] (Dry run - command not executed)")
        return 0

    try:
        res = subprocess.run(cmd, check=False)
        return res.returncode
    except FileNotFoundError:
        print("[deploy] ERROR: mpremote is not installed in the current Python environment.")
        return 1
    except KeyboardInterrupt:
        print("\n[deploy] Aborted by user.")
        return 0


def clean_device_files(port: str | None, dry_run: bool = False) -> int:
    """Remove all files from the ESP32 root filesystem."""
    base_cmd = build_mpremote_base_cmd(port)
    clean_expr = (
        "import os\n"
        "for f in os.listdir():\n"
        "    try:\n"
        "        os.remove(f)\n"
        "        print('Removed:', f)\n"
        "    except Exception as e:\n"
        "        print('Skip:', f, e)\n"
    )
    cmd = [*base_cmd, "exec", clean_expr]
    return run_mpremote_command(cmd, dry_run=dry_run)


def deploy_firmware(
    repo_root: Path,
    port: str | None,
    include_config: bool = False,
    clean: bool = False,
    do_reset: bool = True,
    follow: bool = False,
    dry_run: bool = False,
) -> int:
    """Deploy firmware files from firmware/micropython/ to target ESP32 flash root."""
    firmware_dir = repo_root / "firmware" / "micropython"
    if not firmware_dir.exists():
        print(f"[deploy] ERROR: Firmware directory not found at {firmware_dir}")
        return 1

    existing_files = sorted(p for p in firmware_dir.glob("*.py") if p.name not in EXCLUDE_FILES)

    if include_config:
        for cfg_name in ("config_local.py", "config.json"):
            cfg_path = firmware_dir / cfg_name
            if cfg_path.exists():
                existing_files.append(cfg_path)

    print(
        f"[deploy] Preparing to deploy {len(existing_files)} firmware files from {firmware_dir}: "
        f"{[f.name for f in existing_files]}"
    )

    if not existing_files:
        print("[deploy] No firmware files found to deploy.")
        return 0

    if clean:
        print("[deploy] Cleaning existing files on ESP32...")
        clean_device_files(port=port, dry_run=dry_run)

    base_cmd = build_mpremote_base_cmd(port)
    batch_cp_cmd = [*base_cmd, "cp", *[str(p) for p in existing_files], ":"]
    ret = run_mpremote_command(batch_cp_cmd, dry_run=dry_run)
    if ret != 0 and not dry_run and port:
        print(
            "[deploy] Device unresponsive to raw REPL handshake. Attempting hardware reset recovery..."
        )
        hardware_reset_device(port)
        time.sleep(1.0)
        ret = run_mpremote_command(batch_cp_cmd, dry_run=dry_run)

    if ret != 0:
        print(
            "[deploy] Warning: Batch transfer failed, falling back to sequential file deployment..."
        )
        for local_path in existing_files:
            remote_dest = f":{local_path.name}"
            cp_cmd = [*base_cmd, "cp", str(local_path), remote_dest]
            ret = run_mpremote_command(cp_cmd, dry_run=dry_run)
            if ret != 0:
                print(f"[deploy] ERROR: Failed to copy {local_path.name}")
                return ret

    print("[deploy] All firmware files copied successfully.")

    if do_reset:
        if dry_run:
            print(f"[dry-run] Would perform hardware reset on {port}...")
        else:
            print("[deploy] Performing hardware reset on device...")
            ret = hardware_reset_device(port)
            if ret != 0:
                print("[deploy] Warning: Hardware reset failed, attempting soft-reset fallback...")
                reset_cmd = [*build_mpremote_base_cmd(port), "soft-reset"]
                run_mpremote_command(reset_cmd, dry_run=dry_run)

        if follow:
            return monitor_device(port=port, dry_run=dry_run)

    return 0


def hardware_reset_device(port: str | None) -> int:
    """Perform physical hardware reset of ESP32 via RTS line pulse."""
    if not port:
        print("[reset] Error: No serial port specified or detected.")
        return 1
    try:
        import serial
    except ImportError:
        print(
            "[reset] Error: pyserial is required for hardware reset. "
            'Run: python -m pip install -e ".[dev]"'
        )
        return 1

    try:
        print(f"[reset] Triggering physical hardware reset via RTS line on {port}...")
        with serial.Serial(port, 115200) as ser:
            ser.setDTR(False)
            ser.setRTS(True)
            time.sleep(0.1)
            ser.setRTS(False)
            time.sleep(0.2)
        print("[reset] Hardware reset pulse completed.")
        return 0
    except (serial.SerialException, OSError) as exc:
        print(f"[reset] Error during hardware reset: {exc}")
        return 1


def monitor_device(port: str | None, baudrate: int = 115200, dry_run: bool = False) -> int:
    """Stream live serial stdout from device like 'tail -f' without interrupting MicroPython execution."""
    if dry_run:
        print(f"[dry-run] Would monitor serial port {port} at {baudrate} baud.")
        return 0

    if not port:
        print("[monitor] Error: No serial port specified or detected.")
        return 1

    try:
        import serial
    except ImportError:
        print(
            "[monitor] Error: pyserial is required for serial monitoring. "
            'Run: python -m pip install -e ".[dev]"'
        )
        return 1

    print(f"[monitor] Listening to serial output on {port} ({baudrate} baud)...")
    print("[monitor] Device is running in background. Press Ctrl+C to exit monitor.")

    try:
        with serial.Serial(port, baudrate=baudrate, timeout=0.1) as ser:
            while True:
                line = ser.readline()
                if line:
                    try:
                        text = line.decode("utf-8", errors="replace")
                        sys.stdout.write(text)
                        sys.stdout.flush()
                    except UnicodeDecodeError, OSError:
                        pass
    except KeyboardInterrupt:
        print("\n[monitor] Monitoring stopped. (Device continues running).")
        return 0
    except (serial.SerialException, OSError) as exc:
        print(f"\n[monitor] Serial error: {exc}")
        return 1


def list_device_files(port: str | None, dry_run: bool = False) -> int:
    """List files on device filesystem."""
    cmd = [*build_mpremote_base_cmd(port), "ls", ":"]
    return run_mpremote_command(cmd, dry_run=dry_run)


def open_repl(port: str | None, dry_run: bool = False) -> int:
    """Open interactive MicroPython REPL."""
    cmd = [*build_mpremote_base_cmd(port), "repl"]
    return run_mpremote_command(cmd, dry_run=dry_run)


def reset_device(port: str | None, hard: bool = False, dry_run: bool = False) -> int:
    """Reset device."""
    if hard:
        if dry_run:
            print(f"[dry-run] Would trigger physical hardware reset via RTS on {port}")
            return 0
        return hardware_reset_device(port)
    action = "soft-reset"
    cmd = [*build_mpremote_base_cmd(port), action]
    return run_mpremote_command(cmd, dry_run=dry_run)


def run_script_on_device(script_path: str, port: str | None, dry_run: bool = False) -> int:
    """Run a local script on device without copying permanently."""
    cmd = [*build_mpremote_base_cmd(port), "run", script_path]
    return run_mpremote_command(cmd, dry_run=dry_run)


def resolve_config_key(raw_key: str) -> str:
    """Resolve a native config.json key or .env-style alias to a canonical config key."""
    cleaned = raw_key.strip()
    if not cleaned:
        raise ValueError("Configuration key cannot be empty.")

    upper_key = cleaned.upper()
    if upper_key in CONFIG_KEY_ALIASES:
        return CONFIG_KEY_ALIASES[upper_key]

    lower_key = cleaned.lower()
    if lower_key in CONFIG_FIELD_TYPES:
        return lower_key

    valid_keys = ", ".join(sorted(CONFIG_FIELD_TYPES))
    raise ValueError(f"Unknown configuration key '{raw_key}'. Valid keys: {valid_keys}")


def coerce_config_value(key: str, raw_value: str, raw_key: str | None = None) -> Any:
    """Coerce a CLI string value into the target type for the given config key."""
    target_type = CONFIG_FIELD_TYPES.get(key)
    if target_type is None:
        raise ValueError(f"Unknown configuration key '{key}'.")

    val_str = raw_value.strip()
    if raw_key and raw_key.strip().upper() == "SNIPPEN_DOORMAN_API_URL":
        val_str = val_str.removesuffix("/").removesuffix("/door")

    if target_type is int:
        try:
            return int(float(val_str))
        except ValueError as exc:
            raise ValueError(f"Key '{key}' requires an integer value, got '{raw_value}'.") from exc

    if target_type is bool:
        lower_val = val_str.lower()
        if lower_val in {"true", "1", "yes", "on"}:
            return True
        if lower_val in {"false", "0", "no", "off"}:
            return False
        raise ValueError(
            f"Key '{key}' requires a boolean value (true/false/1/0), got '{raw_value}'."
        )

    if target_type is list:
        try:
            parsed = json.loads(val_str)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Key '{key}' requires valid JSON list, got '{raw_value}'.") from exc
        if not isinstance(parsed, list):
            raise ValueError(f"Key '{key}' requires a JSON list, got {type(parsed).__name__}.")
        return parsed

    return val_str


def mask_config_for_display(cfg: dict[str, Any], show_secrets: bool = False) -> dict[str, Any]:
    """Return a copy of config with sensitive values masked unless show_secrets is True."""
    if show_secrets:
        return dict(cfg)

    masked: dict[str, Any] = {}
    for k, v in cfg.items():
        if k in SECRET_CONFIG_KEYS and isinstance(v, str) and v:
            masked[k] = f"{v[:4]}****" if len(v) > 4 else "****"
        elif k == "locks" and isinstance(v, list):
            masked_locks = []
            for item in v:
                if isinstance(item, dict):
                    lock_copy = dict(item)
                    if isinstance(lock_copy.get("key"), str) and lock_copy["key"]:
                        lock_copy["key"] = "****"
                    masked_locks.append(lock_copy)
                else:
                    masked_locks.append(item)
            masked[k] = masked_locks
        else:
            masked[k] = v
    return masked


def run_mpremote_capture(cmd: list[str], dry_run: bool = False) -> tuple[int, str, str]:
    """Execute an mpremote command and return (returncode, stdout, stderr)."""
    print(f"[config] Running: {' '.join(cmd)}")
    if dry_run:
        print("[config] (Dry run - command not executed)")
        return 0, "", ""

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        return res.returncode, res.stdout, res.stderr
    except FileNotFoundError:
        return 1, "", "mpremote is not installed in the current Python environment."
    except KeyboardInterrupt:
        return 130, "", "Aborted by user."


def _parse_json_from_stdout(stdout: str) -> dict[str, Any]:
    """Extract the last JSON object line from mpremote stdout."""
    for line in reversed(stdout.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
    raise ValueError(f"Could not parse JSON configuration from device output: {stdout!r}")


def device_config(
    port: str | None,
    key: str | None = None,
    value: str | None = None,
    show_secrets: bool = False,
    do_reset: bool = True,
    as_json: bool = False,
    dry_run: bool = False,
) -> int:
    """Read or update ESP32 config.json via mpremote without editing JSON manually."""
    base_cmd = build_mpremote_base_cmd(port)

    if key is not None and value is not None:
        try:
            resolved_key = resolve_config_key(key)
            coerced_value = coerce_config_value(resolved_key, value, raw_key=key)
        except ValueError as exc:
            print(f"[config] ERROR: {exc}")
            return 1

        payload_json = json.dumps({resolved_key: coerced_value})
        expr = (
            "import ujson as json\n"
            "from config import save_config\n"
            f"ok = save_config(json.loads({payload_json!r}))\n"
            "print('OK' if ok else 'ERR')\n"
        )
        cmd = [*base_cmd, "exec", expr]
        ret, stdout, stderr = run_mpremote_capture(cmd, dry_run=dry_run)
        if dry_run:
            print(f"[config] Would set {resolved_key} = {coerced_value!r}")
            return 0
        if ret != 0 or "OK" not in stdout:
            err_msg = stderr.strip() or stdout.strip() or f"exit code {ret}"
            print(f"[config] ERROR: Failed to update {resolved_key}: {err_msg}")
            return ret if ret != 0 else 1

        display_val = (
            "****"
            if (not show_secrets and resolved_key in SECRET_CONFIG_KEYS and coerced_value)
            else repr(coerced_value)
        )
        print(f"[config] Updated {resolved_key} = {display_val} in config.json")

        if do_reset:
            print("[config] Resetting device so new configuration takes effect...")
            reset_ret = hardware_reset_device(port)
            if reset_ret != 0:
                print("[config] Hardware reset failed, attempting soft-reset fallback...")
                reset_cmd = [*base_cmd, "soft-reset"]
                return run_mpremote_command(reset_cmd, dry_run=dry_run)
        return 0

    resolved_read_key: str | None = None
    if key is not None:
        try:
            resolved_read_key = resolve_config_key(key)
        except ValueError as exc:
            print(f"[config] ERROR: {exc}")
            return 1

    read_expr = (
        "import ujson as json\nfrom config import load_config\nprint(json.dumps(load_config()))\n"
    )
    cmd = [*base_cmd, "exec", read_expr]
    ret, stdout, stderr = run_mpremote_capture(cmd, dry_run=dry_run)
    if dry_run:
        return 0
    if ret != 0:
        err_msg = stderr.strip() or stdout.strip() or f"exit code {ret}"
        print(f"[config] ERROR: Failed to read config from device: {err_msg}")
        return ret

    try:
        cfg = _parse_json_from_stdout(stdout)
    except (ValueError, json.JSONDecodeError) as exc:
        print(f"[config] ERROR: {exc}")
        return 1

    masked = mask_config_for_display(cfg, show_secrets=show_secrets)
    if resolved_read_key is not None:
        val = masked.get(resolved_read_key)
        if as_json:
            print(json.dumps({resolved_read_key: val}, indent=2))
        else:
            print(f"{resolved_read_key} = {val!r}")
        return 0

    if as_json:
        print(json.dumps(masked, indent=2, sort_keys=True))
    else:
        for k in sorted(masked):
            print(f"{k} = {masked[k]!r}")
    return 0


def main(argv: list[str] | None = None) -> int:
    common_parser = argparse.ArgumentParser(add_help=False)
    common_parser.add_argument(
        "--port",
        "-p",
        help="Serial port (e.g. /dev/ttyACM0 or /dev/ttyUSB0). If omitted, attempts auto-detection.",
        default=argparse.SUPPRESS,
    )
    common_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print actions without communicating with hardware.",
        default=argparse.SUPPRESS,
    )
    common_parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Enable verbose output logging",
        default=argparse.SUPPRESS,
    )

    parser = argparse.ArgumentParser(
        description="Snippen Doorman ESP32 Firmware Deployment Tool",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        parents=[common_parser],
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    deploy_parser = subparsers.add_parser(
        "deploy",
        parents=[common_parser],
        help="Deploy firmware files to ESP32",
    )
    deploy_parser.add_argument(
        "--include-config",
        action="store_true",
        help="Also upload config_local.py or config.json if present",
    )
    deploy_parser.add_argument(
        "--clean",
        action="store_true",
        help="Remove all existing files on device before deploying",
    )
    deploy_parser.add_argument(
        "--no-reset",
        action="store_true",
        help="Do not reset device after uploading",
    )
    deploy_parser.add_argument(
        "--follow",
        "-f",
        action="store_true",
        dest="follow",
        help="Follow live output from device (like 'tail -f') after deploy and reset",
    )

    monitor_parser = subparsers.add_parser(
        "monitor",
        parents=[common_parser],
        help="Stream live stdout output from device (like 'tail -f') without interrupting execution",
    )
    monitor_parser.add_argument(
        "--baudrate",
        "-b",
        type=int,
        default=115200,
        help="Serial baud rate",
    )

    subparsers.add_parser(
        "ls", parents=[common_parser], help="List files in root filesystem of device"
    )
    subparsers.add_parser(
        "clean", parents=[common_parser], help="Remove all files from root filesystem of device"
    )
    subparsers.add_parser("repl", parents=[common_parser], help="Open interactive MicroPython REPL")

    reset_parser = subparsers.add_parser(
        "reset", parents=[common_parser], help="Reset the microcontroller"
    )
    reset_parser.add_argument(
        "--hard",
        action="store_true",
        help="Perform hard reset instead of soft reset",
    )

    run_parser = subparsers.add_parser(
        "run", parents=[common_parser], help="Run a local script on device"
    )
    run_parser.add_argument("script", help="Path to local python script to execute")

    config_parser = subparsers.add_parser(
        "config",
        parents=[common_parser],
        help="Read or update ESP32 config.json without editing JSON manually",
    )
    config_subparsers = config_parser.add_subparsers(dest="config_command", required=True)

    config_set_parser = config_subparsers.add_parser(
        "set",
        parents=[common_parser],
        help="Update a configuration setting on ESP32",
    )
    config_set_parser.add_argument(
        "key",
        help="Config key or .env alias (e.g. sync_interval_sec or SNIPPEN_DOORMAN_SYNC_INTERVAL)",
    )
    config_set_parser.add_argument(
        "value",
        help="New value to set",
    )
    config_set_parser.add_argument(
        "--no-reset",
        action="store_true",
        help="Do not reset device after updating configuration",
    )
    config_set_parser.add_argument(
        "--show-secrets",
        action="store_true",
        help="Display unmasked secret value when updating",
    )

    config_get_parser = config_subparsers.add_parser(
        "get",
        parents=[common_parser],
        help="Read a single configuration setting from ESP32",
    )
    config_get_parser.add_argument(
        "key",
        help="Config key or .env alias (e.g. sync_interval_sec or SNIPPEN_DOORMAN_SYNC_INTERVAL)",
    )
    config_get_parser.add_argument(
        "--show-secrets",
        action="store_true",
        help="Display unmasked secrets (tokens, passwords, lock keys)",
    )
    config_get_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output configuration as JSON",
    )

    config_list_parser = config_subparsers.add_parser(
        "list",
        parents=[common_parser],
        help="List all configuration settings from ESP32",
    )
    config_list_parser.add_argument(
        "--show-secrets",
        action="store_true",
        help="Display unmasked secrets (tokens, passwords, lock keys)",
    )
    config_list_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output configuration as JSON",
    )

    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    port = getattr(args, "port", None)
    dry_run = bool(getattr(args, "dry_run", False))

    if not port and not dry_run:
        detected = find_default_port()
        if detected:
            print(f"[deploy] Auto-detected serial port: {detected}")
            port = detected
        else:
            print("[deploy] Warning: No serial port auto-detected (/dev/ttyACM* or /dev/ttyUSB*).")

    if args.command == "deploy":
        return deploy_firmware(
            repo_root=repo_root,
            port=port,
            include_config=args.include_config,
            clean=args.clean,
            do_reset=not args.no_reset,
            follow=args.follow,
            dry_run=dry_run,
        )
    elif args.command == "monitor":
        return monitor_device(port=port, baudrate=args.baudrate, dry_run=dry_run)
    elif args.command == "ls":
        return list_device_files(port=port, dry_run=dry_run)
    elif args.command == "clean":
        return clean_device_files(port=port, dry_run=dry_run)
    elif args.command == "repl":
        return open_repl(port=port, dry_run=dry_run)
    elif args.command == "reset":
        return reset_device(port=port, hard=args.hard, dry_run=dry_run)
    elif args.command == "run":
        return run_script_on_device(args.script, port=port, dry_run=dry_run)
    elif args.command == "config":
        if args.config_command == "set":
            return device_config(
                port=port,
                key=args.key,
                value=args.value,
                show_secrets=args.show_secrets,
                do_reset=not args.no_reset,
                dry_run=dry_run,
            )
        if args.config_command == "get":
            return device_config(
                port=port,
                key=args.key,
                show_secrets=args.show_secrets,
                as_json=args.as_json,
                dry_run=dry_run,
            )
        return device_config(
            port=port,
            show_secrets=args.show_secrets,
            as_json=args.as_json,
            dry_run=dry_run,
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
