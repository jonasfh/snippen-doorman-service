"""Bluetooth Low Energy (BLE) GATT provisioning server for Snippen Doorman ESP32 (Issue #108)."""

try:
    import ubluetooth as bluetooth
except ImportError:
    try:
        import bluetooth  # type: ignore[no-redef]
    except ImportError:
        bluetooth = None  # type: ignore[assignment]

try:
    import ujson as json
except ImportError:
    import json

try:
    import utime as time
except ImportError:
    import time

try:
    import config as cfg_mod
except ImportError:
    cfg_mod = None

try:
    import wifi as wifi_mod
except ImportError:
    wifi_mod = None

try:
    import logger as logger_mod
except ImportError:
    logger_mod = None

import sys

from version import FIRMWARE_VERSION

_IRQ_CENTRAL_CONNECT = 1
_IRQ_CENTRAL_DISCONNECT = 2
_IRQ_GATTS_WRITE = 3

SERVICE_UUID_STR = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
CHAR_CONFIG_UUID_STR = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
CHAR_STATUS_UUID_STR = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
CHAR_COMMAND_UUID_STR = "6e400004-b5a3-f393-e0a9-e50e24dcca9e"
CHAR_LOGS_UUID_STR = "6e400005-b5a3-f393-e0a9-e50e24dcca9e"


def mask_token(token: str) -> str:
    """Mask sensitive authentication token or offline key for safe BLE readout."""
    if not token:
        return ""
    if len(token) <= 6:
        return "******"
    return f"{token[:2]}****{token[-2:]}"


def build_advertising_payload(
    name: str | None = None,
    service_uuid: object | None = None,
    appearance: int = 0,
    include_flags: bool = True,
) -> bytearray:
    """Build standard BLE GAP advertising payload (<= 31 bytes)."""
    payload = bytearray()

    def _append(ad_type: int, data: bytes | bytearray) -> None:
        payload.append(len(data) + 1)
        payload.append(ad_type)
        payload.extend(data)

    if include_flags:
        _append(0x01, b"\x06")

    if appearance:
        _append(0x19, bytes([appearance & 0xFF, (appearance >> 8) & 0xFF]))

    if service_uuid is not None:
        raw_uuid = bytes(service_uuid)  # type: ignore[arg-type]
        if len(raw_uuid) == 2:
            _append(0x03, raw_uuid)
        elif len(raw_uuid) == 16:
            _append(0x07, raw_uuid)

    if name:
        _append(0x09, name.encode("utf-8"))

    return payload


class BLEConfigServer:
    """MicroPython BLE GATT peripheral server for wireless Doorman provisioning."""

    def __init__(
        self,
        ble: object | None = None,
        config: dict | None = None,
        timeout_sec: int = 300,
        on_command: object | None = None,
        on_config_received: object | None = None,
        on_timeout: object | None = None,
    ) -> None:
        self.ble = ble
        self.config = config if config is not None else {}
        self.timeout_sec = timeout_sec
        self.on_command = on_command
        self.on_config_received = on_config_received
        self.on_timeout = on_timeout

        self.is_running = False
        self.conn_handle: int | None = None
        self.last_activity_time = 0
        self.device_name = "Snippen-Doorman"

        self.handle_config: int | None = None
        self.handle_status: int | None = None
        self.handle_command: int | None = None
        self.handle_logs: int | None = None
        self._services_registered = False

    def _get_ble(self) -> object | None:
        if self.ble is not None:
            return self.ble
        if bluetooth is not None and hasattr(bluetooth, "BLE"):
            self.ble = bluetooth.BLE()
        return self.ble

    def _register_services(self) -> bool:
        ble = self._get_ble()
        if ble is None:
            return False
        if self._services_registered:
            return True

        service_uuid = bluetooth.UUID(SERVICE_UUID_STR)
        char_config = (
            bluetooth.UUID(CHAR_CONFIG_UUID_STR),
            bluetooth.FLAG_READ | bluetooth.FLAG_WRITE,
        )
        char_status = (
            bluetooth.UUID(CHAR_STATUS_UUID_STR),
            bluetooth.FLAG_READ | bluetooth.FLAG_NOTIFY,
        )
        char_command = (
            bluetooth.UUID(CHAR_COMMAND_UUID_STR),
            bluetooth.FLAG_READ | bluetooth.FLAG_WRITE | bluetooth.FLAG_NOTIFY,
        )
        char_logs = (
            bluetooth.UUID(CHAR_LOGS_UUID_STR),
            bluetooth.FLAG_READ | bluetooth.FLAG_NOTIFY,
        )

        service = (service_uuid, (char_config, char_status, char_command, char_logs))
        ((self.handle_config, self.handle_status, self.handle_command, self.handle_logs),) = (
            ble.gatts_register_services((service,))
        )
        for h in (self.handle_config, self.handle_status, self.handle_command, self.handle_logs):
            if hasattr(ble, "gatts_set_buffer"):
                try:
                    ble.gatts_set_buffer(h, 512, False)
                except Exception:  # noqa: BLE001, S110
                    pass
        self._services_registered = True
        return True

    def _start_advertising(self) -> None:
        ble = self._get_ble()
        if ble is None:
            return
        service_uuid = bluetooth.UUID(SERVICE_UUID_STR)
        adv_payload = build_advertising_payload(name=self.device_name, include_flags=True)
        resp_payload = build_advertising_payload(service_uuid=service_uuid, include_flags=False)
        ble.gap_advertise(250000, adv_data=adv_payload, resp_data=resp_payload, connectable=True)

    def start(self) -> bool:
        """Activate BLE, register services, and begin advertising."""
        ble = self._get_ble()
        if ble is None:
            print("[ble] Error: MicroPython bluetooth.BLE is unavailable.")
            return False
        if self.is_running:
            return True

        print("[ble] Starting BLE GATT provisioning server...")
        try:
            if hasattr(ble, "active") and not ble.active():
                ble.active(True)
        except Exception:  # noqa: BLE001, S110
            pass

        self._register_services()
        try:
            ble.config(mtu=512)
        except Exception:  # noqa: BLE001, S110
            pass

        try:
            mac = ble.config("mac")
            if isinstance(mac, tuple) and len(mac) >= 2 and isinstance(mac[1], (bytes, bytearray)):
                mac_bytes = mac[1]
                suffix = f"{mac_bytes[-2]:02X}{mac_bytes[-1]:02X}"
                self.device_name = f"Snippen-Doorman-{suffix}"
        except Exception:  # noqa: BLE001
            self.device_name = "Snippen-Doorman"

        try:
            ble.config(gap_name=self.device_name)
        except Exception:  # noqa: BLE001, S110
            pass

        try:
            ble.irq(self._irq_handler)
        except Exception:  # noqa: BLE001, S110
            pass

        self.update_config_characteristic(self.config)
        self.notify_status(
            {"status": "ready", "device": self.device_name, "version": FIRMWARE_VERSION}
        )
        self._start_advertising()

        self.is_running = True
        self.last_activity_time = time.time()
        print(f"[ble] Advertising as '{self.device_name}' on UUID {SERVICE_UUID_STR}")
        return True

    def stop(self, deactivate: bool = False) -> None:
        ble = self._get_ble()
        if ble is None or not self.is_running:
            return
        print("[ble] Stopping BLE provisioning server...")
        try:
            ble.gap_advertise(None)
        except Exception:  # noqa: BLE001, S110
            pass
        if self.conn_handle is not None and hasattr(ble, "gap_disconnect"):
            try:
                ble.gap_disconnect(self.conn_handle)
            except Exception:  # noqa: BLE001, S110
                pass
        self.is_running = False
        self.conn_handle = None
        if deactivate:
            try:
                ble.active(False)
                self._services_registered = False
            except Exception:  # noqa: BLE001, S110
                pass

    def _irq_handler(self, event: int, data: tuple) -> None:
        self.last_activity_time = time.time()
        if event == _IRQ_CENTRAL_CONNECT:
            conn_handle = data[0]
            self.conn_handle = conn_handle
            self.notify_status({"status": "connected", "conn_handle": conn_handle})
        elif event == _IRQ_CENTRAL_DISCONNECT:
            conn_handle = data[0]
            if self.conn_handle == conn_handle:
                self.conn_handle = None
            if self.is_running and self.ble is not None:
                self._start_advertising()
        elif event == _IRQ_GATTS_WRITE:
            conn_handle, value_handle = data[0], data[1]
            self._handle_write(conn_handle, value_handle)

    def _handle_write(self, conn_handle: int, value_handle: int) -> None:
        self.conn_handle = conn_handle
        ble = self._get_ble()
        if ble is None:
            return
        raw_bytes = ble.gatts_read(value_handle)
        try:
            text = raw_bytes.decode("utf-8").strip()
        except Exception:  # noqa: BLE001
            text = ""
        if value_handle == self.handle_config:
            self._process_config_write(text)
        elif value_handle == self.handle_command:
            self._process_command_write(conn_handle, text)

    def _process_config_write(self, text: str) -> None:
        try:
            payload = json.loads(text)
        except Exception as exc:  # noqa: BLE001
            print(f"[ble] Error parsing JSON config write: {exc}")
            return

        for cred_key in ("snippen_api_token", "wifi_password"):
            if cred_key in payload and not str(payload[cred_key]).strip():
                del payload[cred_key]

        # Preserve existing offline_key for a lock if client sent masked/empty key
        if "locks" in payload and isinstance(payload["locks"], list):
            existing_by_mac = {
                str(lk.get("ble_mac", "")).upper(): lk.get("offline_key", "")
                for lk in self.config.get("locks", [])
                if isinstance(lk, dict)
            }
            for lk in payload["locks"]:
                if isinstance(lk, dict):
                    mac = str(lk.get("ble_mac", "")).upper()
                    key_val = str(lk.get("offline_key", "")).strip()
                    if (not key_val or "****" in key_val) and mac in existing_by_mac:
                        lk["offline_key"] = existing_by_mac[mac]

        if callable(self.on_config_received):
            self.on_config_received(payload)

        self.config.update(payload)
        self.update_config_characteristic(self.config)

    def _process_command_write(self, conn_handle: int, text: str) -> None:
        cmd_name = text
        cmd_payload: dict = {}
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict) and "cmd" in parsed:
                cmd_name = parsed["cmd"]
                cmd_payload = parsed
        except Exception:  # noqa: BLE001, S110
            pass

        response = None
        if callable(self.on_command):
            try:
                response = self.on_command(cmd_name, cmd_payload)
            except Exception as exc:  # noqa: BLE001
                response = {"cmd": cmd_name, "status": "error", "message": str(exc)}

        if response is not None:
            self.notify_command_response(response, conn_handle=conn_handle)

    def update_config_characteristic(self, cfg: dict) -> None:
        """Update read value of config characteristic with secrets masked."""
        ble = self._get_ble()
        if ble is None or self.handle_config is None:
            return

        masked_locks = []
        for lk in cfg.get("locks", []):
            if isinstance(lk, dict):
                masked_locks.append(
                    {
                        "name": lk.get("name", ""),
                        "ble_mac": lk.get("ble_mac", ""),
                        "offline_key": mask_token(str(lk.get("offline_key", ""))),
                        "key_slot": int(lk.get("key_slot", 1)),
                    }
                )

        safe_cfg = {
            "wifi_ssid": cfg.get("wifi_ssid", ""),
            "snippen_api_base_url": cfg.get("snippen_api_base_url", ""),
            "snippen_api_token": "",
            "lock_id": cfg.get("lock_id", ""),
            "locks": masked_locks,
            "sync_interval_sec": cfg.get("sync_interval_sec", 300),
            "provision_lead_time_min": cfg.get("provision_lead_time_min", 60),
            "board_profile": cfg.get("board_profile", "esp32_s3_n16r8"),
        }

        json_data = json.dumps(safe_cfg)
        if len(json_data.encode("utf-8")) > 480:
            safe_cfg["locks"] = [
                {"name": lk["name"], "ble_mac": lk["ble_mac"], "key_slot": lk["key_slot"]}
                for lk in masked_locks
            ]
            json_data = json.dumps(safe_cfg)

        ble.gatts_write(self.handle_config, json_data)

    def notify_status(self, status: dict) -> None:
        ble = self._get_ble()
        if ble is None or self.handle_status is None:
            return
        json_data = json.dumps(status)
        ble.gatts_write(self.handle_status, json_data)
        if self.conn_handle is not None:
            try:
                ble.gatts_notify(self.conn_handle, self.handle_status, json_data)
            except Exception as exc:  # noqa: BLE001
                print(f"[ble] Failed to notify status: {exc}")

    def notify_command_response(self, response: dict | str, conn_handle: int | None = None) -> None:
        ble = self._get_ble()
        if ble is None or self.handle_command is None:
            return
        payload_str = json.dumps(response) if isinstance(response, dict) else str(response)
        if len(payload_str) > 500:
            if isinstance(response, dict) and isinstance(response.get("lines"), list):
                lines = list(response["lines"])
                trimmed = dict(response)
                trimmed["lines"] = lines
                while lines and len(json.dumps(trimmed)) > 450:
                    lines.pop(0)
                payload_str = json.dumps(trimmed)
            else:
                payload_str = payload_str[:500]
        ble.gatts_write(self.handle_command, payload_str)
        target_conn = conn_handle if conn_handle is not None else self.conn_handle
        if target_conn is not None:
            try:
                ble.gatts_notify(target_conn, self.handle_command, payload_str)
                if hasattr(time, "sleep_ms"):
                    time.sleep_ms(20)
            except Exception as exc:  # noqa: BLE001
                print(f"[ble] Failed to notify command response: {exc}")

    def notify_log(self, line: str) -> None:
        ble = self._get_ble()
        if ble is None or self.handle_logs is None or self.conn_handle is None:
            return
        payload_str = line[:500] if len(line) > 500 else line
        try:
            ble.gatts_write(self.handle_logs, payload_str)
            ble.gatts_notify(self.conn_handle, self.handle_logs, payload_str)
        except Exception:  # noqa: BLE001, S110
            pass

    def poll(self, now: float | None = None) -> None:
        if not self.is_running:
            return
        if now is None:
            now = time.time()
        if self.conn_handle is None and (now - self.last_activity_time) >= self.timeout_sec:
            print(f"[ble] Provisioning inactivity timeout ({self.timeout_sec}s) reached.")
            if callable(self.on_timeout):
                self.on_timeout()
            self.stop()


class BleProvisioner:
    """High-level BLE provisioning session coordinator used by main.py."""

    def __init__(self, cfg: dict | None = None, wdt: object | None = None) -> None:
        self.cfg = cfg if cfg is not None else {}
        self.wdt = wdt
        self._done = False
        self.server = BLEConfigServer(
            config=self.cfg,
            timeout_sec=int(self.cfg.get("provisioning_timeout_sec", 300)),
            on_command=self._handle_command,
            on_config_received=self._handle_config_saved,
            on_timeout=self._handle_timeout,
        )

    def _handle_timeout(self) -> None:
        self._done = True

    def _handle_config_saved(self, payload: dict) -> None:
        if cfg_mod is not None:
            cfg_mod.save_config(payload)

    def _handle_command(self, cmd_name: str, payload: dict) -> dict:
        if cmd_name == "SCAN_WIFI":
            nets = wifi_mod.scan_networks() if wifi_mod is not None else []
            return {"cmd": "SCAN_WIFI", "status": "ok", "networks": nets}
        if cmd_name == "TEST_WIFI":
            ssid = payload.get("ssid", "")
            pwd = payload.get("password", "")
            res = (
                wifi_mod.test_connection(ssid, pwd) if wifi_mod is not None else {"status": "error"}
            )
            res["cmd"] = "TEST_WIFI"
            return res
        if cmd_name == "GET_STATUS":
            ip = ""
            connected = False
            if wifi_mod is not None and wifi_mod.is_connected():
                connected = True
                wlan = wifi_mod.get_wlan()
                if wlan is not None:
                    ip = wlan.ifconfig()[0]
            return {
                "cmd": "GET_STATUS",
                "status": "ok",
                "version": FIRMWARE_VERSION,
                "wifi_connected": connected,
                "ip": ip,
                "lock_id": self.cfg.get("lock_id", ""),
                "locks_count": len(self.cfg.get("locks", [])),
            }
        if cmd_name == "GET_LOGS":
            lines = logger_mod.get_logger().get_lines(20) if logger_mod is not None else []
            return {"cmd": "GET_LOGS", "status": "ok", "lines": lines}
        if cmd_name == "DONE":
            self._done = True
            return {"cmd": "DONE", "status": "ok"}
        return {"cmd": cmd_name, "status": "error", "message": f"Unknown command: {cmd_name}"}

    def run(self, timeout_sec: int | None = None) -> None:
        if timeout_sec is not None:
            self.server.timeout_sec = int(timeout_sec)
        if not self.server.start():
            return
        ticks = 0
        dots = 0
        try:
            while self.server.is_running and not self._done:
                if self.wdt is not None and hasattr(self.wdt, "feed"):
                    self.wdt.feed()
                self.server.poll()
                ticks += 1
                if ticks >= 50:
                    ticks = 0
                    try:
                        sys.stdout.write(".")
                        if hasattr(sys.stdout, "flush"):
                            sys.stdout.flush()
                    except Exception:  # noqa: BLE001, S110
                        pass
                    dots += 1
                    if dots >= 30:
                        print()
                        dots = 0
                if hasattr(time, "sleep_ms"):
                    time.sleep_ms(100)
                else:
                    time.sleep(0.1)
        finally:
            if dots > 0:
                print()
            self.server.stop()
