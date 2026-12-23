"""Unit tests for firmware/micropython/ble_config.py."""

from __future__ import annotations

import json
import sys
from collections.abc import Generator
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIRMWARE_DIR = REPO_ROOT / "firmware" / "micropython"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(FIRMWARE_DIR) not in sys.path:
    sys.path.insert(0, str(FIRMWARE_DIR))

from tests.mocks.micropython_mocks import MicroPythonEnvironment, MockBLE


@pytest.fixture
def mpy_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[MicroPythonEnvironment]:
    monkeypatch.chdir(tmp_path)
    env = MicroPythonEnvironment()
    env.install()
    sys.modules.pop("ble_config", None)
    yield env
    env.uninstall()
    sys.modules.pop("ble_config", None)


def test_ble_config_server_start_and_advertising_limits(mpy_env: MicroPythonEnvironment) -> None:
    import ble_config

    ble = MockBLE()
    srv = ble_config.BLEConfigServer(ble=ble, config={"wifi_ssid": "TestNet", "lock_id": "door1"})
    assert srv.start() is True
    assert srv.is_running is True
    assert ble._is_advertising is True
    assert ble._adv_data is not None and len(ble._adv_data) <= 31
    assert ble._resp_data is not None and len(ble._resp_data) <= 31
    assert srv.device_name.startswith("Snippen-Doorman-")


def test_ble_config_masks_secrets_and_preserves_on_empty_write(
    mpy_env: MicroPythonEnvironment,
) -> None:
    import ble_config

    ble = MockBLE()
    cfg = {
        "wifi_ssid": "OldWiFi",
        "wifi_password": "secret-password",
        "snippen_api_token": "secret-token",
        "lock_id": "hoveddor",
        "locks": [
            {
                "name": "Hoveddør",
                "ble_mac": "AA:BB:CC:DD:EE:FF",
                "offline_key": "0123456789abcdef0123456789abcdef",
                "key_slot": 1,
            }
        ],
    }
    srv = ble_config.BLEConfigServer(ble=ble, config=cfg)
    srv.start()

    # Read config characteristic -> secrets must be masked/empty
    read_cfg = json.loads(ble.gatts_read(srv.handle_config).decode("utf-8"))
    assert read_cfg["snippen_api_token"] == ""
    assert read_cfg["locks"][0]["offline_key"] == "01****ef"

    # Write update with empty token/password and masked offline_key -> existing preserved
    ble.simulate_connect(1)
    ble.simulate_write(
        srv.handle_config,
        json.dumps(
            {
                "wifi_ssid": "NewWiFi",
                "wifi_password": "",
                "snippen_api_token": "",
                "locks": [
                    {
                        "name": "Hoveddør",
                        "ble_mac": "AA:BB:CC:DD:EE:FF",
                        "offline_key": "01****ef",
                        "key_slot": 1,
                    }
                ],
            }
        ),
        conn_handle=1,
    )
    assert srv.config["wifi_ssid"] == "NewWiFi"
    assert srv.config["wifi_password"] == "secret-password"
    assert srv.config["snippen_api_token"] == "secret-token"
    assert srv.config["locks"][0]["offline_key"] == "0123456789abcdef0123456789abcdef"


def test_ble_provisioner_commands_and_timeout(mpy_env: MicroPythonEnvironment) -> None:
    import ble_config

    ble = MockBLE()
    prov = ble_config.BleProvisioner(
        cfg={"lock_id": "grendehuset", "locks": [], "provisioning_timeout_sec": 60}
    )
    prov.server.ble = ble
    assert prov.server.start() is True

    ble.simulate_connect(1)
    ble.simulate_write(prov.server.handle_command, json.dumps({"cmd": "SCAN_WIFI"}), conn_handle=1)
    resp_scan = json.loads(ble.gatts_read(prov.server.handle_command).decode("utf-8"))
    assert resp_scan["cmd"] == "SCAN_WIFI"
    assert resp_scan["status"] == "ok"
    assert len(resp_scan["networks"]) >= 1

    ble.simulate_write(prov.server.handle_command, json.dumps({"cmd": "GET_STATUS"}), conn_handle=1)
    resp_status = json.loads(ble.gatts_read(prov.server.handle_command).decode("utf-8"))
    assert resp_status["cmd"] == "GET_STATUS"
    assert resp_status["lock_id"] == "grendehuset"

    # Disconnect and verify timeout stops server
    ble.simulate_disconnect(1)
    mpy_env.mock_time.sleep(65)
    prov.server.poll()
    assert prov.server.is_running is False
