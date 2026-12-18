"""Main entry point for the Snippen Doorman Service."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from snippen_doorman.allocator import SlotAllocator
from snippen_doorman.ble.client import YaleLockClient, create_lock_client
from snippen_doorman.ble.discovery import discover_yale_devices
from snippen_doorman.ble.lock_config import parse_lock_configs
from snippen_doorman.ble.pin import YalePinError
from snippen_doorman.booking_client import SnippenBookingClient
from snippen_doorman.db import Database, PinStatus
from snippen_doorman.node_identity import resolve_node_identity
from snippen_doorman.poller import BookingPoller
from snippen_doorman.provisioner import PinProvisioner, run_provisioning_scheduler
from snippen_doorman.state import create_reservation_store
from snippen_doorman.status_reporter import build_full_status_payload
from snippen_doorman.sync import DoormanSyncEngine
from snippen_doorman.wifi_manager import WifiManager


def load_env_file(path: str | Path = ".env") -> None:
    """Load key-value pairs from .env into os.environ if not already present."""
    env_path = Path(path)
    if not env_path.is_file():
        return
    try:
        with env_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


def setup_logging(level_name: str) -> None:
    """Configure basic logging."""
    logging.basicConfig(
        level=getattr(logging, level_name.upper(), logging.INFO),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )


def parse_iso_datetime(val: str | None) -> datetime | None:
    """Parse an ISO format datetime string."""
    if not val:
        return None
    try:
        return datetime.fromisoformat(val)
    except ValueError as exc:
        raise ValueError(
            f"Invalid ISO datetime format: '{val}'. Expected format: YYYY-MM-DDTHH:MM:SS"
        ) from exc


async def run_discovery(timeout: float) -> None:
    """Run BLE discovery and output results."""
    print(f"Scanning for Yale BLE devices (duration: {timeout:.1f}s)...")
    devices = await discover_yale_devices(timeout=timeout)
    if not devices:
        print("No Yale BLE devices found within range.")
        return

    print(f"\nFound {len(devices)} Yale device(s):")
    print("-" * 65)
    print(f"{'Address':<20} {'Name':<22} {'RSSI':<8} {'Serial':<12}")
    print("-" * 65)
    for dev in devices:
        rssi_str = f"{dev.rssi} dBm" if dev.rssi is not None else "N/A"
        serial_str = dev.serial or "N/A"
        print(f"{dev.address:<20} {dev.name:<22} {rssi_str:<8} {serial_str:<12}")
    print("-" * 65)


async def run_lock_command(action: str, address: str, key: str, slot: int, timeout: float) -> None:
    """Connect to lock and run status/lock/unlock command."""
    client = YaleLockClient(address=address, key=key, slot=slot)
    print(f"Connecting to lock {address} (slot {slot})...")

    try:
        if action == "status":
            state = await client.get_status(timeout=timeout)
        elif action == "lock":
            state = await client.lock(timeout=timeout)
        elif action == "unlock":
            state = await client.unlock(timeout=timeout)
        else:
            raise ValueError(f"Unknown lock action: {action}")

        battery_str = f"{state.battery}%" if state.battery is not None else "Unknown"
        print("\n--- Lock Status ---")
        print(f"Address:    {state.address}")
        print(f"Lock state: {state.lock_status}")
        print(f"Door state: {state.door_status}")
        print(f"Battery:    {battery_str}")
        print(f"Connected:  {state.is_connected}")
    finally:
        await client.disconnect()


async def run_pin_command(
    action: str,
    address: str,
    key: str,
    key_slot: int,
    pin: str | None = None,
    slot: int | None = None,
    name: str | None = None,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    max_slots: int = 10,
    timeout: float = 20.0,
) -> None:
    """Connect to lock and execute PIN management operations."""
    client = create_lock_client(address=address, key=key, slot=key_slot)
    print(f"Connecting to lock {address} (key slot {key_slot})...")

    try:
        if action == "add":
            if not pin or slot is None:
                raise ValueError("Both --pin and --slot are required for pin add.")
            print(f"Programming PIN to slot {slot}...")
            result = await client.add_pin(
                pin=pin,
                slot=slot,
                name=name,
                valid_from=valid_from,
                valid_to=valid_to,
                timeout=timeout,
            )
            print(f"\nPIN successfully added to slot {result.slot}.")
            print(f"Slot:       {result.slot}")
            print(f"PIN:        {result.pin}")
            if result.name:
                print(f"Name:       {result.name}")
            if result.valid_from:
                print(f"Valid from: {result.valid_from.isoformat()}")
            if result.valid_to:
                print(f"Valid to:   {result.valid_to.isoformat()}")
        elif action == "delete":
            if slot is None:
                raise ValueError("--slot is required for pin delete.")
            print(f"Deleting PIN in slot {slot}...")
            await client.delete_pin(slot=slot, pin=pin, timeout=timeout)
            print(f"\nPIN in slot {slot} successfully deleted.")
        elif action == "list":
            print(f"Scanning slots 0-{max_slots - 1} for configured PIN codes...")
            pins = await client.list_pins(timeout=timeout, max_slots=max_slots)
            if not pins:
                print(
                    "\nNo active PIN codes found (or slot querying not supported by lock firmware)."
                )
            else:
                print(f"\nFound {len(pins)} active PIN code(s):")
                print("-" * 30)
                print(f"{'Slot':<8} {'PIN':<12}")
                print("-" * 30)
                for p in pins:
                    print(f"{p.slot:<8} {p.pin:<12}")
                print("-" * 30)
        else:
            raise ValueError(f"Unknown PIN action: {action}")
    finally:
        await client.disconnect()


async def run_rtc_command(
    action: str,
    address: str,
    key: str,
    slot: int,
    timestamp: datetime | None = None,
    timeout: float = 20.0,
) -> None:
    """Connect to lock and execute RTC clock management operations."""
    client = YaleLockClient(address=address, key=key, slot=slot)
    print(f"Connecting to lock {address} (key slot {slot})...")

    try:
        if action == "sync":
            target_ts = timestamp or datetime.now(UTC)
            print(f"Synchronizing RTC clock with {target_ts.isoformat()}...")
            synced_ts = await client.set_rtc(timestamp=target_ts, timeout=timeout)
            dt = datetime.fromtimestamp(synced_ts, tz=UTC)
            print("\nLock RTC clock synchronized successfully.")
            print(f"Unix epoch:  {synced_ts}")
            print(f"UTC time:    {dt.isoformat()}")
        else:
            raise ValueError(f"Unknown RTC action: {action}")
    finally:
        await client.disconnect()


async def run_schedule_command(
    action: str,
    db_path: str,
    booking_id: str | None = None,
    pin: str | None = None,
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    status: str | None = None,
    lead_time_minutes: int = 2880,
    grace_period_minutes: int = 15,
    interval_seconds: float = 60.0,
    address: str | None = None,
    key: str | None = None,
    key_slot: int = 1,
    timeout: float = 20.0,
) -> None:
    """Execute booking PIN schedule operations."""
    lock_client = None
    if address and key:
        lock_client = create_lock_client(address=address, key=key, slot=key_slot)

    try:
        with Database(db_path) as db:
            allocator = SlotAllocator()
            provisioner = PinProvisioner(
                db=db,
                allocator=allocator,
                lock_client=lock_client,
                lead_time=timedelta(minutes=lead_time_minutes),
                grace_period=timedelta(minutes=grace_period_minutes),
            )

            if action == "add":
                if not booking_id or not pin or not valid_from or not valid_to:
                    raise ValueError(
                        "--booking-id, --pin, --from, and --to are all required for schedule add."
                    )
                rec = provisioner.schedule_pin(
                    booking_id=booking_id,
                    pin=pin,
                    valid_from=valid_from,
                    valid_to=valid_to,
                )
                print(f"\nPIN reservation scheduled for booking '{rec.booking_id}'.")
                print(f"ID:         {rec.id}")
                print(f"Status:     {rec.status.value}")
                print(f"PIN:        {rec.pin}")
                print(f"Valid from: {rec.valid_from.isoformat()}")
                print(f"Valid to:   {rec.valid_to.isoformat()}")

            elif action == "list":
                status_filter = PinStatus(status) if status else None
                records = db.list_pins(status=status_filter)
                if not records:
                    print("\nNo PIN reservations found.")
                    return
                print(f"\nFound {len(records)} PIN reservation(s):")
                print("-" * 82)
                print(
                    f"{'Booking ID':<20} {'Slot':<6} {'Status':<13} {'Valid From (UTC)':<20} {'Valid To (UTC)':<20}"
                )
                print("-" * 82)
                for r in records:
                    slot_str = str(r.slot) if r.slot is not None else "-"
                    vf_str = r.valid_from.strftime("%Y-%m-%d %H:%M UTC")
                    vt_str = r.valid_to.strftime("%Y-%m-%d %H:%M UTC")
                    print(
                        f"{r.booking_id:<20} {slot_str:<6} {r.status.value:<13} {vf_str:<20} {vt_str:<20}"
                    )
                print("-" * 82)

            elif action == "revoke":
                if not booking_id:
                    raise ValueError("--booking-id is required for schedule revoke.")
                rec = await provisioner.revoke_pin(booking_id)
                print(
                    f"\nBooking '{rec.booking_id}' successfully revoked (status: {rec.status.value})."
                )

            elif action == "sync":
                print("Running provisioning reconciliation cycle...")
                res = await provisioner.tick()
                print("\nReconciliation completed:")
                print(f"Activated:          {res.activated if res.activated else 'None'}")
                print(f"Deprovisioned:      {res.deprovisioned if res.deprovisioned else 'None'}")
                print(
                    f"Expired (scheduled):{res.expired_scheduled if res.expired_scheduled else 'None'}"
                )
                if res.errors:
                    print(f"Errors:             {res.errors}")

            elif action == "run":
                print(
                    f"Starting provisioning scheduler daemon (poll interval: {interval_seconds:.1f}s)..."
                )
                await run_provisioning_scheduler(provisioner, interval_seconds=interval_seconds)

            else:
                raise ValueError(f"Unknown schedule action: {action}")
    finally:
        if lock_client is not None:
            await lock_client.disconnect()


async def run_service_command(
    action: str,
    api_url: str,
    api_token: str | None,
    interval_seconds: float,
    timeout_seconds: float,
    storage_type: str,
    database_path: str,
    json_path: str,
    auto_generate_pin: bool = True,
    address: str | None = None,
    key: str | None = None,
    key_slot: int = 1,
    lead_time_minutes: int = 2880,
    grace_period_minutes: int = 15,
    guest_slot_min: int = 3,
    guest_slot_max: int = 9,
    service_id: str | None = None,
    service_name: str | None = None,
    locks: str | None = None,
    lock_id: int | None = None,
    enable_web: bool = True,
    web_host: str = "0.0.0.0",
    web_port: int = 8080,
    web_tls: bool = True,
    tls_cert: str = "data/tls/cert.pem",
    tls_key: str = "data/tls/key.pem",
    output_json: bool = False,
    offline_retry_interval: float = 10.0,
) -> None:
    """Run Snippen Booking synchronization service or single tick."""
    path = database_path if storage_type == "sqlite" else json_path
    store = create_reservation_store(storage_type=storage_type, path=path)
    db = Database(database_path if storage_type != "memory" else ":memory:")
    allocator = SlotAllocator(min_slot=guest_slot_min, max_slot=guest_slot_max)
    wifi_mgr = WifiManager()

    lock_configs = parse_lock_configs(
        locks_val=locks,
        default_address=address,
        default_key=key,
        default_slot=key_slot,
        default_lock_id=lock_id,
    )
    lock_clients = [
        create_lock_client(
            address=cfg.address,
            key=cfg.key,
            slot=cfg.slot,
            local_name=cfg.name,
            lock_id=cfg.lock_id,
        )
        for cfg in lock_configs
    ]

    provisioner = PinProvisioner(
        db=db,
        allocator=allocator,
        lock_clients=lock_clients,
        lead_time=timedelta(minutes=lead_time_minutes),
        grace_period=timedelta(minutes=grace_period_minutes),
        sync_rtc=True,
    )

    try:
        heartbeat_interval_hours = float(
            os.environ.get("SNIPPEN_DOORMAN_HEARTBEAT_INTERVAL_HOURS", "24.0")
        )
    except ValueError:
        heartbeat_interval_hours = 24.0

    try:
        lock_check_interval_hours = float(
            os.environ.get("SNIPPEN_DOORMAN_LOCK_CHECK_INTERVAL_HOURS", "6.0")
        )
    except ValueError:
        lock_check_interval_hours = 6.0

    auto_lock_outside_booking = (
        os.environ.get("SNIPPEN_DOORMAN_AUTO_LOCK_OUTSIDE_BOOKING", "true").strip().lower()
        not in ("0", "false", "no", "off")
    )

    client = SnippenBookingClient(
        api_url=api_url, api_token=api_token, timeout_seconds=timeout_seconds
    )
    poller = BookingPoller(client=client, store=store, auto_generate_pin=auto_generate_pin)
    lock_ids = [cfg.lock_id for cfg in lock_configs if cfg.lock_id is not None]
    node_identity = resolve_node_identity(
        service_id=service_id,
        service_name=service_name,
        lock_ids=lock_ids if lock_ids else None,
    )
    sync_engine = DoormanSyncEngine(
        poller=poller,
        provisioner=provisioner,
        store=store,
        db=db,
        lock_ids=lock_ids if lock_ids else None,
        heartbeat_interval_hours=heartbeat_interval_hours,
        lock_check_interval_hours=lock_check_interval_hours,
        auto_lock_outside_booking=auto_lock_outside_booking,
        node_identity=node_identity,
        wifi_manager=wifi_mgr,
    )

    try:
        if action == "status":
            full_status = build_full_status_payload(
                db=db,
                store=store,
                lock_configs=lock_configs,
                lock_clients=lock_clients,
                expired_window_days=7,
                guest_slot_min=guest_slot_min,
                guest_slot_max=guest_slot_max,
                node_identity=node_identity,
            )
            if output_json:
                import json

                print(json.dumps(full_status, indent=2))
            else:
                svc = full_status.get("service", {})
                print("\n--- Snippen Doorman Status ---")
                print(
                    f"Service ID:              {svc.get('id', full_status.get('service_id', 'N/A'))}"
                )
                print(f"Service Name:            {svc.get('name', 'N/A')}")
                print(f"IP Address:              {svc.get('ip_address', 'N/A')}")
                print(f"MAC Address:             {svc.get('mac_address', 'N/A')}")
                print(f"Hostname:                {svc.get('hostname', 'N/A')}")
                print(f"Generated at:            {full_status['generated_at']}")
                print(f"Locks:                   {len(full_status['locks'])}")
                print(f"Reservations in DB:      {len(full_status['reservations_in_db'])}")
                print(f"Provisioned on locks:    {len(full_status['provisioned_on_locks'])}")
                print(f"Recently expired (7d):   {len(full_status['recently_expired'])}")
            return

        if action == "sync-once":
            if not output_json:
                print(f"Executing synchronization cycle against {api_url}...")
                if lock_clients:
                    lock_names = ", ".join(f"'{cfg.name}' [{cfg.address}]" for cfg in lock_configs)
                    print(f"Configured locks ({len(lock_clients)}): {lock_names}")
                else:
                    print("No BLE locks configured (dry-run/offline provisioning mode).")

            result = await sync_engine.sync_once()

            if output_json:
                import json

                print(json.dumps(result.full_status, indent=2))
                return

            print("\n--- Synchronization Summary ---")
            print(
                f"Added:     {len(result.poll.added)} ({', '.join(result.poll.added) if result.poll.added else 'none'})"
            )
            print(
                f"Updated:   {len(result.poll.updated)} ({', '.join(result.poll.updated) if result.poll.updated else 'none'})"
            )
            print(
                f"Removed:   {len(result.poll.removed)} ({', '.join(result.poll.removed) if result.poll.removed else 'none'})"
            )
            print(f"Unchanged: {len(result.poll.unchanged)}")

            print("\n--- Lock Provisioning Summary ---")
            print(
                f"Activated:     {len(result.provision.activated)} ({', '.join(result.provision.activated) if result.provision.activated else 'none'})"
            )
            print(
                f"Updated PINs:  {len(result.provision.updated)} ({', '.join(result.provision.updated) if result.provision.updated else 'none'})"
            )
            print(
                f"Deprovisioned: {len(result.provision.deprovisioned)} ({', '.join(result.provision.deprovisioned) if result.provision.deprovisioned else 'none'})"
            )
            print(
                f"Heartbeat:     {len(result.heartbeat_locks)} ({', '.join(result.heartbeat_locks) if result.heartbeat_locks else 'none'})"
            )
            print(f"Scheduled:     {len(result.scheduled)}")

            for cfg in lock_configs:
                status_rec = db.get_lock_status(cfg.address)
                if status_rec:
                    batt_str = f"{status_rec.battery}%" if status_rec.battery is not None else "N/A"
                    print(f"\nLock [{cfg.name} - {cfg.address}]:")
                    print(f"  Lock Status:   {status_rec.lock_status or 'N/A'}")
                    print(f"  Door Status:   {status_rec.door_status or 'N/A'}")
                    print(f"  Battery:       {batt_str}")

            if result.errors:
                print(f"\nErrors:    {len(result.errors)}")
                for err in result.errors:
                    print(f"  - {err}")

        elif action == "run":
            lock_info = f"{len(lock_clients)} lock(s)" if lock_clients else "no BLE lock configured"
            print(
                f"Starting Snippen Doorman Service daemon (storage: {storage_type}, interval: {interval_seconds:.1f}s, {lock_info})..."
            )
            web_server = None
            gpio_handler = None
            ble_peripheral = None
            if enable_web:
                from snippen_doorman.ble.wifi_peripheral import BleWifiPeripheral
                from snippen_doorman.config_manager import ConfigManager
                from snippen_doorman.gpio_button import GpioButtonHandler
                from snippen_doorman.web import DoormanWebServer

                cfg_mgr = ConfigManager()
                ble_peripheral = BleWifiPeripheral()
                ble_peripheral.activate()

                gpio_handler = GpioButtonHandler(
                    pin=cfg_mgr.load_config().gpio_button_pin,
                    on_press=lambda: ble_peripheral.activate() if ble_peripheral else None,
                )
                gpio_handler.start()

                web_server = DoormanWebServer(
                    host=web_host,
                    port=web_port,
                    config_manager=cfg_mgr,
                    sync_engine=sync_engine,
                    db=db,
                    store=store,
                    gpio_handler=gpio_handler,
                    ble_peripheral=ble_peripheral,
                    event_loop=asyncio.get_running_loop(),
                    tls_enabled=web_tls,
                    tls_cert_path=tls_cert,
                    tls_key_path=tls_key,
                )
                web_server.start()
                print(f"Web Dashboard listening on {web_server.scheme}://{web_host}:{web_port}")

            stop_event = asyncio.Event()
            trigger_event = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, stop_event.set)
                except NotImplementedError:
                    pass

            # Register SIGUSR1 for immediate synchronization triggering (e.g. from NetworkManager dispatcher)
            if hasattr(signal, "SIGUSR1"):
                try:
                    loop.add_signal_handler(
                        signal.SIGUSR1,
                        lambda: (
                            logging.getLogger("snippen_doorman").info(
                                "Received SIGUSR1 signal: triggering immediate sync cycle."
                            ),
                            sync_engine.trigger_immediate_sync(),
                        ),
                    )
                except (NotImplementedError, RuntimeError):
                    pass

            try:
                await sync_engine.run_loop(
                    interval_seconds=interval_seconds,
                    stop_event=stop_event,
                    trigger_event=trigger_event,
                    offline_retry_interval=offline_retry_interval,
                )
            finally:
                if web_server:
                    web_server.stop()
                if gpio_handler:
                    gpio_handler.stop()
                if ble_peripheral:
                    ble_peripheral.deactivate()
        else:
            raise ValueError(f"Unknown service action: {action}")
    finally:
        for lc in lock_clients:
            await lc.disconnect()
        store.close()
        db.close()


async def run_web_command(
    host: str = "0.0.0.0",
    port: int = 8080,
    database_path: str = "data/doorman.db",
    env_file: str | None = None,
    tls_enabled: bool = True,
    tls_cert: str = "data/tls/cert.pem",
    tls_key: str = "data/tls/key.pem",
) -> None:
    """Run standalone administrative Web Dashboard."""
    from snippen_doorman.ble.wifi_peripheral import BleWifiPeripheral
    from snippen_doorman.config_manager import ConfigManager
    from snippen_doorman.gpio_button import GpioButtonHandler
    from snippen_doorman.web import DoormanWebServer

    cfg_mgr = ConfigManager(env_file)
    db = Database(database_path)

    ble_peripheral = BleWifiPeripheral()
    ble_peripheral.activate()

    gpio_handler = GpioButtonHandler(
        pin=cfg_mgr.load_config().gpio_button_pin,
        on_press=lambda: ble_peripheral.activate(),
    )
    gpio_handler.start()

    loop = asyncio.get_running_loop()
    web_server = DoormanWebServer(
        host=host,
        port=port,
        config_manager=cfg_mgr,
        db=db,
        gpio_handler=gpio_handler,
        ble_peripheral=ble_peripheral,
        event_loop=loop,
        tls_enabled=tls_enabled,
        tls_cert_path=tls_cert,
        tls_key_path=tls_key,
    )
    web_server.start()
    print(f"Snippen Doorman Web Dashboard listening on {web_server.scheme}://{host}:{port}")

    stop_event = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        web_server.stop()
        gpio_handler.stop()
        ble_peripheral.deactivate()
        if db:
            db.close()


def build_parser() -> argparse.ArgumentParser:
    """Construct CLI argument parser."""
    load_env_file()

    env_address = os.getenv("SNIPPEN_DOORMAN_BLE_ADDRESS")
    env_key = os.getenv("SNIPPEN_DOORMAN_BLE_KEY")
    try:
        env_slot = int(os.getenv("SNIPPEN_DOORMAN_BLE_SLOT", "1"))
    except ValueError:
        env_slot = 1

    parser = argparse.ArgumentParser(
        description="Snippen Doorman Service - Access control for Yale Doorman locks"
    )
    parser.add_argument("--log-level", default="INFO", help="Logging level (DEBUG, INFO, etc.)")
    parser.add_argument("--database-path", default="data/doorman.db", help="Database path")

    subparsers = parser.add_subparsers(dest="subcommand", help="Available subcommands")

    # discover subcommand
    disc_parser = subparsers.add_parser("discover", help="Scan for Yale BLE locks and modules")
    disc_parser.add_argument(
        "--timeout", type=float, default=10.0, help="Scan timeout in seconds (default: 10.0)"
    )

    # Helper function for adding common connection arguments
    def add_common_conn_args(
        p: argparse.ArgumentParser,
        slot_name: str = "slot",
        required: bool = True,
        include_timeout: bool = True,
    ) -> None:
        is_req = required and env_address is None
        p.add_argument(
            "--address",
            default=env_address,
            required=is_req,
            help="Bluetooth MAC address of the lock (default: from SNIPPEN_DOORMAN_BLE_ADDRESS)",
        )
        is_key_req = required and env_key is None
        p.add_argument(
            "--key",
            default=env_key,
            required=is_key_req,
            help="16-byte offline key (32 hex characters, default: from SNIPPEN_DOORMAN_BLE_KEY)",
        )
        if slot_name == "slot":
            p.add_argument(
                "--slot",
                type=int,
                default=env_slot,
                help=f"Key slot index (default: {env_slot})",
            )
        else:
            p.add_argument(
                "--key-slot",
                type=int,
                default=env_slot,
                help=f"Offline key slot index (default: {env_slot})",
            )
        if include_timeout:
            p.add_argument(
                "--timeout",
                type=float,
                default=20.0,
                help="Operation timeout in seconds (default: 20.0)",
            )

    # status subcommand
    status_parser = subparsers.add_parser("status", help="Get current status of a Yale lock")
    add_common_conn_args(status_parser)

    # lock subcommand
    lock_parser = subparsers.add_parser("lock", help="Send lock command to Yale lock")
    add_common_conn_args(lock_parser)

    # unlock subcommand
    unlock_parser = subparsers.add_parser("unlock", help="Send unlock command to Yale lock")
    add_common_conn_args(unlock_parser)

    # pin subcommand
    pin_parser = subparsers.add_parser("pin", help="Manage keypad PIN codes on the lock")
    pin_subparsers = pin_parser.add_subparsers(dest="pin_subcommand", help="PIN operations")

    # pin add subcommand
    pin_add_parser = pin_subparsers.add_parser(
        "add", help="Add or update a PIN code in a keypad slot"
    )
    pin_add_parser.add_argument("--pin", required=True, help="4-6 digit numeric PIN")
    pin_add_parser.add_argument(
        "--slot", type=int, required=True, help="Keypad PIN slot (0 or higher)"
    )
    pin_add_parser.add_argument(
        "--name", default=None, help="Optional friendly name for the PIN credential"
    )
    pin_add_parser.add_argument(
        "--from",
        dest="valid_from",
        default=None,
        help="Optional start validity (ISO format: YYYY-MM-DDTHH:MM:SS)",
    )
    pin_add_parser.add_argument(
        "--to",
        dest="valid_to",
        default=None,
        help="Optional end validity (ISO format: YYYY-MM-DDTHH:MM:SS)",
    )
    add_common_conn_args(pin_add_parser, slot_name="key_slot")

    # pin delete subcommand
    pin_del_parser = pin_subparsers.add_parser(
        "delete", help="Delete a PIN code from a keypad slot"
    )
    pin_del_parser.add_argument(
        "--slot", type=int, required=True, help="Keypad PIN slot to clear (0 or higher)"
    )
    pin_del_parser.add_argument(
        "--pin", default=None, help="Optional PIN to match and delete specifically"
    )
    add_common_conn_args(pin_del_parser, slot_name="key_slot")

    # pin list subcommand
    pin_list_parser = pin_subparsers.add_parser(
        "list", help="List active PIN codes stored on the lock"
    )
    pin_list_parser.add_argument(
        "--max-slots", type=int, default=10, help="Maximum number of slots to query (default: 10)"
    )
    add_common_conn_args(pin_list_parser, slot_name="key_slot")

    # rtc subcommand
    rtc_parser = subparsers.add_parser("rtc", help="Manage lock hardware RTC clock")
    rtc_subparsers = rtc_parser.add_subparsers(dest="rtc_subcommand", help="RTC operations")

    # rtc sync
    rtc_sync_parser = rtc_subparsers.add_parser(
        "sync", help="Synchronize the lock's internal RTC clock with current time"
    )
    rtc_sync_parser.add_argument(
        "--time",
        dest="rtc_time",
        default=None,
        help="Optional ISO datetime to set (default: current system time UTC)",
    )
    add_common_conn_args(rtc_sync_parser, slot_name="key_slot")

    # schedule subcommand
    schedule_parser = subparsers.add_parser(
        "schedule", help="Manage temporary PIN reservations and JIT provisioning"
    )
    sched_subparsers = schedule_parser.add_subparsers(
        dest="schedule_subcommand", help="Schedule operations"
    )

    # schedule add
    sched_add_parser = sched_subparsers.add_parser("add", help="Schedule a future PIN reservation")
    sched_add_parser.add_argument("--booking-id", required=True, help="Unique booking ID")
    sched_add_parser.add_argument("--pin", required=True, help="4-6 digit numeric PIN")
    sched_add_parser.add_argument(
        "--from",
        dest="valid_from",
        required=True,
        help="Start validity (ISO format: YYYY-MM-DDTHH:MM:SS)",
    )
    sched_add_parser.add_argument(
        "--to",
        dest="valid_to",
        required=True,
        help="End validity (ISO format: YYYY-MM-DDTHH:MM:SS)",
    )

    # schedule list
    sched_list_parser = sched_subparsers.add_parser(
        "list", help="List PIN reservations from database"
    )
    sched_list_parser.add_argument(
        "--status",
        choices=["SCHEDULED", "PROVISIONED", "REVOKED", "EXPIRED"],
        default=None,
        help="Filter by status",
    )

    # schedule revoke
    sched_revoke_parser = sched_subparsers.add_parser(
        "revoke", help="Revoke a PIN reservation and remove from lock"
    )
    sched_revoke_parser.add_argument("--booking-id", required=True, help="Unique booking ID")
    add_common_conn_args(sched_revoke_parser, slot_name="key_slot", required=False)

    # schedule sync
    sched_sync_parser = sched_subparsers.add_parser(
        "sync", help="Run a single provisioning reconciliation cycle"
    )
    sched_sync_parser.add_argument(
        "--lead-time",
        type=int,
        default=60,
        help="Lead time in minutes before booking start (default: 60)",
    )
    sched_sync_parser.add_argument(
        "--grace-period",
        type=int,
        default=15,
        help="Grace period in minutes after booking end (default: 15)",
    )
    add_common_conn_args(sched_sync_parser, slot_name="key_slot", required=False)

    # schedule run
    sched_run_parser = sched_subparsers.add_parser(
        "run", help="Run the JIT provisioning scheduler daemon"
    )
    sched_run_parser.add_argument(
        "--interval",
        type=float,
        default=60.0,
        help="Polling interval in seconds (default: 60.0)",
    )
    sched_run_parser.add_argument(
        "--lead-time",
        type=int,
        default=60,
        help="Lead time in minutes before booking start (default: 60)",
    )
    sched_run_parser.add_argument(
        "--grace-period",
        type=int,
        default=15,
        help="Grace period in minutes after booking end (default: 15)",
    )
    add_common_conn_args(sched_run_parser, slot_name="key_slot", required=False)

    # service subcommand
    service_parser = subparsers.add_parser(
        "service", help="Background polling service for Snippen Booking platform"
    )
    service_subparsers = service_parser.add_subparsers(
        dest="service_subcommand", help="Service operations"
    )

    def add_service_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--api-url",
            default=os.getenv(
                "SNIPPEN_DOORMAN_API_URL", "https://vestreholmensameie.no/wp-json/snippen/v1/door"
            ),
            help="Snippen Booking REST API URL",
        )
        p.add_argument(
            "--api-token",
            default=os.getenv("SNIPPEN_DOORMAN_API_TOKEN"),
            help="Snippen Booking Bearer/API token",
        )
        p.add_argument(
            "--interval",
            type=float,
            default=float(os.getenv("SNIPPEN_DOORMAN_SYNC_INTERVAL", "60.0")),
            help="Polling interval in seconds (default: 60.0)",
        )
        p.add_argument(
            "--offline-retry-interval",
            type=float,
            default=float(os.getenv("SNIPPEN_DOORMAN_OFFLINE_RETRY_INTERVAL", "10.0")),
            help="Polling retry interval in seconds when offline (default: 10.0)",
        )
        p.add_argument(
            "--timeout",
            type=float,
            default=float(os.getenv("SNIPPEN_DOORMAN_SYNC_TIMEOUT", "10.0")),
            help="API request timeout in seconds (default: 10.0)",
        )
        p.add_argument(
            "--storage",
            choices=["sqlite", "json", "memory"],
            default=os.getenv("SNIPPEN_DOORMAN_STORAGE_TYPE", "sqlite"),
            help="State storage backend (default: sqlite)",
        )
        p.add_argument(
            "--json-path",
            default=os.getenv("SNIPPEN_DOORMAN_JSON_PATH", "data/reservations.json"),
            help="Path to JSON state file if using json storage",
        )
        p.add_argument(
            "--auto-pin",
            action=argparse.BooleanOptionalAction,
            default=True,
            help="Automatically generate and patch PIN if remote has none (default: True)",
        )
        p.add_argument(
            "--lead-time",
            type=int,
            default=int(
                os.getenv(
                    "SNIPPEN_PIN_LEAD_TIME_MINUTES",
                    os.getenv("SNIPPEN_LEAD_TIME_MINUTES", "2880"),
                )
            ),
            help="Lead time in minutes before booking start (default: 2880)",
        )
        p.add_argument(
            "--grace-period",
            type=int,
            default=int(
                os.getenv(
                    "SNIPPEN_PIN_GRACE_PERIOD_MINUTES",
                    os.getenv("SNIPPEN_GRACE_PERIOD_MINUTES", "15"),
                )
            ),
            help="Grace period in minutes after booking end (default: 15)",
        )
        p.add_argument(
            "--guest-slot-min",
            type=int,
            default=int(os.getenv("SNIPPEN_GUEST_SLOT_MIN", "3")),
            help="Lowest keypad guest slot (default: 3)",
        )
        p.add_argument(
            "--guest-slot-max",
            type=int,
            default=int(os.getenv("SNIPPEN_GUEST_SLOT_MAX", "9")),
            help="Highest keypad guest slot (default: 9)",
        )
        p.add_argument(
            "--locks",
            default=os.getenv("SNIPPEN_DOORMAN_LOCKS"),
            help="Multi-lock configuration (JSON string or comma-separated list)",
        )
        p.add_argument(
            "--lock-id",
            type=int,
            default=(
                int(os.getenv("SNIPPEN_DOORMAN_LOCK_ID"))
                if os.getenv("SNIPPEN_DOORMAN_LOCK_ID")
                else None
            ),
            help="Single lock ID from WordPress Booking API (default: None)",
        )
        p.add_argument(
            "--service-id",
            default=os.getenv("SNIPPEN_DOORMAN_SERVICE_ID"),
            help="Unique service identifier for this node (default: auto-detected)",
        )
        p.add_argument(
            "--service-name",
            default=os.getenv("SNIPPEN_DOORMAN_SERVICE_NAME"),
            help="Human-readable service display name (e.g. 'Grendehuset (Hovedbygg)')",
        )
        p.add_argument(
            "--web",
            dest="enable_web",
            action="store_true",
            default=True,
            help="Enable local Web Dashboard (default: True)",
        )
        p.add_argument(
            "--no-web",
            dest="enable_web",
            action="store_false",
            help="Disable local Web Dashboard",
        )
        p.add_argument(
            "--web-host",
            default=os.getenv("SNIPPEN_DOORMAN_WEB_HOST", "0.0.0.0"),
            help="Web dashboard host (default: 0.0.0.0)",
        )
        p.add_argument(
            "--web-port",
            type=int,
            default=int(os.getenv("SNIPPEN_DOORMAN_WEB_PORT", "8080")),
            help="Web dashboard port (default: 8080)",
        )
        default_tls = os.getenv("SNIPPEN_DOORMAN_WEB_TLS", "true").lower() in ("1", "true", "yes")
        p.add_argument(
            "--tls",
            dest="web_tls",
            action=argparse.BooleanOptionalAction,
            default=default_tls,
            help="Enable HTTPS/TLS for Web Dashboard with auto-generated self-signed certificate (default: True)",
        )
        p.add_argument(
            "--tls-cert",
            default=os.getenv("SNIPPEN_DOORMAN_TLS_CERT", "data/tls/cert.pem"),
            help="Path to TLS certificate PEM file (default: data/tls/cert.pem)",
        )
        p.add_argument(
            "--tls-key",
            default=os.getenv("SNIPPEN_DOORMAN_TLS_KEY", "data/tls/key.pem"),
            help="Path to TLS private key PEM file (default: data/tls/key.pem)",
        )
        add_common_conn_args(p, slot_name="key_slot", required=False, include_timeout=False)

    # service run
    service_run_parser = service_subparsers.add_parser("run", help="Run the polling daemon")
    add_service_args(service_run_parser)

    # service sync-once
    service_sync_parser = service_subparsers.add_parser(
        "sync-once", help="Run a single synchronization tick"
    )
    add_service_args(service_sync_parser)
    service_sync_parser.add_argument(
        "--json",
        dest="output_json",
        action="store_true",
        default=False,
        help="Output full status as JSON",
    )

    # service status
    service_status_parser = service_subparsers.add_parser(
        "status", help="Show full status of database reservations, locks, and history"
    )
    add_service_args(service_status_parser)
    service_status_parser.add_argument(
        "--json",
        dest="output_json",
        action="store_true",
        default=False,
        help="Output full status as JSON",
    )

    # web subcommand
    web_parser = subparsers.add_parser("web", help="Start local web dashboard")
    web_parser.add_argument(
        "--host",
        default=os.getenv("SNIPPEN_DOORMAN_WEB_HOST", "0.0.0.0"),
        help="Web host (default: 0.0.0.0)",
    )
    web_parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("SNIPPEN_DOORMAN_WEB_PORT", "8080")),
        help="Web port (default: 8080)",
    )
    web_parser.add_argument("--env-file", default=None, help="Path to env configuration file")
    default_web_tls = os.getenv("SNIPPEN_DOORMAN_WEB_TLS", "true").lower() in ("1", "true", "yes")
    web_parser.add_argument(
        "--tls",
        dest="tls_enabled",
        action=argparse.BooleanOptionalAction,
        default=default_web_tls,
        help="Enable HTTPS/TLS with auto-generated self-signed certificate (default: True)",
    )
    web_parser.add_argument(
        "--tls-cert",
        default=os.getenv("SNIPPEN_DOORMAN_TLS_CERT", "data/tls/cert.pem"),
        help="Path to TLS certificate PEM file (default: data/tls/cert.pem)",
    )
    web_parser.add_argument(
        "--tls-key",
        default=os.getenv("SNIPPEN_DOORMAN_TLS_KEY", "data/tls/key.pem"),
        help="Path to TLS private key PEM file (default: data/tls/key.pem)",
    )

    return parser


def main_cli(argv: list[str] | None = None) -> None:
    """CLI entry point for the Snippen Doorman Service."""
    parser = build_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    setup_logging(args.log_level)
    logger = logging.getLogger(__name__)

    if args.subcommand == "discover":
        try:
            asyncio.run(run_discovery(args.timeout))
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error("Error during discovery: %s", exc)
            sys.exit(1)
    elif args.subcommand in ("status", "lock", "unlock"):
        try:
            asyncio.run(
                run_lock_command(
                    action=args.subcommand,
                    address=args.address,
                    key=args.key,
                    slot=args.slot,
                    timeout=args.timeout,
                )
            )
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error("Error executing %s: %s", args.subcommand, exc)
            sys.exit(1)
    elif args.subcommand == "pin":
        if not args.pin_subcommand:
            parser.parse_args(["pin", "--help"])
            return

        try:
            valid_from = parse_iso_datetime(getattr(args, "valid_from", None))
            valid_to = parse_iso_datetime(getattr(args, "valid_to", None))
            asyncio.run(
                run_pin_command(
                    action=args.pin_subcommand,
                    address=args.address,
                    key=args.key,
                    key_slot=args.key_slot,
                    pin=getattr(args, "pin", None),
                    slot=getattr(args, "slot", None),
                    name=getattr(args, "name", None),
                    valid_from=valid_from,
                    valid_to=valid_to,
                    max_slots=getattr(args, "max_slots", 10),
                    timeout=args.timeout,
                )
            )
        except (OSError, RuntimeError, ValueError, YalePinError) as exc:
            logger.error("Error executing pin %s: %s", args.pin_subcommand, exc)
            sys.exit(1)
    elif args.subcommand == "rtc":
        if not args.rtc_subcommand:
            parser.parse_args(["rtc", "--help"])
            return

        try:
            target_time = parse_iso_datetime(getattr(args, "rtc_time", None))
            asyncio.run(
                run_rtc_command(
                    action=args.rtc_subcommand,
                    address=args.address,
                    key=args.key,
                    slot=args.key_slot,
                    timestamp=target_time,
                    timeout=args.timeout,
                )
            )
        except (OSError, RuntimeError, ValueError, YalePinError) as exc:
            logger.error("Error executing rtc %s: %s", args.rtc_subcommand, exc)
            sys.exit(1)
    elif args.subcommand == "schedule":
        if not args.schedule_subcommand:
            parser.parse_args(["schedule", "--help"])
            return

        try:
            valid_from = parse_iso_datetime(getattr(args, "valid_from", None))
            valid_to = parse_iso_datetime(getattr(args, "valid_to", None))
            asyncio.run(
                run_schedule_command(
                    action=args.schedule_subcommand,
                    db_path=args.database_path,
                    booking_id=getattr(args, "booking_id", None),
                    pin=getattr(args, "pin", None),
                    valid_from=valid_from,
                    valid_to=valid_to,
                    status=getattr(args, "status", None),
                    lead_time_minutes=getattr(args, "lead_time", 2880),
                    grace_period_minutes=getattr(args, "grace_period", 15),
                    interval_seconds=getattr(args, "interval", 60.0),
                    address=getattr(args, "address", None),
                    key=getattr(args, "key", None),
                    key_slot=getattr(args, "key_slot", 1),
                    timeout=getattr(args, "timeout", 20.0),
                )
            )
        except (OSError, RuntimeError, ValueError, KeyError, YalePinError) as exc:
            logger.error("Error executing schedule %s: %s", args.schedule_subcommand, exc)
            sys.exit(1)
    elif args.subcommand == "service":
        action = args.service_subcommand or "run"
        try:
            asyncio.run(
                run_service_command(
                    action=action,
                    api_url=args.api_url,
                    api_token=args.api_token,
                    interval_seconds=args.interval,
                    timeout_seconds=args.timeout,
                    storage_type=args.storage,
                    database_path=args.database_path,
                    json_path=args.json_path,
                    auto_generate_pin=getattr(args, "auto_pin", True),
                    address=getattr(args, "address", None),
                    key=getattr(args, "key", None),
                    key_slot=getattr(args, "key_slot", 1),
                    lead_time_minutes=getattr(args, "lead_time", 2880),
                    grace_period_minutes=getattr(args, "grace_period", 15),
                    guest_slot_min=getattr(args, "guest_slot_min", 3),
                    guest_slot_max=getattr(args, "guest_slot_max", 9),
                    service_id=getattr(args, "service_id", None),
                    service_name=getattr(args, "service_name", None),
                    locks=getattr(args, "locks", None),
                    lock_id=getattr(args, "lock_id", None),
                    enable_web=getattr(args, "enable_web", True),
                    web_host=getattr(args, "web_host", "0.0.0.0"),
                    web_port=getattr(args, "web_port", 8080),
                    web_tls=getattr(args, "web_tls", True),
                    tls_cert=getattr(args, "tls_cert", "data/tls/cert.pem"),
                    tls_key=getattr(args, "tls_key", "data/tls/key.pem"),
                    output_json=getattr(args, "output_json", False),
                    offline_retry_interval=getattr(args, "offline_retry_interval", 10.0),
                )
            )
        except (KeyboardInterrupt, SystemExit):
            pass
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error("Error executing service %s: %s", action, exc)
            sys.exit(1)
    elif args.subcommand == "web":
        try:
            asyncio.run(
                run_web_command(
                    host=args.host,
                    port=args.port,
                    database_path=args.database_path,
                    env_file=args.env_file,
                    tls_enabled=getattr(args, "tls_enabled", True),
                    tls_cert=getattr(args, "tls_cert", "data/tls/cert.pem"),
                    tls_key=getattr(args, "tls_key", "data/tls/key.pem"),
                )
            )
        except (KeyboardInterrupt, SystemExit):
            pass
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error("Error executing web dashboard: %s", exc)
            sys.exit(1)
    else:
        logger.info("Starting Snippen Doorman Service")


if __name__ == "__main__":
    main_cli()
