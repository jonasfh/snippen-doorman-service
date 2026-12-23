"""Unit tests for firmware/micropython/store.py and SlotAllocator."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

FIRMWARE_DIR = Path(__file__).resolve().parent.parent / "firmware" / "micropython"
if str(FIRMWARE_DIR) not in sys.path:
    sys.path.insert(0, str(FIRMWARE_DIR))

import store


def test_slot_allocator_descending_and_protects_admin_slots() -> None:
    alloc = store.SlotAllocator()
    assert alloc.available_slots() == [9, 8, 7, 6, 5, 4, 3]

    s1 = alloc.allocate("b1")
    s2 = alloc.allocate("b2")
    assert s1 == 9
    assert s2 == 8
    assert alloc.release(9) is True
    assert alloc.allocate("b3") == 9

    for i in range(9, 3, -1):
        if alloc.is_available(i):
            alloc.allocate(f"fill-{i}")
    # Only slot 3 left
    assert alloc.allocate("last") == 3
    with pytest.raises(store.NoSlotsAvailableError):
        alloc.allocate("overflow")


def test_slot_allocator_rejects_admin_range() -> None:
    with pytest.raises(ValueError, match="lower than 3"):
        store.SlotAllocator(min_slot=2)
    with pytest.raises(ValueError, match="exceed 9"):
        store.SlotAllocator(max_slot=10)


def test_store_crud_and_persistence(tmp_path: Path) -> None:
    res_file = tmp_path / "reservations.json"
    slots_file = tmp_path / "pin_slots.json"
    st = store.FirmwareStore(str(res_file), str(slots_file))

    st.upsert_reservation({"booking_id": "101", "pin": "1234", "status": "provisioned"})
    rec = st.get_reservation("101")
    assert rec is not None
    assert rec["pin"] == "1234"
    assert "created_at" in rec
    assert "modified_at" in rec

    slot = st.allocate_slot("aa:bb:cc:dd:ee:ff", "101")
    assert slot == 9
    assert st.allocate_slot("AA:BB:CC:DD:EE:FF", "101") == 9  # idempotent

    # Reload from disk
    st2 = store.FirmwareStore(str(res_file), str(slots_file))
    assert st2.get_reservation("101")["pin"] == "1234"
    assert st2.get_slot_for_booking("AA:BB:CC:DD:EE:FF", "101") == 9

    assert st2.release_booking_slot("AA:BB:CC:DD:EE:FF", "101") == 9
    assert st2.delete_reservation("101") is True
    assert st2.get_reservation("101") is None


def test_store_corruption_and_interrupted_tmp_protection(tmp_path: Path) -> None:
    res_file = tmp_path / "reservations.json"
    tmp_file = tmp_path / "reservations.json.tmp"
    slots_file = tmp_path / "pin_slots.json"

    # Valid committed file + leftover partial .tmp from power loss
    res_file.write_text(json.dumps({"42": {"booking_id": "42", "pin": "9999"}}), encoding="utf-8")
    tmp_file.write_text("{corrupt_partial_write", encoding="utf-8")

    st = store.FirmwareStore(str(res_file), str(slots_file))
    assert not tmp_file.exists()
    assert st.get_reservation("42")["pin"] == "9999"

    # Corrupt main file recovers gracefully as empty
    res_file.write_text("{not valid json", encoding="utf-8")
    st_corrupt = store.FirmwareStore(str(res_file), str(slots_file))
    assert st_corrupt.list_reservations() == []


def test_cleanup_expired_reservations(tmp_path: Path) -> None:
    res_file = tmp_path / "reservations.json"
    slots_file = tmp_path / "pin_slots.json"
    st = store.FirmwareStore(str(res_file), str(slots_file))

    st.upsert_reservation({"booking_id": "old", "status": "deprovisioned", "valid_to_ts": 1000})
    st.upsert_reservation({"booking_id": "recent", "status": "deprovisioned", "valid_to_ts": 90000})
    st.upsert_reservation({"booking_id": "active", "status": "provisioned", "valid_to_ts": 1000})

    removed = st.cleanup_expired(now_unix=100000, retention_sec=86400)
    assert removed == 1
    assert st.get_reservation("old") is None
    assert st.get_reservation("recent") is not None
    assert st.get_reservation("active") is not None
