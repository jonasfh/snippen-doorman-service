"""Unit tests for firmware/micropython/ota.py."""

from __future__ import annotations

import hashlib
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

from tests.mocks.micropython_mocks import MicroPythonEnvironment, MockResponse


@pytest.fixture
def mpy_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[MicroPythonEnvironment]:
    monkeypatch.chdir(tmp_path)
    env = MicroPythonEnvironment()
    env.install()
    sys.modules.pop("ota", None)
    yield env
    env.uninstall()
    sys.modules.pop("ota", None)


def create_sample_bundle(
    version: str = "1.1.0",
    files_content: dict[str, str] | None = None,
) -> dict:
    if files_content is None:
        files_content = {
            "main.py": "print('new main 1.1.0')\n",
            "version.py": f'FIRMWARE_VERSION = "{version}"\n',
        }

    files_dict = {}
    for name, content in files_content.items():
        content_bytes = content.encode("utf-8")
        files_dict[name] = {
            "sha256": hashlib.sha256(content_bytes).hexdigest(),
            "size": len(content_bytes),
            "content": content,
        }

    return {
        "version": version,
        "tag": f"v{version}",
        "files": files_dict,
    }


def test_parse_semver_and_is_newer_version(mpy_env: MicroPythonEnvironment) -> None:
    import ota

    assert ota.parse_semver("0.27.0") == (0, 27, 0)
    assert ota.parse_semver("v1.2.3") == (1, 2, 3)
    assert ota.is_newer_version("0.27.1", "0.27.0") is True
    assert ota.is_newer_version("0.27.0", "0.27.0") is False


def test_validate_bundle_checks_checksum_and_forbidden_files(
    mpy_env: MicroPythonEnvironment,
) -> None:
    import ota

    bundle = create_sample_bundle("1.1.0")
    valid, msg = ota.validate_bundle(bundle, current_version="0.27.0")
    assert valid is True
    assert msg == "Valid"

    bad_bundle = create_sample_bundle("1.1.0")
    bad_bundle["files"]["main.py"]["sha256"] = "0" * 64
    valid_bad, msg_bad = ota.validate_bundle(bad_bundle, current_version="0.27.0")
    assert valid_bad is False
    assert "checksum mismatch" in msg_bad

    forbidden_bundle = create_sample_bundle("1.1.0", files_content={"config.json": "{}"})
    valid_forb, msg_forb = ota.validate_bundle(forbidden_bundle, current_version="0.27.0")
    assert valid_forb is False
    assert "Forbidden" in msg_forb


def test_stage_apply_confirm_and_rollback(mpy_env: MicroPythonEnvironment, tmp_path: Path) -> None:
    import ota

    (tmp_path / "main.py").write_text("print('old main')\n", encoding="utf-8")
    (tmp_path / "version.py").write_text('FIRMWARE_VERSION = "0.27.0"\n', encoding="utf-8")

    bundle = create_sample_bundle("1.1.0")
    staged = ota.stage_bundle(bundle)
    assert len(staged) == 2
    assert ota.apply_staged_update(bundle, staged) is True
    assert ota.is_pending() is True
    assert (tmp_path / "main.py").read_text(encoding="utf-8") == "print('new main 1.1.0')\n"
    assert (tmp_path / "main.py.bak").exists()

    # Test rollback restores original
    assert ota.rollback_ota() is True
    assert ota.is_pending() is False
    assert (tmp_path / "main.py").read_text(encoding="utf-8") == "print('old main')\n"
    assert ota.get_failed_version() == "1.1.0"


def test_ota_client_check_for_update(mpy_env: MicroPythonEnvironment) -> None:
    import ota

    mpy_env.mock_urequests.get_handler = lambda url, headers=None, **kw: MockResponse(
        200, json_data={"tag_name": "v99.0.0"}
    )
    client = ota.OTAClient(config={"wifi_ssid": "TestNet", "wifi_password": "pw"})
    res = client.check_for_update()
    assert res["update_available"] is True
    assert res["version"] == "99.0.0"

    # Confirm healthy removes pending and backup
    Path(ota.OTA_PENDING_FILE).write_text(
        json.dumps({"pending": True, "version": "99.0.0", "files": []}), encoding="utf-8"
    )
    assert ota.confirm_healthy() is True
    assert ota.is_pending() is False


def test_build_firmware_bundle_validates_with_ota(
    mpy_env: MicroPythonEnvironment, tmp_path: Path
) -> None:
    import ota

    from scripts.build_release import build_firmware_bundle

    fw_dir = REPO_ROOT / "firmware" / "micropython"
    bundle_path = build_firmware_bundle(
        firmware_dir=fw_dir,
        output_dir=tmp_path / "dist",
        version="0.27.6",
        tag="v0.27.6",
    )
    bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    assert bundle["version"] == "0.27.6"
    assert bundle["tag"] == "v0.27.6"
    assert "main.py" in bundle["files"]
    assert "config.json" not in bundle["files"]

    ok, msg = ota.validate_bundle(bundle, current_version="0.27.5")
    assert ok is True, msg
