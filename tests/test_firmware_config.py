"""Unit tests for firmware/micropython/config.py."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

FIRMWARE_DIR = Path(__file__).resolve().parent.parent / "firmware" / "micropython"
if str(FIRMWARE_DIR) not in sys.path:
    sys.path.insert(0, str(FIRMWARE_DIR))

import config


def test_get_default_config() -> None:
    cfg = config.get_default_config()
    assert isinstance(cfg, dict)
    assert cfg["board_profile"] == "esp32_s3_n16r8"
    assert cfg["pin_boot_button"] == 0
    assert cfg["lock_id"] == ""
    assert cfg["locks"] == []
    assert cfg["provision_lead_time_min"] == 60
    assert cfg["rtc_sync_interval_sec"] == 86400
    assert cfg["ota_repo"] == "jonasfh/snippen-doorman-service"
    assert cfg["ota_check_on_boot"] is True


def test_load_config_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "config_local", None)
    monkeypatch.chdir(tmp_path)
    loaded = config.load_config(str(tmp_path / "non_existent_config.json"))
    assert loaded["board_profile"] == "esp32_s3_n16r8"
    assert loaded["wifi_ssid"] == ""
    assert loaded["locks"] == []


def test_load_config_json_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "config_local", None)
    monkeypatch.chdir(tmp_path)
    json_path = tmp_path / "test_config.json"
    data = {
        "board_profile": "lilygo_t_sim7670e",
        "wifi_ssid": "Test-WiFi",
        "wifi_password": "MySecretPassword",
        "lock_id": "grendehuset-hoveddor",
        "locks": [
            {
                "name": "Hoveddør",
                "ble_mac": "AA:BB:CC:DD:EE:FF",
                "offline_key": "00" * 16,
                "key_slot": 1,
            }
        ],
    }
    json_path.write_text(json.dumps(data), encoding="utf-8")

    loaded = config.load_config(str(json_path))
    assert loaded["board_profile"] == "lilygo_t_sim7670e"
    assert loaded["wifi_ssid"] == "Test-WiFi"
    assert loaded["wifi_password"] == "MySecretPassword"
    assert loaded["lock_id"] == "grendehuset-hoveddor"
    assert len(loaded["locks"]) == 1


def test_load_config_module_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_local = types.ModuleType("config_local")
    fake_local.WIFI_SSID = "Module-WiFi"  # type: ignore[attr-defined]
    fake_local.LOCK_ID = "modul-lock"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "config_local", fake_local)

    loaded = config.load_config(str(tmp_path / "non_existent.json"))
    assert loaded["wifi_ssid"] == "Module-WiFi"
    assert loaded["lock_id"] == "modul-lock"


def test_save_config_preserves_secrets_when_empty(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    assert config.save_config(
        {"wifi_ssid": "MyNet", "wifi_password": "secret", "snippen_api_token": "tok123"},
        config_path=str(cfg_path),
    )
    # Updating with empty secret should NOT overwrite existing secret
    assert config.save_config(
        {"wifi_ssid": "MyNet2", "wifi_password": "", "snippen_api_token": "  "},
        config_path=str(cfg_path),
    )
    saved = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved["wifi_ssid"] == "MyNet2"
    assert saved["wifi_password"] == "secret"
    assert saved["snippen_api_token"] == "tok123"
