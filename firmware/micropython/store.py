"""Atomic LittleFS JSON storage and SlotAllocator for ESP32 MicroPython (Issue #106).

Replaces SQLite with power-loss-resilient atomic JSON files (write to .tmp + os.rename).
"""

try:
    import ujson as json
except ImportError:
    import json

try:
    import uos as os
except ImportError:
    import os

try:
    import utime as time
except ImportError:
    import time

MICROPYTHON_EPOCH_OFFSET = 946684800
DEFAULT_GUEST_SLOT_MIN = 3
DEFAULT_GUEST_SLOT_MAX = 9


def _unix_now() -> int:
    now = int(time.time())
    if now < 1000000000:
        return now + MICROPYTHON_EPOCH_OFFSET
    return now


class NoSlotsAvailableError(Exception):
    """Raised when all guest keypad slots (9 down to 3) are occupied."""


class SlotAllocator:
    """Allocates guest keypad slots in descending order (9 -> 3), protecting slots 0-2."""

    def __init__(
        self,
        min_slot: int = DEFAULT_GUEST_SLOT_MIN,
        max_slot: int = DEFAULT_GUEST_SLOT_MAX,
    ) -> None:
        if min_slot < 3:
            raise ValueError("min_slot cannot be lower than 3 (slots 0-2 reserved for admin)")
        if max_slot > 9:
            raise ValueError("max_slot cannot exceed 9 (Yale Doorman capacity is 0-9)")
        if min_slot > max_slot:
            raise ValueError("min_slot cannot be greater than max_slot")
        self.min_slot = min_slot
        self.max_slot = max_slot
        self._allocated: dict[int, str] = {}

    def allocate(self, booking_id: str) -> int:
        if not booking_id:
            raise ValueError("booking_id must not be empty")
        for slot in range(self.max_slot, self.min_slot - 1, -1):
            if slot not in self._allocated:
                self._allocated[slot] = booking_id
                return slot
        raise NoSlotsAvailableError(
            f"No guest slots available in range {self.min_slot}-{self.max_slot}"
        )

    def release(self, slot: int) -> bool:
        if slot in self._allocated:
            del self._allocated[slot]
            return True
        return False

    def release_booking(self, booking_id: str) -> int | None:
        for slot, b_id in list(self._allocated.items()):
            if b_id == booking_id:
                del self._allocated[slot]
                return slot
        return None

    def reserve(self, slot: int, booking_id: str) -> None:
        if not (self.min_slot <= slot <= self.max_slot):
            raise ValueError(f"Slot {slot} outside guest range {self.min_slot}-{self.max_slot}")
        if not booking_id:
            raise ValueError("booking_id must not be empty")
        if slot in self._allocated and self._allocated[slot] != booking_id:
            raise ValueError(f"Slot {slot} already allocated to {self._allocated[slot]}")
        self._allocated[slot] = booking_id

    def is_available(self, slot: int) -> bool:
        return self.min_slot <= slot <= self.max_slot and slot not in self._allocated

    def available_slots(self) -> list[int]:
        return [
            slot
            for slot in range(self.max_slot, self.min_slot - 1, -1)
            if slot not in self._allocated
        ]

    def allocated_slots(self) -> dict[int, str]:
        return dict(self._allocated)


def atomic_write_json(path: str, data: dict) -> None:
    """Write JSON atomically via <path>.tmp + os.rename()."""
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w") as f:
        json.dump(data, f)
        if hasattr(f, "flush"):
            f.flush()
    try:
        os.rename(tmp_path, path)
    except OSError:
        try:
            os.remove(path)
        except OSError:
            pass
        os.rename(tmp_path, path)


def safe_read_json(path: str) -> dict:
    """Read JSON file safely, returning empty dict on missing or corrupt files."""
    tmp_path = f"{path}.tmp"
    try:
        os.remove(tmp_path)
    except OSError:
        pass
    try:
        with open(path, "r") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except OSError:
        pass
    except Exception as exc:  # noqa: BLE001
        print(f"[store] Warning: Corrupt JSON in {path}, resetting: {exc}")
    return {}


class FirmwareStore:
    """Persistent LittleFS JSON store for reservations and per-lock PIN slot allocations."""

    def __init__(
        self,
        reservations_path: str = "reservations.json",
        pin_slots_path: str = "pin_slots.json",
    ) -> None:
        self.reservations_path = reservations_path
        self.pin_slots_path = pin_slots_path
        self._reservations: dict[str, dict] = safe_read_json(reservations_path)
        self._pin_slots: dict[str, dict[str, str]] = safe_read_json(pin_slots_path)

    def _save_reservations(self) -> None:
        atomic_write_json(self.reservations_path, self._reservations)

    def _save_pin_slots(self) -> None:
        atomic_write_json(self.pin_slots_path, self._pin_slots)

    def get_reservation(self, booking_id: str) -> dict | None:
        rec = self._reservations.get(str(booking_id))
        return dict(rec) if rec is not None else None

    def list_reservations(self) -> list[dict]:
        return [dict(v) for v in self._reservations.values()]

    def upsert_reservation(self, record: dict) -> dict:
        b_id = str(record["booking_id"])
        now = _unix_now()
        existing = self._reservations.get(b_id)
        rec = dict(record)
        rec["booking_id"] = b_id
        if existing and "created_at" in existing:
            rec.setdefault("created_at", existing["created_at"])
        else:
            rec.setdefault("created_at", now)
        rec["modified_at"] = now
        self._reservations[b_id] = rec
        self._save_reservations()
        return dict(rec)

    def delete_reservation(self, booking_id: str) -> bool:
        b_id = str(booking_id)
        if b_id in self._reservations:
            del self._reservations[b_id]
            self._save_reservations()
            return True
        return False

    def cleanup_expired(self, now_unix: int | None = None, retention_sec: int = 86400) -> int:
        """Remove expired reservations older than retention_sec past valid_to."""
        now = now_unix if now_unix is not None else _unix_now()
        removed = 0
        for b_id, rec in list(self._reservations.items()):
            valid_to = rec.get("valid_to_ts", 0)
            status = rec.get("status", "")
            if (
                status in ("deprovisioned", "cancelled", "expired")
                and valid_to
                and (now - valid_to) >= retention_sec
            ):
                del self._reservations[b_id]
                removed += 1
        if removed:
            self._save_reservations()
        return removed

    def get_allocator(self, lock_addr: str) -> SlotAllocator:
        alloc = SlotAllocator()
        lock_map = self._pin_slots.get(lock_addr.upper(), {})
        for slot_str, b_id in lock_map.items():
            try:
                alloc.reserve(int(slot_str), str(b_id))
            except ValueError:
                pass
        return alloc

    def get_slot_for_booking(self, lock_addr: str, booking_id: str) -> int | None:
        lock_map = self._pin_slots.get(lock_addr.upper(), {})
        b_id = str(booking_id)
        for slot_str, mapped_id in lock_map.items():
            if mapped_id == b_id:
                return int(slot_str)
        return None

    def allocate_slot(self, lock_addr: str, booking_id: str) -> int:
        addr = lock_addr.upper()
        b_id = str(booking_id)
        existing = self.get_slot_for_booking(addr, b_id)
        if existing is not None:
            return existing
        alloc = self.get_allocator(addr)
        slot = alloc.allocate(b_id)
        lock_map = self._pin_slots.setdefault(addr, {})
        lock_map[str(slot)] = b_id
        self._save_pin_slots()
        return slot

    def release_slot(self, lock_addr: str, slot: int) -> bool:
        addr = lock_addr.upper()
        lock_map = self._pin_slots.get(addr, {})
        slot_key = str(slot)
        if slot_key in lock_map:
            del lock_map[slot_key]
            self._save_pin_slots()
            return True
        return False

    def release_booking_slot(self, lock_addr: str, booking_id: str) -> int | None:
        addr = lock_addr.upper()
        lock_map = self._pin_slots.get(addr, {})
        b_id = str(booking_id)
        for slot_key, mapped_id in list(lock_map.items()):
            if mapped_id == b_id:
                del lock_map[slot_key]
                self._save_pin_slots()
                return int(slot_key)
        return None
