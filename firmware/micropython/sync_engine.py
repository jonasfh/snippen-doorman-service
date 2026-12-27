"""JIT PIN provisioning and reconciliation sync engine for ESP32 MicroPython (Issue #107)."""

try:
    import uos as os
except ImportError:
    import os

try:
    import utime as time
except ImportError:
    import time

try:
    from version import FIRMWARE_VERSION
except ImportError:
    FIRMWARE_VERSION = "0.27.5"

MICROPYTHON_EPOCH_OFFSET = 946684800


def unix_now() -> int:
    """Return current UTC Unix timestamp."""
    now = int(time.time())
    if now < 1000000000:
        return now + MICROPYTHON_EPOCH_OFFSET
    return now


def _days_from_civil(y: int, m: int, d: int) -> int:
    """Convert proleptic Gregorian date to days since 1970-01-01."""
    y -= 1 if m <= 2 else 0
    era = (y if y >= 0 else y - 399) // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _civil_from_days(z: int) -> tuple[int, int, int]:
    """Convert days since 1970-01-01 to (year, month, day)."""
    z += 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + (3 if mp < 10 else -9)
    y += 1 if m <= 2 else 0
    return y, m, d


def parse_utc_iso(ts_str: str) -> int | None:
    """Parse ISO-8601 UTC timestamp (e.g. '2026-11-14T09:00:00Z') to Unix seconds."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1]
    elif "+" in s:
        s = s.split("+", 1)[0]
    try:
        date_part, time_part = s.split("T", 1)
        y_s, m_s, d_s = date_part.split("-", 2)
        hh_s, mm_s, ss_s = time_part.split(":", 2)
        ss_int = int(float(ss_s))
        days = _days_from_civil(int(y_s), int(m_s), int(d_s))
        return days * 86400 + int(hh_s) * 3600 + int(mm_s) * 60 + ss_int
    except Exception:  # noqa: BLE001
        return None


def format_utc_iso(unix_ts: int) -> str:
    """Format Unix timestamp as ISO-8601 UTC string."""
    days = unix_ts // 86400
    rem = unix_ts % 86400
    hh = rem // 3600
    mm = (rem % 3600) // 60
    ss = rem % 60
    y, m, d = _civil_from_days(days)
    return f"{y:04d}-{m:02d}-{d:02d}T{hh:02d}:{mm:02d}:{ss:02d}Z"


def generate_pin(length: int = 6) -> str:
    """Generate a random numeric PIN avoiding trivial all-same-digit codes."""
    while True:
        raw = os.urandom(length)
        digits = "".join(str(b % 10) for b in raw)
        if len(set(digits)) > 1:
            return digits


class SyncEngine:
    """Coordinates WordPress bookings, LittleFS store, and Yale BLE locks."""

    def __init__(
        self,
        api_client: object,
        store: object,
        locks_config: list[dict],
        lock_client_factory: object,
        lock_id: str = "",
        lead_time_min: int = 60,
        rtc_sync_interval_sec: int = 86400,
        service_info: dict | None = None,
    ) -> None:
        self.api = api_client
        self.store = store
        self.locks_config = locks_config
        self.lock_client_factory = lock_client_factory
        self.lock_id = lock_id
        self.lead_time_sec = int(lead_time_min) * 60
        self.rtc_sync_interval_sec = int(rtc_sync_interval_sec)
        self.service_info = service_info or {
            "id": "doorman-esp32",
            "name": "Doorman ESP32",
            "version": FIRMWARE_VERSION,
        }
        self._last_rtc_sync_ts = 0
        self._last_lock_sync_ts: dict[str, int] = {}
        self._last_lock_attempt_ts: dict[str, int] = {}
        self._lock_telemetry_by_mac: dict[str, dict] = {}
        self.last_lock_telemetry: list[dict] = []

    def _get_clients(self) -> list[tuple[dict, object]]:
        clients = []
        for lock_cfg in self.locks_config:
            mac = lock_cfg.get("ble_mac", "")
            key = lock_cfg.get("offline_key", "")
            slot = int(lock_cfg.get("key_slot", 1))
            if mac and key:
                clients.append((lock_cfg, self.lock_client_factory(mac, key, slot)))
        return clients

    def _deprovision_from_all_locks(
        self, clients: list[tuple[dict, object]], booking_id: str
    ) -> bool:
        all_ok = True
        for lock_cfg, client in clients:
            mac = lock_cfg["ble_mac"].upper()
            slot = self.store.get_slot_for_booking(mac, booking_id)
            if slot is None:
                continue
            try:
                client.delete_pin(slot)
                self.store.release_slot(mac, slot)
            except Exception as exc:  # noqa: BLE001
                print(f"[sync] Failed to delete PIN slot {slot} on {mac}: {exc}")
                all_ok = False
        return all_ok

    def _provision_to_all_locks(
        self,
        clients: list[tuple[dict, object]],
        booking_id: str,
        pin: str,
        valid_from_ts: int,
        valid_to_ts: int,
    ) -> bool:
        all_ok = True
        for lock_cfg, client in clients:
            mac = lock_cfg["ble_mac"].upper()
            try:
                slot = self.store.allocate_slot(mac, booking_id)
                client.add_pin(pin, slot, valid_from=valid_from_ts, valid_to=valid_to_ts)
            except Exception as exc:  # noqa: BLE001
                print(f"[sync] Failed to provision PIN for {booking_id} on {mac}: {exc}")
                all_ok = False
        return all_ok

    def sync_once(self, now_unix: int | None = None) -> dict:
        """Execute one full poll + reconcile + provision + telemetry + status push cycle."""
        now = now_unix if now_unix is not None else unix_now()
        result = {
            "ok": False,
            "fetched": 0,
            "provisioned": 0,
            "deprovisioned": 0,
            "rtc_synced": False,
            "status_pushed": False,
        }

        bookings = self.api.fetch_bookings(lock_id=self.lock_id or None)
        if bookings is None:
            return result

        result["fetched"] = len(bookings)
        clients = self._get_clients()
        active_ids: set[str] = set()

        try:
            for item in bookings:
                b_id = str(item.get("id", ""))
                start_ts = parse_utc_iso(item.get("start_time") or item.get("start_from") or "")
                end_ts = parse_utc_iso(item.get("end_time") or item.get("end_to") or "")
                if not b_id or start_ts is None or end_ts is None:
                    continue

                active_ids.add(b_id)
                existing = self.store.get_reservation(b_id)
                pin = item.get("door_code")
                if not pin:
                    pin = existing.get("pin") if existing else None
                if not pin:
                    pin = generate_pin(6)
                    self.api.update_booking_code(b_id, pin)
                pin = str(pin)

                should_be_active = (start_ts - self.lead_time_sec) <= now < end_ts
                is_expired = now >= end_ts

                if is_expired:
                    if (
                        existing
                        and existing.get("status") == "provisioned"
                        and self._deprovision_from_all_locks(clients, b_id)
                    ):
                        result["deprovisioned"] += 1
                    self.store.upsert_reservation(
                        {
                            "booking_id": b_id,
                            "pin": pin,
                            "valid_from_ts": start_ts,
                            "valid_to_ts": end_ts,
                            "status": "deprovisioned",
                        }
                    )
                elif should_be_active:
                    already_ok = (
                        existing is not None
                        and existing.get("status") == "provisioned"
                        and existing.get("pin") == pin
                        and existing.get("valid_from_ts") == start_ts
                        and existing.get("valid_to_ts") == end_ts
                    )
                    if not already_ok:
                        if self._provision_to_all_locks(clients, b_id, pin, start_ts, end_ts):
                            result["provisioned"] += 1
                            status = "provisioned"
                        else:
                            status = "failed"
                        self.store.upsert_reservation(
                            {
                                "booking_id": b_id,
                                "pin": pin,
                                "valid_from_ts": start_ts,
                                "valid_to_ts": end_ts,
                                "status": status,
                            }
                        )
                else:
                    self.store.upsert_reservation(
                        {
                            "booking_id": b_id,
                            "pin": pin,
                            "valid_from_ts": start_ts,
                            "valid_to_ts": end_ts,
                            "status": "pending",
                        }
                    )

            # Cancel / deprovision any stored provisioned reservation missing from active bookings
            for rec in self.store.list_reservations():
                b_id = rec["booking_id"]
                if b_id not in active_ids and rec.get("status") == "provisioned":
                    if self._deprovision_from_all_locks(clients, b_id):
                        result["deprovisioned"] += 1
                    rec["status"] = "cancelled"
                    self.store.upsert_reservation(rec)

            # Daily RTC heartbeat & battery telemetry (with 60s retry only if a lock lacks valid status)
            for lock_cfg, client in clients:
                mac = lock_cfg["ble_mac"].upper()
                last_ok = self._last_lock_sync_ts.get(mac)
                last_try = self._last_lock_attempt_ts.get(mac, 0)
                needs_daily = last_ok is None or (now - last_ok) >= self.rtc_sync_interval_sec
                retry_due = last_ok is not None or (now - last_try) >= 60
                if needs_daily and retry_due:
                    self._last_lock_attempt_ts[mac] = now
                    entry = {
                        "name": lock_cfg.get("name", mac),
                        "address": mac,
                        "key_slot": int(lock_cfg.get("key_slot", 1)),
                        "lock_id": self.lock_id or "1",
                    }
                    try:
                        client.set_rtc(now)
                        st = client.get_status()
                        entry["lock_status"] = st.get("lock_status", "unknown")
                        entry["door_status"] = st.get("door_status", "unknown")
                        entry["battery"] = st.get("battery")
                        entry["voltage"] = st.get("voltage")
                        self._lock_telemetry_by_mac[mac] = entry
                        self._last_lock_sync_ts[mac] = now
                        self._last_rtc_sync_ts = now
                        result["rtc_synced"] = True
                    except Exception as exc:  # noqa: BLE001
                        if mac not in self._lock_telemetry_by_mac:
                            entry["error"] = str(exc)
                            self._lock_telemetry_by_mac[mac] = entry
                        else:
                            print(f"[sync] Telemetry poll failed for {mac}: {exc}")

            self.last_lock_telemetry = [
                self._lock_telemetry_by_mac[lock_cfg["ble_mac"].upper()]
                for lock_cfg, _ in clients
                if lock_cfg["ble_mac"].upper() in self._lock_telemetry_by_mac
            ]

            # Push status snapshot to WordPress
            reservations_payload = []
            provisioned_on_locks = []
            slots_by_mac: dict[str, dict[str, str | None]] = {}
            for lock_cfg in self.locks_config:
                mac = lock_cfg.get("ble_mac", "").upper()
                slots_by_mac[mac] = {str(s): None for s in range(3, 10)}

            for rec in self.store.list_reservations():
                b_id = rec["booking_id"]
                v_from = format_utc_iso(rec["valid_from_ts"]) if rec.get("valid_from_ts") else None
                v_to = format_utc_iso(rec["valid_to_ts"]) if rec.get("valid_to_ts") else None
                reservations_payload.append(
                    {
                        "booking_id": b_id,
                        "pin": rec.get("pin"),
                        "status": rec.get("status"),
                        "valid_from": v_from,
                        "valid_to": v_to,
                    }
                )
                if rec.get("status") == "provisioned":
                    for lock_cfg in self.locks_config:
                        mac = lock_cfg.get("ble_mac", "").upper()
                        slot = self.store.get_slot_for_booking(mac, b_id)
                        if slot is None:
                            continue
                        if mac in slots_by_mac and 3 <= int(slot) <= 9:
                            slots_by_mac[mac][str(slot)] = b_id
                        provisioned_on_locks.append(
                            {
                                "booking_id": b_id,
                                "lock_id": self.lock_id or "1",
                                "lock_name": lock_cfg.get("name", mac),
                                "lock_address": mac,
                                "slot": slot,
                                "pin": rec.get("pin"),
                                "valid_from": v_from,
                                "valid_to": v_to,
                                "status": "provisioned",
                                "modified_at": format_utc_iso(rec.get("modified_at") or now),
                            }
                        )

            locks_payload = []
            for entry in self.last_lock_telemetry:
                item = dict(entry)
                mac = str(item.get("address", "")).upper()
                item["slots"] = slots_by_mac.get(mac, {})
                locks_payload.append(item)

            iso_now = format_utc_iso(now)
            status_payload = {
                "service_id": self.service_info.get("id", "doorman-esp32"),
                "service": dict(self.service_info),
                "generated_at": iso_now,
                "lock_id": self.lock_id,
                "timestamp": iso_now,
                "locks": locks_payload,
                "reservations_in_db": reservations_payload,
                "provisioned_on_locks": provisioned_on_locks,
            }
            result["status_pushed"] = self.api.push_door_status(status_payload)
            self.store.cleanup_expired(now_unix=now)
            result["ok"] = True
        finally:
            for _, client in clients:
                try:
                    client.disconnect()
                except Exception:  # noqa: BLE001, S110
                    pass

        return result
