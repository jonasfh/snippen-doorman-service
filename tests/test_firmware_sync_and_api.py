"""Unit and end-to-end tests for snippen_api.py, sync_engine.py, and main.py."""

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

from tests.mocks.micropython_mocks import MicroPythonEnvironment, MockResponse


@pytest.fixture
def mpy_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[MicroPythonEnvironment]:
    monkeypatch.chdir(tmp_path)
    env = MicroPythonEnvironment()
    env.install()
    for mod in ("snippen_api", "sync_engine", "main", "store", "config", "wifi", "ota"):
        sys.modules.pop(mod, None)
    yield env
    env.uninstall()
    for mod in ("snippen_api", "sync_engine", "main", "store", "config", "wifi", "ota"):
        sys.modules.pop(mod, None)


class MockYaleClient:
    def __init__(self, address: str, offline_key: str, key_slot: int = 1) -> None:
        self.address = address
        self.pins: dict[int, tuple[str, int | None, int | None]] = {}
        self.rtc_synced: list[int] = []
        self.disconnected = False

    def add_pin(
        self, pin: str, slot: int, valid_from: int | None = None, valid_to: int | None = None
    ) -> dict:
        self.pins[slot] = (pin, valid_from, valid_to)
        return {"slot": slot, "pin": pin}

    def delete_pin(self, slot: int) -> bool:
        self.pins.pop(slot, None)
        return True

    def set_rtc(self, ts: int | None = None) -> int:
        assert ts is not None
        self.rtc_synced.append(ts)
        return ts

    def get_status(self) -> dict:
        return {
            "address": self.address,
            "lock_status": "locked",
            "door_status": "closed",
            "battery": 95,
        }

    def disconnect(self) -> None:
        self.disconnected = True


def test_snippen_api_client_endpoints(mpy_env: MicroPythonEnvironment) -> None:
    import snippen_api

    client = snippen_api.SnippenApiClient(
        base_url="https://example.com/wp-json/snippen/v1",
        api_token="tok123",
    )
    assert client.base_url == "https://example.com/wp-json/snippen/v1/door"

    mpy_env.mock_urequests.get_handler = lambda url, headers=None, **kw: MockResponse(
        200,
        json_data={
            "bookings": [
                {"id": 10, "start_time": "2026-11-14T10:00:00Z", "end_time": "2026-11-14T12:00:00Z"}
            ]
        },
    )
    bookings = client.fetch_bookings(lock_id="hoveddor")
    assert bookings is not None
    assert len(bookings) == 1
    assert "lock_id=hoveddor" in mpy_env.mock_urequests.requests_log[-1]["url"]

    assert client.update_booking_code("10", "123456") is True
    assert mpy_env.mock_urequests.requests_log[-1]["method"] == "PATCH"

    assert client.push_door_status({"lock_id": "hoveddor", "locks": []}) is True
    assert mpy_env.mock_urequests.requests_log[-1]["method"] == "POST"


def test_sync_engine_jit_provision_expiry_and_cancellation(
    mpy_env: MicroPythonEnvironment, tmp_path: Path
) -> None:
    import snippen_api
    import store
    import sync_engine

    # 2026-11-14T10:00:00Z
    t_start = sync_engine.parse_utc_iso("2026-11-14T10:00:00Z")
    t_end = sync_engine.parse_utc_iso("2026-11-14T12:00:00Z")
    assert t_start is not None and t_end is not None
    assert sync_engine.format_utc_iso(t_start) == "2026-11-14T10:00:00Z"

    locks_cfg = [
        {
            "name": "Hoveddør",
            "ble_mac": "AA:BB:CC:DD:EE:01",
            "offline_key": "00" * 16,
            "key_slot": 1,
        },
        {"name": "Bakdør", "ble_mac": "AA:BB:CC:DD:EE:02", "offline_key": "11" * 16, "key_slot": 1},
    ]
    clients_by_mac = {
        c["ble_mac"]: MockYaleClient(c["ble_mac"], c["offline_key"]) for c in locks_cfg
    }

    st = store.FirmwareStore(str(tmp_path / "res.json"), str(tmp_path / "slots.json"))
    api = snippen_api.SnippenApiClient(base_url="https://example.com/wp-json/snippen/v1/door")

    current_bookings = [
        {
            "id": "501",
            "start_time": "2026-11-14T10:00:00Z",
            "end_time": "2026-11-14T12:00:00Z",
            "door_code": None,
        }
    ]
    mpy_env.mock_urequests.get_handler = lambda url, headers=None, **kw: MockResponse(
        200, json_data={"bookings": current_bookings}
    )

    engine = sync_engine.SyncEngine(
        api_client=api,
        store=st,
        locks_config=locks_cfg,
        lock_client_factory=lambda mac, key, slot: clients_by_mac[mac],
        lock_id="grendehuset",
        lead_time_min=60,
        rtc_sync_interval_sec=86400,
    )

    # 1) 2 hours before start: pending, PIN generated & PATCHed, not on locks yet
    res1 = engine.sync_once(now_unix=t_start - 7200)
    assert res1["ok"] is True
    assert res1["provisioned"] == 0
    assert res1["rtc_synced"] is True
    assert res1["status_pushed"] is True
    assert len(clients_by_mac["AA:BB:CC:DD:EE:01"].pins) == 0
    rec = st.get_reservation("501")
    assert rec is not None and rec["status"] == "pending" and len(rec["pin"]) == 6

    # 2) 30 min before start (within 60m lead time): provisioned to BOTH locks
    res2 = engine.sync_once(now_unix=t_start - 1800)
    assert res2["provisioned"] == 1
    assert res2["rtc_synced"] is False  # within 24h
    assert len(clients_by_mac["AA:BB:CC:DD:EE:01"].pins) == 1
    assert len(clients_by_mac["AA:BB:CC:DD:EE:02"].pins) == 1
    assert st.get_reservation("501")["status"] == "provisioned"

    # 3) Cancelled (removed from bookings): deprovisioned from both locks
    current_bookings.clear()
    res3 = engine.sync_once(now_unix=t_start)
    assert res3["deprovisioned"] == 1
    assert len(clients_by_mac["AA:BB:CC:DD:EE:01"].pins) == 0
    assert len(clients_by_mac["AA:BB:CC:DD:EE:02"].pins) == 0
    assert st.get_reservation("501")["status"] == "cancelled"


def test_main_run_once_and_loop(mpy_env: MicroPythonEnvironment, tmp_path: Path) -> None:
    import main
    import snippen_api
    import store
    import sync_engine

    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "wifi_ssid": "SnippenWiFi",
                "wifi_password": "pw",
                "lock_id": "door1",
                "locks": [
                    {
                        "name": "Main",
                        "ble_mac": "AA:BB:CC:DD:EE:01",
                        "offline_key": "00" * 16,
                        "key_slot": 1,
                    }
                ],
                "ota_check_on_boot": False,
                "sync_interval_sec": 0,
            }
        ),
        encoding="utf-8",
    )
    mpy_env.mock_urequests.get_handler = lambda url, headers=None, **kw: MockResponse(
        200, json_data={"bookings": []}
    )

    mock_client = MockYaleClient("AA:BB:CC:DD:EE:01", "00" * 16)
    engine = sync_engine.SyncEngine(
        api_client=snippen_api.SnippenApiClient(),
        store=store.FirmwareStore(),
        locks_config=[
            {
                "name": "Main",
                "ble_mac": "AA:BB:CC:DD:EE:01",
                "offline_key": "00" * 16,
                "key_slot": 1,
            }
        ],
        lock_client_factory=lambda m, k, s: mock_client,
        lock_id="door1",
    )
    res = main.run_once({"wifi_ssid": "SnippenWiFi", "wifi_password": "pw"}, engine)
    assert res["ok"] is True
    assert res["status_pushed"] is True


def test_main_boot_button_irq_wakes_sleep_loop(mpy_env: MicroPythonEnvironment) -> None:
    import main
    from button import ButtonHandler

    main._boot_requested = False
    btn = ButtonHandler(pin_id=0, debounce_ms=1, on_press=main._on_boot_press)

    # Noise spike (pin stays high / released) must be ignored
    btn.pin.value(1)
    btn._on_irq()
    btn._scheduled_irq_dispatch()
    assert main._boot_requested is False

    # Real press (pin held low) triggers callback and wakes sleep loop
    btn.pin.value(0)
    btn._last_irq_ms = 0
    btn._on_irq()
    btn._scheduled_irq_dispatch()
    assert main._boot_requested is True
    assert main._sleep_feeding_wdt(10, None, btn) is True
    assert main._boot_requested is False


def test_parse_http_date_to_rtc_and_https_fallback(
    mpy_env: MicroPythonEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    import main

    assert main.parse_http_date_to_rtc("Sun, 27 Dec 2026 15:51:57 GMT") == (
        2026,
        12,
        27,
        0,
        15,
        51,
        57,
        0,
    )
    assert main.parse_http_date_to_rtc("invalid") is None

    rtc_calls: list[tuple] = []

    class FakeRTC:
        def datetime(self, val: tuple) -> None:
            rtc_calls.append(val)

    monkeypatch.setattr(main, "ntptime", None)
    monkeypatch.setattr(main.machine, "RTC", lambda: FakeRTC(), raising=False)
    monkeypatch.setattr(
        main.requests,
        "head",
        lambda url, headers=None, **kw: MockResponse(
            200, headers={"Date": "Sun, 27 Dec 2026 15:51:57 GMT"}
        ),
        raising=False,
    )

    assert main.sync_ntp("https://vestreholmensameie.no/") is True
    assert rtc_calls == [(2026, 12, 27, 0, 15, 51, 57, 0)]


def test_status_payload_includes_service_identity_and_generated_at(
    mpy_env: MicroPythonEnvironment, tmp_path: Path
) -> None:
    import snippen_api
    import store
    import sync_engine

    mpy_env.mock_urequests.get_handler = lambda url, headers=None, **kw: MockResponse(
        200, json_data={"bookings": []}
    )
    engine = sync_engine.SyncEngine(
        api_client=snippen_api.SnippenApiClient(),
        store=store.FirmwareStore(str(tmp_path / "r.json"), str(tmp_path / "s.json")),
        locks_config=[
            {
                "name": "Festsalen",
                "ble_mac": "98:1B:B5:0B:BB:35",
                "offline_key": "00" * 16,
                "key_slot": 4,
            }
        ],
        lock_client_factory=lambda m, k, s: MockYaleClient(m, k, s),
        lock_id="1",
        service_info={
            "id": "doorman-489d31d5ba94",
            "name": "Doorman ESP32 (doorman-489d31d5ba94)",
            "version": "0.27.5",
        },
    )
    res = engine.sync_once(now_unix=1798387200)
    assert res["status_pushed"] is True

    post_req = [r for r in mpy_env.mock_urequests.requests_log if r["method"] == "POST"][-1]
    body = post_req["json"] if post_req["json"] is not None else json.loads(post_req["data"])
    assert body["service_id"] == "doorman-489d31d5ba94"
    assert body["service"]["version"] == "0.27.5"
    assert body["generated_at"] == "2026-12-27T16:00:00Z"


def test_provisioned_on_locks_and_daily_retry_on_failure(
    mpy_env: MicroPythonEnvironment, tmp_path: Path
) -> None:
    import snippen_api
    import store
    import sync_engine

    t_start = sync_engine.parse_utc_iso("2026-12-27T16:30:00Z")
    t_end = sync_engine.parse_utc_iso("2026-12-27T18:00:00Z")
    assert t_start is not None and t_end is not None

    mpy_env.mock_urequests.get_handler = lambda url, headers=None, **kw: MockResponse(
        200,
        json_data={
            "bookings": [
                {
                    "id": "74",
                    "start_time": "2026-12-27T16:30:00Z",
                    "end_time": "2026-12-27T18:00:00Z",
                    "door_code": "347387",
                }
            ]
        },
    )

    fail_first = {"should_fail": True}

    class FlakyClient(MockYaleClient):
        def get_status(self) -> dict:
            if fail_first["should_fail"]:
                raise RuntimeError("BLE timeout")
            return super().get_status()

    client = FlakyClient("98:1B:B5:0B:BB:35", "00" * 16, 4)
    engine = sync_engine.SyncEngine(
        api_client=snippen_api.SnippenApiClient(),
        store=store.FirmwareStore(str(tmp_path / "r.json"), str(tmp_path / "s.json")),
        locks_config=[
            {
                "name": "Festsalen",
                "ble_mac": "98:1B:B5:0B:BB:35",
                "offline_key": "00" * 16,
                "key_slot": 4,
            }
        ],
        lock_client_factory=lambda m, k, s: client,
        lock_id="1",
        lead_time_min=60,
        rtc_sync_interval_sec=86400,
    )

    # Cycle 1: get_status fails -> error recorded, provisioned_on_locks populated
    res1 = engine.sync_once(now_unix=t_start - 1800)
    assert res1["ok"] is True
    assert res1["rtc_synced"] is False
    post1 = [r for r in mpy_env.mock_urequests.requests_log if r["method"] == "POST"][-1]
    body1 = post1["json"] if post1["json"] is not None else json.loads(post1["data"])
    assert len(body1["provisioned_on_locks"]) == 1
    assert body1["provisioned_on_locks"][0]["booking_id"] == "74"
    assert body1["provisioned_on_locks"][0]["pin"] == "347387"
    assert 3 <= body1["provisioned_on_locks"][0]["slot"] <= 9
    slot_str = str(body1["provisioned_on_locks"][0]["slot"])
    assert body1["locks"][0]["slots"][slot_str] == "74"
    assert "error" in body1["locks"][0]

    # Cycle 2 (30s later): retry cooldown (<60s) prevents immediate BLE poll
    res2 = engine.sync_once(now_unix=t_start - 1770)
    assert res2["rtc_synced"] is False

    # Cycle 3 (65s later): lock recovers -> status updated, then daily cooldown applies
    fail_first["should_fail"] = False
    res3 = engine.sync_once(now_unix=t_start - 1735)
    assert res3["rtc_synced"] is True
    post3 = [r for r in mpy_env.mock_urequests.requests_log if r["method"] == "POST"][-1]
    body3 = post3["json"] if post3["json"] is not None else json.loads(post3["data"])
    assert body3["locks"][0]["lock_status"] == "locked"
    assert body3["locks"][0]["battery"] == 95

    # Cycle 4 (120s later): already synced today -> no BLE poll
    res4 = engine.sync_once(now_unix=t_start - 1615)
    assert res4["rtc_synced"] is False
