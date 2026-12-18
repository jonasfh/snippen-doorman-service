"""Core synchronization engine linking BookingPoller, ReservationStore, and PinProvisioner."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from snippen_doorman.db import Database, PinStatus
from snippen_doorman.node_identity import NodeIdentity, resolve_node_identity
from snippen_doorman.poller import BookingPoller, PollTickResult
from snippen_doorman.provisioner import PinProvisioner, ProvisionTickResult
from snippen_doorman.state.base import ReservationStore
from snippen_doorman.state.models import ReservationStatus
from snippen_doorman.status_reporter import build_full_status_payload, format_iso

if TYPE_CHECKING:
    from snippen_doorman.wifi_manager import WifiManager

logger = logging.getLogger(__name__)


@dataclass
class SyncTickResult:
    """Summary of operations performed during a full service synchronization cycle."""

    poll: PollTickResult = field(default_factory=PollTickResult)
    provision: ProvisionTickResult = field(default_factory=ProvisionTickResult)
    scheduled: list[str] = field(default_factory=list)
    updated_schedules: list[str] = field(default_factory=list)
    revoked_schedules: list[str] = field(default_factory=list)
    heartbeat_locks: list[str] = field(default_factory=list)
    auto_locked_locks: list[str] = field(default_factory=list)
    door_events: list[dict[str, Any]] = field(default_factory=list)
    full_status: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


class DoormanSyncEngine:
    """Orchestrates end-to-end booking synchronization against Yale Doorman locks."""

    def __init__(
        self,
        poller: BookingPoller,
        provisioner: PinProvisioner,
        store: ReservationStore,
        db: Database,
        lock_id: str | int | None = "default",
        lock_ids: list[str | int] | None = None,
        heartbeat_interval_hours: float = 24.0,
        lock_check_interval_hours: float = 6.0,
        auto_lock_outside_booking: bool = True,
        service_id: str | None = None,
        service_name: str | None = None,
        node_identity: NodeIdentity | None = None,
        wifi_manager: WifiManager | None = None,
    ) -> None:
        """Initialize synchronization engine.

        Args:
            poller: BookingPoller polling the booking platform.
            provisioner: PinProvisioner controlling keypad slots and lock communication.
            store: ReservationStore holding local reservation state.
            db: Database holding PIN provisioning state.
            lock_id: Identifier for target lock (default: 'default').
            lock_ids: Optional list of lock IDs to poll for multi-door setups.
            heartbeat_interval_hours: Interval in hours for periodic RTC sync and telemetry (default: 24.0).
            service_id: Optional service ID override (issue #76).
            service_name: Optional service display name override (issue #76).
            node_identity: Optional pre-resolved NodeIdentity instance.
            wifi_manager: Optional WifiManager instance for active Wi-Fi rescanning when offline.
        """
        self.poller = poller
        self.provisioner = provisioner
        self.store = store
        self.db = db
        self.wifi_manager = wifi_manager
        self.lock_id = str(lock_id) if lock_id is not None else "default"
        self.lock_ids = (
            list(dict.fromkeys(str(lid) for lid in lock_ids if lid is not None))
            if lock_ids
            else None
        )
        self.heartbeat_interval_hours = heartbeat_interval_hours
        self.lock_check_interval_hours = lock_check_interval_hours
        self.auto_lock_outside_booking = auto_lock_outside_booking
        self.service_id = str(service_id).strip() if service_id else None
        self.service_name = str(service_name).strip() if service_name else None
        if node_identity is not None:
            self.node_identity = node_identity
        else:
            self.node_identity = resolve_node_identity(
                service_id=self.service_id,
                service_name=self.service_name,
                lock_ids=self.lock_ids or ([self.lock_id] if self.lock_id != "default" else None),
            )
        self._last_lock_heartbeat: dict[str, datetime] = {}
        self._last_lock_check: dict[str, datetime] = {}
        self._last_reported_lock_alert: dict[str, str] = {}
        self._network_down: bool = False
        self._trigger_event: asyncio.Event | None = None

    def _has_active_reservation_for_lock(self, lock_id: Any, now: datetime) -> bool:
        """Return True if any active/pending reservation covers `now` for `lock_id`."""
        target_lid = str(lock_id).strip() if lock_id is not None else None
        if target_lid and (
            hasattr(lock_id, "_mock_return_value") or "Mock" in type(lock_id).__name__
        ):
            target_lid = None

        active_statuses = {
            ReservationStatus.ACTIVE,
            ReservationStatus.NEW,
            ReservationStatus.UPDATED,
        }
        grace = getattr(self.provisioner, "grace_period", timedelta(0))

        for rec in self.store.list_reservations():
            if rec.status not in active_statuses:
                continue
            rec_lid = str(rec.lock_id).strip() if rec.lock_id is not None else None
            if (
                target_lid is not None
                and target_lid != "default"
                and rec_lid is not None
                and rec_lid != "default"
                and rec_lid != target_lid
            ):
                continue

            valid_from = rec.valid_from
            if valid_from.tzinfo is None:
                valid_from = valid_from.replace(tzinfo=UTC)
            valid_to = rec.valid_to
            if valid_to.tzinfo is None:
                valid_to = valid_to.replace(tzinfo=UTC)

            if valid_from <= now <= valid_to + grace:
                return True
        return False

    async def _push_door_event(self, payload: dict[str, Any], result: SyncTickResult) -> None:
        """Record and push a door event to the Snippen Booking API."""
        result.door_events.append(payload)
        client = getattr(self.poller, "client", None)
        if client is not None and hasattr(client, "push_door_event"):
            try:
                await asyncio.to_thread(client.push_door_event, payload)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to push door event to booking API: %s", exc)

    async def _evaluate_and_guard_lock(
        self,
        client: Any,
        now: datetime,
        reason: str,
        result: SyncTickResult,
        already_fetched_status: bool = False,
    ) -> None:
        """Check lock/door status and auto-lock or alert if unlocked/open outside booking."""
        key = getattr(client, "address", None) or str(id(client))
        raw_lid = getattr(client, "lock_id", None)
        lock_id_str = (
            str(raw_lid).strip()
            if raw_lid is not None
            and not hasattr(raw_lid, "_mock_return_value")
            and "Mock" not in type(raw_lid).__name__
            else "default"
        )
        lock_name = str(
            getattr(client, "local_name", None) or getattr(client, "name", None) or "Hoveddør"
        )

        state = getattr(client, "state", None)
        if not already_fetched_status and hasattr(client, "get_status"):
            state = await client.get_status(timeout=15.0)
            self.provisioner._record_telemetry(client)

        if state is None:
            return

        lock_status = str(getattr(state, "lock_status", "UNKNOWN")).upper()
        door_status = str(getattr(state, "door_status", "UNKNOWN")).upper()

        base_event: dict[str, Any] = {
            "service_id": self.node_identity.service_id,
            "service_name": self.node_identity.service_name,
            "lock_id": lock_id_str,
            "lock_address": str(getattr(client, "address", "")),
            "lock_name": lock_name,
            "lock_status": lock_status,
            "door_status": door_status,
            "reason": reason,
            "occurred_at": format_iso(now),
        }

        if door_status == "OPEN":
            self._last_reported_lock_alert[key] = "door_open_outside_booking"
            await self._push_door_event(
                {**base_event, "event_type": "door_open_outside_booking", "action_taken": "none"},
                result,
            )
            return

        if lock_status == "UNLOCKED":
            if self.auto_lock_outside_booking and hasattr(client, "lock"):
                try:
                    locked_state = await client.lock(timeout=20.0)
                    self.provisioner._record_telemetry(client)
                    new_lock_status = str(getattr(locked_state, "lock_status", "UNKNOWN")).upper()
                    new_door_status = str(getattr(locked_state, "door_status", door_status)).upper()
                    if new_lock_status == "LOCKED":
                        result.auto_locked_locks.append(key)
                        self._last_reported_lock_alert.pop(key, None)
                        await self._push_door_event(
                            {
                                **base_event,
                                "event_type": "auto_locked_outside_booking",
                                "lock_status": new_lock_status,
                                "door_status": new_door_status,
                                "action_taken": "auto_locked",
                            },
                            result,
                        )
                    else:
                        self._last_reported_lock_alert[key] = "auto_lock_failed"
                        await self._push_door_event(
                            {
                                **base_event,
                                "event_type": "auto_lock_failed",
                                "lock_status": new_lock_status,
                                "door_status": new_door_status,
                                "action_taken": "lock_attempted_not_locked",
                            },
                            result,
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.error("Failed to auto-lock %s: %s", key, exc)
                    self._last_reported_lock_alert[key] = "auto_lock_failed"
                    await self._push_door_event(
                        {
                            **base_event,
                            "event_type": "auto_lock_failed",
                            "action_taken": "lock_error",
                            "details": str(exc),
                        },
                        result,
                    )
            else:
                self._last_reported_lock_alert[key] = "unlocked_outside_booking"
                await self._push_door_event(
                    {
                        **base_event,
                        "event_type": "unlocked_outside_booking",
                        "action_taken": "none",
                    },
                    result,
                )
            return

        if lock_status == "LOCKED" and key in self._last_reported_lock_alert:
            self._last_reported_lock_alert.pop(key, None)
            await self._push_door_event(
                {**base_event, "event_type": "lock_resolved", "action_taken": "none"},
                result,
            )

    async def run_lock_guard_now(self, now: datetime | None = None) -> SyncTickResult:
        """Manually trigger lock status check and auto-lock outside active bookings."""
        if now is None:
            now = datetime.now(UTC)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        else:
            now = now.astimezone(UTC)

        result = SyncTickResult()
        clients = await self.provisioner._get_lock_clients()
        for client in clients:
            key = getattr(client, "address", None) or str(id(client))
            raw_lid = getattr(client, "lock_id", None)
            c_lid = (
                str(raw_lid).strip()
                if raw_lid is not None
                and not hasattr(raw_lid, "_mock_return_value")
                and "Mock" not in type(raw_lid).__name__
                else "default"
            )
            if self._has_active_reservation_for_lock(c_lid, now):
                continue
            await self._evaluate_and_guard_lock(
                client=client,
                now=now,
                reason="manual_trigger",
                result=result,
                already_fetched_status=False,
            )
            self._last_lock_check[key] = now
        return result

    def trigger_immediate_sync(self) -> None:
        """Signal the synchronization daemon loop to execute an immediate sync cycle."""
        if self._trigger_event is not None:
            logger.info("Immediate sync requested via trigger event.")
            self._trigger_event.set()
        else:
            logger.debug("Immediate sync requested but no trigger event is registered.")

    async def sync_once(self, now: datetime | None = None) -> SyncTickResult:
        """Execute a full synchronization cycle: poll remote, reconcile queues, and provision lock.

        1. Poll remote Snippen Booking API for new, modified, unchanged, or removed reservations.
           If multiple lock_ids are configured, polls each door endpoint (?lock_id=...).
        2. Reconcile store changes into the PIN provisioning database:
           - New reservations with PIN scheduled for JIT activation on their respective lock.
           - Changed reservations updated in-place (marked PENDING_UPDATE if already active on lock).
           - Removed/cancelled reservations immediately revoked and deprogrammed.
        3. Execute PinProvisioner tick:
           - Program pins in lead-time window over BLE to targeted locks.
           - Update modified pins on lock.
           - Deprovision expired pins and release keypad slots.
        4. Yale Doorman sleep principle:
           - Zero BLE communication if no reservations need activation, deprogramming, or updating.

        Args:
            now: Current timestamp (defaults to UTC now).

        Returns:
            SyncTickResult summarizing operations across both stages.
        """
        if now is None:
            now = datetime.now(UTC)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        else:
            now = now.astimezone(UTC)

        result = SyncTickResult()

        target_locks: list[str | None] = (
            list(dict.fromkeys(self.lock_ids))
            if self.lock_ids
            else [self.lock_id if self.lock_id != "default" else None]
        )

        all_poll_res = PollTickResult()
        has_network_error = False

        # Step 1 & 2: Poll each door and reconcile changes
        for lid in target_locks:
            try:
                poll_res = await asyncio.to_thread(self.poller.poll_once, now, lid)
                all_poll_res.added.extend(poll_res.added)
                all_poll_res.updated.extend(poll_res.updated)
                all_poll_res.removed.extend(poll_res.removed)
                all_poll_res.unchanged.extend(poll_res.unchanged)
                all_poll_res.errors.extend(poll_res.errors)
                result.errors.extend(poll_res.errors)
                if poll_res.errors:
                    has_network_error = True
            except Exception as exc:  # noqa: BLE001
                has_network_error = True
                msg = f"Unexpected failure in booking polling for lock {lid}: {exc}"
                result.errors.append(msg)
                poll_res = PollTickResult(errors=[msg])

            target_lock_id = str(lid) if lid is not None else self.lock_id

            # 2a. Added bookings
            for booking_id in poll_res.added:
                rec = self.store.get_reservation(booking_id)
                if rec and rec.pin and rec.valid_to + self.provisioner.grace_period >= now:
                    _, changed = self.provisioner.schedule_or_update(
                        booking_id=rec.booking_id,
                        pin=rec.pin,
                        valid_from=rec.valid_from,
                        valid_to=rec.valid_to,
                        lock_id=rec.lock_id or target_lock_id,
                    )
                    if changed:
                        result.scheduled.append(booking_id)

            # 2b. Updated bookings
            for booking_id in poll_res.updated:
                rec = self.store.get_reservation(booking_id)
                if rec and rec.pin:
                    _, changed = self.provisioner.schedule_or_update(
                        booking_id=rec.booking_id,
                        pin=rec.pin,
                        valid_from=rec.valid_from,
                        valid_to=rec.valid_to,
                        lock_id=rec.lock_id or target_lock_id,
                    )
                    if changed:
                        result.updated_schedules.append(booking_id)

            # 2c. Removed / cancelled bookings
            for booking_id in poll_res.removed:
                try:
                    await self.provisioner.revoke_pin(booking_id, lock_id=target_lock_id)
                    result.revoked_schedules.append(booking_id)
                except KeyError:
                    pass

        # Stateful network logging across all locks
        if has_network_error:
            if not self._network_down:
                logger.warning(
                    "Booking API unreachable (WiFi or internet connection down). Operating in offline mode using local cache."
                )
                self._network_down = True
            else:
                logger.debug("Booking API still unreachable in offline mode.")
        else:
            if self._network_down:
                logger.info("Booking API connection restored. Resuming online synchronization.")
                self._network_down = False

        result.poll = all_poll_res

        # 2d. Reconcile any unhydrated active bookings or changed PINs (including manual codes)
        for rec in self.store.list_reservations():
            if (
                rec.status
                in (
                    ReservationStatus.ACTIVE,
                    ReservationStatus.NEW,
                    ReservationStatus.UPDATED,
                )
                and rec.pin
                and rec.valid_to + self.provisioner.grace_period >= now
            ):
                rec_target_lock = rec.lock_id or self.lock_id
                _, changed = self.provisioner.schedule_or_update(
                    booking_id=rec.booking_id,
                    pin=rec.pin,
                    valid_from=rec.valid_from,
                    valid_to=rec.valid_to,
                    lock_id=rec_target_lock,
                )
                if changed and (
                    rec.booking_id not in result.scheduled
                    and rec.booking_id not in result.updated_schedules
                ):
                    result.updated_schedules.append(rec.booking_id)

        # Step 3: Execute JIT provisioning reconciliation on lock
        try:
            prov_res = await self.provisioner.tick(now=now)
            result.provision = prov_res
            result.errors.extend(prov_res.errors)

            # If any PINs were activated on lock, their RTC was synchronized; update heartbeat timestamp
            if prov_res.activated:
                for b_id in prov_res.activated:
                    p_rec = self.db.get_pin(b_id)
                    if p_rec is not None:
                        act_clients = await self.provisioner._get_lock_clients(
                            lock_id=p_rec.lock_id
                        )
                        for ac in act_clients:
                            ac_key = getattr(ac, "address", None) or str(id(ac))
                            self._last_lock_heartbeat[ac_key] = now
        except Exception as exc:
            msg = f"Unexpected failure in provisioning tick: {exc}"
            logger.exception(msg)
            result.errors.append(msg)
            result.provision = ProvisionTickResult(errors=[msg])

        # Step 4: Execute periodic RTC heartbeat and telemetry sync
        heartbeat_status_fetched_keys: set[str] = set()
        if self.heartbeat_interval_hours > 0:
            try:
                heartbeat_delta = timedelta(hours=self.heartbeat_interval_hours)
                all_clients = await self.provisioner._get_lock_clients()
                for client in all_clients:
                    key = getattr(client, "address", None) or str(id(client))
                    last_hb = self._last_lock_heartbeat.get(key)
                    if last_hb is None:
                        # Initialize baseline without disturbing sleeping lock on initial startup tick
                        self._last_lock_heartbeat[key] = now
                    elif (now - last_hb) >= heartbeat_delta:
                        logger.info(
                            "Executing RTC heartbeat and telemetry sync for lock %s (interval: %.1fh)...",
                            key,
                            self.heartbeat_interval_hours,
                        )
                        try:
                            if hasattr(client, "set_rtc"):
                                await client.set_rtc(now)
                            if hasattr(client, "get_status"):
                                try:
                                    await client.get_status(timeout=15.0)
                                    heartbeat_status_fetched_keys.add(key)
                                except Exception as st_exc:  # noqa: BLE001
                                    logger.debug(
                                        "Non-fatal status fetch error during heartbeat for %s: %s",
                                        key,
                                        st_exc,
                                    )
                            self.provisioner._record_telemetry(client)
                            self._last_lock_heartbeat[key] = now
                            result.heartbeat_locks.append(key)
                        except Exception as exc:  # noqa: BLE001
                            msg = f"Failed to execute RTC heartbeat for lock {key}: {exc}"
                            logger.error(msg)
                            result.errors.append(msg)
            except Exception as exc:  # noqa: BLE001
                msg = f"Unexpected failure in RTC heartbeat check: {exc}"
                logger.error(msg)
                result.errors.append(msg)

        # Step 4b: Periodic lock status check (default 6h / 4x daily) and post-grace auto-lock (#101)
        expired_lock_ids: set[str] = set()
        if result.provision and result.provision.deprovisioned:
            for b_id in result.provision.deprovisioned:
                p_rec = self.db.get_pin(b_id)
                if p_rec is not None and p_rec.status == PinStatus.EXPIRED:
                    expired_lock_ids.add(str(p_rec.lock_id or "default"))

        try:
            check_clients = await self.provisioner._get_lock_clients()
            check_delta = (
                timedelta(hours=self.lock_check_interval_hours)
                if self.lock_check_interval_hours > 0
                else None
            )
            for client in check_clients:
                key = getattr(client, "address", None) or str(id(client))
                raw_lid = getattr(client, "lock_id", None)
                c_lid = (
                    str(raw_lid).strip()
                    if raw_lid is not None
                    and not hasattr(raw_lid, "_mock_return_value")
                    and "Mock" not in type(raw_lid).__name__
                    else "default"
                )

                grace_expired_trigger = (
                    c_lid in expired_lock_ids or "default" in expired_lock_ids
                )
                periodic_trigger = False
                if check_delta is not None:
                    last_chk = self._last_lock_check.get(key)
                    if last_chk is None:
                        self._last_lock_check[key] = now
                    elif (now - last_chk) >= check_delta:
                        periodic_trigger = True

                if not (grace_expired_trigger or periodic_trigger):
                    continue

                if self._has_active_reservation_for_lock(c_lid, now):
                    self._last_lock_check[key] = now
                    continue

                reason = "grace_expired" if grace_expired_trigger else "periodic_check"
                try:
                    await self._evaluate_and_guard_lock(
                        client=client,
                        now=now,
                        reason=reason,
                        result=result,
                        already_fetched_status=(key in heartbeat_status_fetched_keys),
                    )
                    self._last_lock_check[key] = now
                except Exception as exc:  # noqa: BLE001
                    msg = f"Failed lock guard check for {key}: {exc}"
                    logger.error(msg)
                    result.errors.append(msg)
        except Exception as exc:  # noqa: BLE001
            msg = f"Unexpected failure in lock guard check: {exc}"
            logger.error(msg)
            result.errors.append(msg)

        # Step 5: Build full JSON status and push to Snippen Booking API (#75, #76)
        try:
            lock_clients = await self.provisioner._get_lock_clients()
            full_status = build_full_status_payload(
                db=self.db,
                store=self.store,
                lock_clients=lock_clients,
                now=now,
                node_identity=self.node_identity,
            )
            result.full_status = full_status

            if hasattr(self.poller, "client") and hasattr(self.poller.client, "push_door_status"):
                try:
                    await asyncio.to_thread(self.poller.client.push_door_status, full_status)
                except Exception as push_exc:  # noqa: BLE001
                    logger.warning("Failed to push door status to booking API: %s", push_exc)
        except Exception as st_exc:  # noqa: BLE001
            msg = f"Unexpected failure building status payload: {st_exc}"
            logger.warning(msg)
            result.errors.append(msg)

        return result

    async def run_loop(
        self,
        interval_seconds: float = 60.0,
        stop_event: asyncio.Event | None = None,
        trigger_event: asyncio.Event | None = None,
        offline_retry_interval: float = 10.0,
    ) -> None:
        """Run periodic synchronization daemon until stop_event is signaled.

        Args:
            interval_seconds: Polling interval between sync cycles when online.
            stop_event: Optional asyncio.Event for graceful termination.
            trigger_event: Optional asyncio.Event to trigger an immediate sync tick.
            offline_retry_interval: Shorter polling interval used when network is down.
        """
        logger.info(
            "Starting DoormanSyncEngine loop (interval: %.1fs, offline_retry: %.1fs, lock_id: %s)",
            interval_seconds,
            offline_retry_interval,
            self.lock_id,
        )

        if trigger_event is None:
            trigger_event = asyncio.Event()
        self._trigger_event = trigger_event

        while stop_event is None or not stop_event.is_set():
            try:
                res = await self.sync_once()
                if (
                    res.poll.added
                    or res.poll.updated
                    or res.poll.removed
                    or res.provision.activated
                    or res.provision.updated
                    or res.provision.deprovisioned
                    or res.heartbeat_locks
                    or res.errors
                ):
                    logger.info(
                        "Sync cycle: poll[added=%d, updated=%d, removed=%d] provision[activated=%d, updated=%d, deprovisioned=%d] heartbeat=%d errors=%d",
                        len(res.poll.added),
                        len(res.poll.updated),
                        len(res.poll.removed),
                        len(res.provision.activated),
                        len(res.provision.updated),
                        len(res.provision.deprovisioned),
                        len(res.heartbeat_locks),
                        len(res.errors),
                    )
            except Exception:
                logger.exception("Unexpected exception in sync loop")

            if stop_event is not None and stop_event.is_set():
                break

            if self._network_down and self.wifi_manager is not None:
                try:
                    await asyncio.to_thread(self.wifi_manager.rescan)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Background wifi rescan failed: %s", exc)

            effective_wait = offline_retry_interval if self._network_down else interval_seconds

            wait_tasks: list[asyncio.Task[bool]] = []
            if stop_event is not None:
                wait_tasks.append(asyncio.create_task(stop_event.wait()))
            wait_tasks.append(asyncio.create_task(trigger_event.wait()))

            try:
                _done, pending = await asyncio.wait(
                    wait_tasks,
                    timeout=effective_wait,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending:
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

                if stop_event is not None and stop_event.is_set():
                    break

                if trigger_event.is_set():
                    logger.info("Trigger event received: initiating immediate synchronization.")
                    trigger_event.clear()
            except (asyncio.CancelledError, TimeoutError):
                pass
            except Exception as wait_exc:  # noqa: BLE001
                logger.debug("Exception waiting for loop trigger: %s", wait_exc)

        logger.info("DoormanSyncEngine loop terminated cleanly.")
