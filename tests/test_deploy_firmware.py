"""Tests for ESP32 firmware deployment and device config CLI helpers."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from scripts.deploy_firmware import (
    coerce_config_value,
    device_config,
    main,
    mask_config_for_display,
    resolve_config_key,
)


def test_resolve_config_key_aliases_and_native() -> None:
    """Resolve both .env-style aliases and native config.json keys."""
    assert resolve_config_key("SNIPPEN_DOORMAN_SYNC_INTERVAL") == "sync_interval_sec"
    assert resolve_config_key("snippen_doorman_sync_interval") == "sync_interval_sec"
    assert resolve_config_key("sync_interval_sec") == "sync_interval_sec"
    assert resolve_config_key("SNIPPEN_DOORMAN_API_TOKEN") == "snippen_api_token"
    assert resolve_config_key("SNIPPEN_PIN_LEAD_TIME_MINUTES") == "provision_lead_time_min"
    assert resolve_config_key("OTA_CHECK_ON_BOOT") == "ota_check_on_boot"


def test_resolve_config_key_unknown_raises() -> None:
    """Reject unknown configuration keys with helpful error."""
    with pytest.raises(ValueError, match="Unknown configuration key"):
        resolve_config_key("NON_EXISTENT_KEY")

    with pytest.raises(ValueError, match="cannot be empty"):
        resolve_config_key("   ")


def test_coerce_config_value_types() -> None:
    """Coerce CLI string values to int, bool, list, and str."""
    assert coerce_config_value("sync_interval_sec", "60") == 60
    assert coerce_config_value("sync_interval_sec", "60.0") == 60
    assert coerce_config_value("ota_check_on_boot", "true") is True
    assert coerce_config_value("ota_check_on_boot", "0") is False
    assert coerce_config_value("locks", '[{"name": "Festsalen"}]') == [{"name": "Festsalen"}]
    assert (
        coerce_config_value(
            "snippen_api_base_url",
            "https://example.no/wp-json/snippen/v1/door",
            raw_key="SNIPPEN_DOORMAN_API_URL",
        )
        == "https://example.no/wp-json/snippen/v1"
    )


def test_coerce_config_value_invalid_raises() -> None:
    """Raise ValueError on invalid type conversions."""
    with pytest.raises(ValueError, match="requires an integer"):
        coerce_config_value("sync_interval_sec", "abc")

    with pytest.raises(ValueError, match="requires a boolean"):
        coerce_config_value("ota_check_on_boot", "maybe")

    with pytest.raises(ValueError, match="requires a JSON list"):
        coerce_config_value("locks", '{"not": "a list"}')


def test_mask_config_for_display() -> None:
    """Mask tokens, passwords, and lock keys unless show_secrets is True."""
    cfg = {
        "sync_interval_sec": 60,
        "wifi_password": "supersecretpassword",
        "snippen_api_token": "sdo_1234567890",
        "locks": [{"name": "Festsalen", "key": "00112233445566778899aabbccddeeff"}],
    }

    masked = mask_config_for_display(cfg, show_secrets=False)
    assert masked["sync_interval_sec"] == 60
    assert masked["wifi_password"] == "supe****"
    assert masked["snippen_api_token"] == "sdo_****"
    assert masked["locks"][0]["key"] == "****"

    unmasked = mask_config_for_display(cfg, show_secrets=True)
    assert unmasked["wifi_password"] == "supersecretpassword"
    assert unmasked["snippen_api_token"] == "sdo_1234567890"
    assert unmasked["locks"][0]["key"] == "00112233445566778899aabbccddeeff"


def test_device_config_set_updates_and_resets(capsys: pytest.CaptureFixture[str]) -> None:
    """Setting a config key executes save_config on device and resets by default."""
    with (
        patch(
            "scripts.deploy_firmware.run_mpremote_capture", return_value=(0, "OK\n", "")
        ) as m_run,
        patch("scripts.deploy_firmware.hardware_reset_device", return_value=0) as m_reset,
    ):
        rc = device_config(
            port="/dev/ttyACM0",
            key="SNIPPEN_DOORMAN_SYNC_INTERVAL",
            value="60",
            do_reset=True,
        )

    assert rc == 0
    m_run.assert_called_once()
    cmd = m_run.call_args[0][0]
    assert "save_config" in cmd[-1]
    assert '"sync_interval_sec": 60' in cmd[-1]
    m_reset.assert_called_once_with("/dev/ttyACM0")
    out = capsys.readouterr().out
    assert "Updated sync_interval_sec = 60 in config.json" in out


def test_device_config_set_no_reset() -> None:
    """Setting a config key with do_reset=False skips hardware reset."""
    with (
        patch("scripts.deploy_firmware.run_mpremote_capture", return_value=(0, "OK\n", "")),
        patch("scripts.deploy_firmware.hardware_reset_device") as m_reset,
    ):
        rc = device_config(
            port="/dev/ttyACM0",
            key="sync_interval_sec",
            value="60",
            do_reset=False,
        )

    assert rc == 0
    m_reset.assert_not_called()


def test_device_config_read_single_and_all(capsys: pytest.CaptureFixture[str]) -> None:
    """Reading config parses JSON from device and masks secrets."""
    sample_cfg = {
        "sync_interval_sec": 60,
        "wifi_password": "secret",
        "snippen_api_token": "sdo_abcdef",
    }
    stdout_payload = f"{json.dumps(sample_cfg)}\n"

    with patch(
        "scripts.deploy_firmware.run_mpremote_capture",
        return_value=(0, stdout_payload, ""),
    ):
        rc_single = device_config(port="/dev/ttyACM0", key="SNIPPEN_DOORMAN_SYNC_INTERVAL")
        out_single = capsys.readouterr().out
        assert rc_single == 0
        assert "sync_interval_sec = 60" in out_single

        rc_all = device_config(port="/dev/ttyACM0")
        out_all = capsys.readouterr().out
        assert rc_all == 0
        assert "sync_interval_sec = 60" in out_all
        assert "wifi_password = 'secr****'" in out_all


def test_cli_config_set_get_list_dispatch() -> None:
    """CLI routes config set, get, and list subcommands properly."""
    with patch("scripts.deploy_firmware.device_config", return_value=0) as m_cfg:
        assert main(["config", "set", "SNIPPEN_DOORMAN_SYNC_INTERVAL", "60", "--dry-run"]) == 0
        m_cfg.assert_called_once_with(
            port=None,
            key="SNIPPEN_DOORMAN_SYNC_INTERVAL",
            value="60",
            show_secrets=False,
            do_reset=True,
            dry_run=True,
        )

    with patch("scripts.deploy_firmware.device_config", return_value=0) as m_cfg:
        assert main(["config", "get", "SNIPPEN_DOORMAN_SYNC_INTERVAL", "--dry-run"]) == 0
        m_cfg.assert_called_once_with(
            port=None,
            key="SNIPPEN_DOORMAN_SYNC_INTERVAL",
            show_secrets=False,
            as_json=False,
            dry_run=True,
        )

    with patch("scripts.deploy_firmware.device_config", return_value=0) as m_cfg:
        assert main(["config", "list", "--json", "--dry-run"]) == 0
        m_cfg.assert_called_once_with(
            port=None,
            show_secrets=False,
            as_json=True,
            dry_run=True,
        )


def test_cli_config_set_get_list_dispatch() -> None:
    """CLI routes config set, get, and list subcommands properly."""
    with patch("scripts.deploy_firmware.device_config", return_value=0) as m_cfg:
        assert (
            main(["config", "set", "SNIPPEN_DOORMAN_SYNC_INTERVAL", "60", "--dry-run"]) == 0
        )
        m_cfg.assert_called_once_with(
            port=None,
            key="SNIPPEN_DOORMAN_SYNC_INTERVAL",
            value="60",
            show_secrets=False,
            do_reset=True,
            dry_run=True,
        )

    with patch("scripts.deploy_firmware.device_config", return_value=0) as m_cfg:
        assert main(["config", "get", "SNIPPEN_DOORMAN_SYNC_INTERVAL", "--dry-run"]) == 0
        m_cfg.assert_called_once_with(
            port=None,
            key="SNIPPEN_DOORMAN_SYNC_INTERVAL",
            show_secrets=False,
            as_json=False,
            dry_run=True,
        )

    with patch("scripts.deploy_firmware.device_config", return_value=0) as m_cfg:
        assert main(["config", "list", "--json", "--dry-run"]) == 0
        m_cfg.assert_called_once_with(
            port=None,
            show_secrets=False,
            as_json=True,
            dry_run=True,
        )
