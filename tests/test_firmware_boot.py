"""Unit tests for firmware/micropython/boot.py."""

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

from tests.mocks.micropython_mocks import MicroPythonEnvironment


@pytest.fixture
def mpy_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[MicroPythonEnvironment]:
    monkeypatch.chdir(tmp_path)
    env = MicroPythonEnvironment()
    env.install()
    sys.modules.pop("boot", None)
    yield env
    env.uninstall()
    sys.modules.pop("boot", None)


def test_boot_sequence_success_without_modem(mpy_env: MicroPythonEnvironment) -> None:
    import boot

    assert boot.boot() is True


def test_sleep_ms_feeding_wdt(mpy_env: MicroPythonEnvironment) -> None:
    import boot
    import machine

    wdt = machine.WDT()
    assert wdt.feed_count == 0
    boot.sleep_ms_feeding_wdt(1000)
    assert wdt.feed_count == 4


def test_ota_pending_triggers_rollback_after_max_attempts(
    mpy_env: MicroPythonEnvironment, tmp_path: Path
) -> None:
    import boot

    (tmp_path / "main.py").write_text("broken", encoding="utf-8")
    (tmp_path / "main.py.bak").write_text("working", encoding="utf-8")
    (tmp_path / boot.OTA_PENDING_FILE).write_text(
        json.dumps(
            {
                "pending": True,
                "version": "1.2.3",
                "files": ["main.py"],
                "boot_attempts": 1,
                "max_attempts": 1,
            }
        ),
        encoding="utf-8",
    )

    assert boot.check_and_handle_ota_pending() is True
    assert (tmp_path / "main.py").read_text(encoding="utf-8") == "working"
    assert not (tmp_path / boot.OTA_PENDING_FILE).exists()
    failed = json.loads((tmp_path / boot.OTA_FAILED_FILE).read_text(encoding="utf-8"))
    assert failed["failed_version"] == "1.2.3"
